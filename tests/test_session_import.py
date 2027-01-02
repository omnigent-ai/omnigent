"""Tests for importing local coding-harness sessions."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.codex_native import bridge as codex_native_bridge
from omnigent.harnesses.kimi_native.forwarder import KimiWireItem, read_kimi_wire_items
from omnigent.harnesses.kiro_native.session_forwarder import (
    KiroConversationMessage,
    parse_kiro_jsonl_line,
)
from omnigent.harnesses.opencode_native.app_server import OpenCodeCliNotFoundError
from omnigent.harnesses.opencode_native.client import OpenCodeClientError, OpenCodeSession
from omnigent.harnesses.pi_native.resume import pi_session_records_from_session_items
from omnigent.session_import import local as local_import
from omnigent.session_import.local import (
    list_recent_local_session_ids,
    load_claude_session,
    load_codex_session,
    load_kimi_session,
    load_kiro_session,
    load_omp_session,
    load_opencode_session,
    load_pi_session,
    load_qwen_session,
)
from omnigent.session_import.models import (
    LocalSessionImport,
    SessionImportEmptyError,
    SessionImportNotFoundError,
)
from tests._helpers.claude_compaction import claude_record, retained_compaction_transcript
from tests._helpers.codex_rollout import (
    CodexRollout,
    CodexThreadRow,
    codex_message,
    write_codex_thread_store,
)
from tests.opencode_v2_fixtures import load_messages


def test_import_adapters_use_stable_forwarder_parser_contracts(tmp_path: Path) -> None:
    """Shared Kiro and Kimi parsers expose the fields offline import consumes."""
    kiro = parse_kiro_jsonl_line(
        json.dumps(
            {
                "kind": "Prompt",
                "data": {
                    "message_id": "kiro-1",
                    "content": [{"kind": "text", "data": "hello"}],
                },
            }
        )
    )
    assert kiro == KiroConversationMessage(message_id="kiro-1", role="user", text="hello")

    wire = tmp_path / "wire.jsonl"
    wire.write_text(
        json.dumps(
            {
                "type": "turn.prompt",
                "origin": {"kind": "user"},
                "input": [{"type": "text", "text": "hello"}],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    items = read_kimi_wire_items(wire, 0)
    assert items == [
        KimiWireItem(
            line_no=0,
            kind="message",
            role="user",
            text="hello",
            response_id="kimi:turn:0",
        )
    ]


@pytest.mark.parametrize("source", ["qwen", "kiro", "pi", "kimi"])
def test_long_source_ids_get_distinct_bounded_response_ids(
    tmp_path: Path,
    source: str,
) -> None:
    """Long native entry ids remain distinct after normalization."""
    native_ids = ("x" * 100 + "a", "x" * 100 + "b")
    if source == "qwen":
        home = tmp_path / "qwen"
        session_id = "qwen-session"
        transcript = home / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
        records = [
            {
                "uuid": native_ids[0],
                "parentUuid": None,
                "type": "user",
                "message": {"parts": [{"text": "first"}]},
            },
            {
                "uuid": native_ids[1],
                "parentUuid": native_ids[0],
                "type": "assistant",
                "message": {"parts": [{"text": "second"}]},
            },
        ]
        loader = load_qwen_session
        loader_kwargs = {"qwen_home": home}
    elif source == "kiro":
        home = tmp_path / "kiro"
        session_id = "kiro-session"
        root = home / ".kiro" / "sessions" / "cli"
        transcript = root / f"{session_id}.jsonl"
        root.mkdir(parents=True)
        (root / f"{session_id}.json").write_text("{}\n", encoding="utf-8")
        records = [
            {
                "kind": kind,
                "data": {
                    "message_id": native_id,
                    "content": [{"kind": "text", "data": text}],
                },
            }
            for kind, native_id, text in zip(
                ("Prompt", "AssistantMessage"),
                native_ids,
                ("first", "second"),
                strict=True,
            )
        ]
        loader = load_kiro_session
        loader_kwargs = {"kiro_home": home}
    elif source == "pi":
        home = tmp_path / "pi"
        session_id = "pi-session"
        transcript = home / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
        records = [
            {"type": "session", "version": 3, "id": session_id},
            {
                "type": "message",
                "id": native_ids[0],
                "parentId": None,
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "message",
                "id": native_ids[1],
                "parentId": native_ids[0],
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "second"}],
                },
            },
        ]
        loader = load_pi_session
        loader_kwargs = {"pi_home": home}
    else:
        home = tmp_path / "kimi"
        session_id = "session_long_ids"
        transcript = home / "sessions" / "wd_repo" / session_id / "agents" / "main" / "wire.jsonl"
        records = [
            {
                "type": "context.append_loop_event",
                "event": {
                    "type": "content.part",
                    "uuid": native_id,
                    "part": {"type": "text", "text": text},
                },
            }
            for native_id, text in zip(native_ids, ("first", "second"), strict=True)
        ]
        loader = load_kimi_session
        loader_kwargs = {"kimi_home": home}

    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    response_ids = [item.response_id for item in loader(session_id, **loader_kwargs).items]
    assert len(response_ids) == 2
    assert response_ids[0] != response_ids[1]
    assert all(len(response_id) <= 64 for response_id in response_ids)


class _FakeImportClient:
    """Stand-in for the import server's OpenCode client."""

    def __init__(
        self,
        *,
        sessions: list[OpenCodeSession] | None = None,
        session: OpenCodeSession | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        self._sessions = sessions or []
        self._session = session
        self._messages = messages or []
        self.list_limits: list[int] = []

    async def list_root_sessions(self, *, limit: int = 100) -> list[OpenCodeSession]:
        self.list_limits.append(limit)
        return self._sessions

    async def get_session(self, session_id: str) -> OpenCodeSession | None:
        return self._session if self._session and self._session.id == session_id else None

    async def list_messages(
        self, session_id: str, *, after_id: str | None = None
    ) -> list[dict[str, Any]]:
        return self._messages


def _use_import_client(monkeypatch: pytest.MonkeyPatch, fake: _FakeImportClient) -> None:
    @contextlib.asynccontextmanager
    async def _fake_cm() -> AsyncIterator[_FakeImportClient]:
        yield fake

    monkeypatch.setattr(local_import, "_opencode_import_client", _fake_cm)
    monkeypatch.setattr(local_import, "_opencode_user_store_exists", lambda: True)


def _session(session_id: str, *, updated: int, parent: str | None = None) -> OpenCodeSession:
    return OpenCodeSession(
        id=session_id,
        parent_id=parent,
        raw={"id": session_id, "time": {"created": 1, "updated": updated}},
    )


def test_list_recent_opencode_sessions_uses_server_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Batch discovery lists top-level sessions across projects, newest first."""
    fake = _FakeImportClient(
        sessions=[
            _session("ses_old", updated=10),
            _session("ses_child", updated=30, parent="ses_parent"),
            _session("ses_new", updated=20),
            _session("--help", updated=40),
        ]
    )
    _use_import_client(monkeypatch, fake)

    assert list_recent_local_session_ids("opencode", limit=2) == ("ses_new", "ses_old")
    assert fake.list_limits == [2]


@pytest.mark.parametrize(
    "error",
    [
        OpenCodeClientError("list failed: 500", status_code=500),
        httpx.ReadTimeout("slow import server"),
    ],
    ids=["status", "transport"],
)
def test_list_recent_opencode_sessions_reports_server_failures_as_not_found(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    """A failing import server must not abort the caller's cross-harness listing."""

    class _FailingClient(_FakeImportClient):
        async def list_root_sessions(self, *, limit: int = 100) -> list[OpenCodeSession]:
            raise error

    _use_import_client(monkeypatch, _FailingClient())

    with pytest.raises(SessionImportNotFoundError, match="OpenCode session list failed"):
        list_recent_local_session_ids("opencode", limit=2)


def test_list_recent_opencode_sessions_without_store_skips_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No local OpenCode DB means no sessions, without starting a server."""

    @contextlib.asynccontextmanager
    async def _fail_cm() -> AsyncIterator[_FakeImportClient]:
        raise AssertionError("the import server must not start without a store")
        yield  # pragma: no cover

    monkeypatch.setattr(local_import, "_opencode_import_client", _fail_cm)
    monkeypatch.setattr(local_import, "_opencode_user_store_exists", lambda: False)

    assert list_recent_local_session_ids("opencode", limit=5) == ()


def test_opencode_user_store_exists(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert local_import._opencode_user_store_exists() is False
    (tmp_path / "opencode").mkdir()
    (tmp_path / "opencode" / "opencode.db").write_bytes(b"")
    assert local_import._opencode_user_store_exists() is True


def test_opencode_user_store_exists_honours_opencode_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Discovery checks the same DB the import snapshots, even outside the data dir."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    custom = tmp_path / "elsewhere" / "custom.db"
    monkeypatch.setenv("OPENCODE_DB", str(custom))
    assert local_import._opencode_user_store_exists() is False
    custom.parent.mkdir()
    custom.write_bytes(b"")
    assert local_import._opencode_user_store_exists() is True


def test_opencode_import_client_reports_missing_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    def _missing(_path: str | None = None) -> str:
        raise OpenCodeCliNotFoundError("opencode CLI not found on PATH")

    monkeypatch.setattr(local_import, "find_opencode_cli", _missing)

    async def _open() -> None:
        async with local_import._opencode_import_client():
            pass

    with pytest.raises(SessionImportNotFoundError, match="not found"):
        local_import._run_opencode_import(_open())


class _FakeImportServer:
    """Records how the import server is built, started, and stopped."""

    instances: list[_FakeImportServer] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.base_url = "http://127.0.0.1:1"
        self.auth_secret = "pw"
        self.started = False
        self.closed = False
        _FakeImportServer.instances.append(self)

    async def start(self) -> None:
        self.started = True

    async def close(self) -> None:
        self.closed = True


class _FakeHttpClient:
    def __init__(self, *, fail_close: bool = False) -> None:
        self.fail_close = fail_close
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True
        if self.fail_close:
            raise RuntimeError("aclose failed")


def _patch_import_server(
    monkeypatch: pytest.MonkeyPatch,
    *,
    snapshot_ok: bool,
    client: _FakeHttpClient | None = None,
) -> list[tuple[Path, Path]]:
    snapshots: list[tuple[Path, Path]] = []

    def _snapshot(source: Path, dest_bridge_dir: Path) -> bool:
        snapshots.append((source, dest_bridge_dir))
        return snapshot_ok

    _FakeImportServer.instances = []
    monkeypatch.setattr(local_import, "find_opencode_cli", lambda _path=None: "/fake/opencode")
    monkeypatch.setattr(local_import, "snapshot_opencode_database", _snapshot)
    monkeypatch.setattr(local_import, "OpenCodeNativeServer", _FakeImportServer)
    monkeypatch.setattr(
        local_import, "client_for_state", lambda **_kwargs: client or _FakeHttpClient()
    )
    # Never inspect the developer's real OpenCode store.
    monkeypatch.setattr(local_import, "_opencode_store_is_v1", lambda _db: False)
    return snapshots


def test_opencode_import_client_serves_a_snapshot_of_the_user_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The import server boots on a copy, never on the user's live store."""
    user_db = tmp_path / "custom.db"
    monkeypatch.setenv("OPENCODE_DB", str(user_db))
    snapshots = _patch_import_server(monkeypatch, snapshot_ok=True)

    async def _open() -> None:
        async with local_import._opencode_import_client():
            pass

    local_import._run_opencode_import(_open())

    [server] = _FakeImportServer.instances
    assert snapshots == [(user_db, server.kwargs["bridge_dir"])]
    assert "user_data_store" not in server.kwargs
    assert server.started and server.closed


def test_opencode_import_client_reports_failed_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_import_server(monkeypatch, snapshot_ok=False)

    async def _open() -> None:
        async with local_import._opencode_import_client():
            pass

    with pytest.raises(SessionImportNotFoundError, match="could not be copied"):
        local_import._run_opencode_import(_open())
    assert _FakeImportServer.instances == []


@pytest.mark.parametrize(
    ("tables", "message"),
    [
        (["session"], "written by OpenCode 1.x"),
        (["session", "session_v2"], "could not be copied"),
    ],
    ids=["v1-store", "v2-store"],
)
def test_opencode_import_client_names_a_v1_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tables: list[str], message: str
) -> None:
    """A store still on OpenCode 1.x's schema is reported as such, not as a copy failure."""
    user_db = tmp_path / "opencode.db"
    with contextlib.closing(sqlite3.connect(user_db)) as conn:
        for table in tables:
            conn.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY)")
    store_is_v1 = local_import._opencode_store_is_v1
    _patch_import_server(monkeypatch, snapshot_ok=False)
    monkeypatch.setattr(local_import, "opencode_db_path", lambda: user_db)
    monkeypatch.setattr(local_import, "_opencode_store_is_v1", store_is_v1)

    async def _open() -> None:
        async with local_import._opencode_import_client():
            pass

    with pytest.raises(SessionImportNotFoundError, match=message):
        local_import._run_opencode_import(_open())


def test_opencode_import_client_stops_server_when_client_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeHttpClient(fail_close=True)
    _patch_import_server(monkeypatch, snapshot_ok=True, client=client)

    async def _open() -> None:
        async with local_import._opencode_import_client():
            pass

    with pytest.raises(RuntimeError, match="aclose failed"):
        local_import._run_opencode_import(_open())
    [server] = _FakeImportServer.instances
    assert client.closed and server.closed


_V2_MESSAGES: list[dict[str, Any]] = [
    {
        "id": "msg_user",
        "type": "user",
        "text": "inspect TODO.md",
        "files": [
            {
                "data": "AAAA",
                "mime": "image/png",
                "source": {"type": "inline"},
                "name": "shot.png",
            },
            {
                "data": "Zm9v",
                "mime": "text/plain",
                "source": {"type": "inline"},
                "name": "notes.txt",
            },
        ],
        "time": {"created": 1},
    },
    {
        "id": "msg_model",
        "type": "model-switched",
        "model": {"id": "m", "providerID": "p"},
        "time": {"created": 2},
    },
    {
        "id": "msg_assistant",
        "type": "assistant",
        "agent": "build",
        "model": {"id": "claude-sonnet-4-5", "providerID": "anthropic"},
        "time": {"created": 3, "completed": 4},
        "content": [
            {"type": "reasoning", "text": "private reasoning"},
            {"type": "text", "text": "Checking."},
            {
                "type": "tool",
                "id": "call_1",
                "name": "shell",
                "state": {
                    "status": "completed",
                    "input": {"command": "rg TODO"},
                    "content": [{"type": "text", "text": "TODO.md:1:item"}],
                    "metadata": {},
                },
                "time": {"created": 3},
            },
            {"type": "text", "text": "Done."},
        ],
    },
    {"id": "msg_seed", "type": "synthetic", "text": "seeded context", "time": {"created": 5}},
    {
        "id": "msg_failed",
        "type": "assistant",
        "agent": "build",
        "model": {"id": "claude-sonnet-4-5", "providerID": "anthropic"},
        "time": {"created": 6},
        "content": [
            {
                "type": "tool",
                "id": "call_2",
                "name": "edit",
                "state": {
                    "status": "error",
                    "input": {"path": "a.py"},
                    "error": {"type": "permission", "message": "denied by policy"},
                },
                "time": {"created": 6},
            },
            {
                "type": "tool",
                "id": "call_3",
                "name": "shell",
                "state": {"status": "streaming", "input": '{"command": "l'},
                "time": {"created": 6},
            },
        ],
    },
]


def test_load_opencode_session_maps_v2_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    """v2 typed messages map to ordered Omnigent items."""
    fake = _FakeImportClient(
        session=OpenCodeSession(
            id="ses_import",
            title="OpenCode session title",
            directory="/repo",
            raw={"id": "ses_import", "location": {"directory": "/repo"}},
        ),
        messages=_V2_MESSAGES,
    )
    _use_import_client(monkeypatch, fake)

    imported = load_opencode_session("ses_import")
    dumped = [item.data.model_dump(mode="json", exclude_none=True) for item in imported.items]

    assert imported.source == "opencode"
    assert imported.external_session_id == "ses_import"
    assert imported.workspace == "/repo"
    assert imported.native_title == "OpenCode session title"
    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "function_call",
        "function_call_output",
        "message",
        "function_call",
        "function_call_output",
        "function_call",
    ]
    assert dumped[0] == {
        "role": "user",
        "content": [
            {"type": "input_text", "text": "inspect TODO.md"},
            {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            {"type": "input_text", "text": "[attachment: notes.txt]"},
        ],
    }
    assert dumped[1] == {
        "role": "assistant",
        "agent": "opencode-native-ui",
        "content": [{"type": "output_text", "text": "Checking."}],
    }
    assert dumped[2] == {
        "agent": "opencode-native-ui",
        "name": "shell",
        "arguments": '{"command":"rg TODO"}',
        "call_id": "call_1",
    }
    assert dumped[3] == {"call_id": "call_1", "output": "TODO.md:1:item"}
    assert dumped[4]["content"] == [{"type": "output_text", "text": "Done."}]
    assert dumped[6] == {"call_id": "call_2", "output": "[error] denied by policy"}
    assert dumped[7]["arguments"] == '{"command": "l'
    assert {item.response_id for item in imported.items[1:5]} == {"opencode:msg_assistant"}


def test_load_opencode_session_parses_captured_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """The recon capture of a real 2.0.x turn imports with a shell call."""
    messages = load_messages()["data"]
    fake = _FakeImportClient(
        session=OpenCodeSession(id="ses_fixture", raw={"id": "ses_fixture"}),
        messages=messages,
    )
    _use_import_client(monkeypatch, fake)

    imported = load_opencode_session("ses_fixture")

    kinds = [item.type for item in imported.items]
    assert kinds[0] == "message"
    assert "function_call" in kinds
    calls = [
        item.data.model_dump(mode="json")
        for item in imported.items
        if item.type == "function_call"
    ]
    assert any(call["name"] == "shell" for call in calls)


def test_load_opencode_session_rejects_unsafe_or_missing_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unsafe ids and unknown sessions are reported as not found."""
    with pytest.raises(SessionImportNotFoundError, match="was not found"):
        load_opencode_session("--help")

    _use_import_client(monkeypatch, _FakeImportClient(session=None))
    with pytest.raises(SessionImportNotFoundError, match="was not found"):
        load_opencode_session("ses_missing")


def test_load_opencode_session_without_history(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _FakeImportClient(
        session=OpenCodeSession(id="ses_empty", raw={"id": "ses_empty"}),
        messages=[{"id": "msg_s", "type": "synthetic", "text": "x", "time": {"created": 1}}],
    )
    _use_import_client(monkeypatch, fake)
    with pytest.raises(SessionImportNotFoundError, match="no importable history"):
        load_opencode_session("ses_empty")


def test_load_opencode_session_with_a_message_type_that_is_not_a_string_is_malformed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeImportClient(
        session=OpenCodeSession(id="ses_bad", raw={"id": "ses_bad"}),
        messages=[{"id": "msg_b", "type": 5, "text": "kept", "time": {"created": 1}}],
    )
    _use_import_client(monkeypatch, fake)
    with pytest.raises(json.JSONDecodeError):
        load_opencode_session("ses_bad")


def test_load_opencode_session_with_an_unrecognised_message_type_is_skipped_as_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A decodable message of a type the loader doesn't convert is skipped, as before."""
    fake = _FakeImportClient(
        session=OpenCodeSession(id="ses_mystery", raw={"id": "ses_mystery"}),
        messages=[{"id": "msg_m", "type": "mystery", "text": "kept", "time": {"created": 1}}],
    )
    _use_import_client(monkeypatch, fake)
    with pytest.raises(SessionImportEmptyError):
        load_opencode_session("ses_mystery")


def test_load_claude_session_normalizes_parent_transcript(tmp_path: Path) -> None:
    """Claude parent messages and tools become ordinary Omnigent items."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "type": "user",
            "uuid": "user-1",
            "cwd": "/repo",
            "message": {"role": "user", "content": "inspect TODO.md"},
        },
        {
            "type": "assistant",
            "uuid": "assistant-1",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "toolu_read_1",
                        "name": "Read",
                        "input": {"file_path": "TODO.md"},
                    }
                ],
            },
        },
        {
            "type": "user",
            "uuid": "result-1",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "toolu_read_1",
                        "content": "contents",
                    }
                ],
            },
        },
        {
            "type": "assistant",
            "uuid": "assistant-2",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records),
        encoding="utf-8",
    )
    # A same-id sub-agent transcript must never be selected as the parent.
    subagent = tmp_path / "projects" / "-repo" / "subagents" / f"{session_id}.jsonl"
    subagent.parent.mkdir()
    subagent.write_text("{}\n", encoding="utf-8")

    imported = load_claude_session(session_id, claude_home=tmp_path)

    assert imported.source == "claude"
    assert imported.external_session_id == session_id
    assert imported.workspace == "/repo"
    assert imported.title == "inspect TODO.md"
    assert [item.type for item in imported.items] == [
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert imported.items[1].data.model_dump()["call_id"] == "toolu_read_1"
    assert imported.items[3].data.model_dump()["agent"] == "claude-native-ui"


def _write_claude_transcript_with_titles(
    tmp_path: Path,
    session_id: str,
    *,
    ai_title: str | None,
    custom_title: str | None,
) -> None:
    """Write a minimal Claude transcript, optionally stamped with title lines."""
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records: list[dict[str, object]] = [
        {
            "type": "user",
            "uuid": "user-1",
            "cwd": "/repo",
            "message": {"role": "user", "content": "inspect TODO.md"},
        }
    ]
    if ai_title is not None:
        records.append({"type": "ai-title", "aiTitle": ai_title, "sessionId": session_id})
    if custom_title is not None:
        records.append(
            {"type": "custom-title", "customTitle": custom_title, "sessionId": session_id}
        )
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )


def test_load_claude_session_prefers_custom_title_over_ai_title(tmp_path: Path) -> None:
    """A user rename (custom-title) wins over the generated ai-title."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_titles(
        tmp_path, session_id, ai_title="Generated summary", custom_title="My renamed thread"
    )

    imported = load_claude_session(session_id, claude_home=tmp_path)

    assert imported.native_title == "My renamed thread"
    assert imported.title == "My renamed thread"


def test_load_claude_session_falls_back_to_ai_title(tmp_path: Path) -> None:
    """With no rename, the generated ai-title is used over the first message."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_titles(
        tmp_path, session_id, ai_title="Generated summary", custom_title=None
    )

    imported = load_claude_session(session_id, claude_home=tmp_path)

    assert imported.native_title == "Generated summary"
    assert imported.title == "Generated summary"


def test_load_claude_session_synthesizes_title_without_native(tmp_path: Path) -> None:
    """No title lines → the title is synthesized from the first user message."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_titles(tmp_path, session_id, ai_title=None, custom_title=None)

    imported = load_claude_session(session_id, claude_home=tmp_path)

    assert imported.native_title is None
    assert imported.title == "inspect TODO.md"


def test_load_claude_session_rejects_an_omnigent_resume_copy(tmp_path: Path) -> None:
    """Copy provenance survives transcript rewrites without transient bridge state."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_titles(tmp_path, session_id, ai_title=None, custom_title=None)
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    assert load_claude_session(session_id, claude_home=tmp_path).title == "inspect TODO.md"
    transcript.with_suffix(".omnigent-resume-copy").touch()

    with pytest.raises(SessionImportNotFoundError, match="resume copy"):
        load_claude_session(session_id, claude_home=tmp_path)

    transcript.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "Later turn"}}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(SessionImportNotFoundError, match="resume copy"):
        load_claude_session(session_id, claude_home=tmp_path)


def test_load_claude_session_rejects_empty_history(tmp_path: Path) -> None:
    """An empty Claude transcript cannot create a claimed import."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.touch()

    with pytest.raises(SessionImportNotFoundError, match="no importable history"):
        load_claude_session(session_id, claude_home=tmp_path)


def _write_claude_transcript_with_compaction(tmp_path: Path, session_id: str) -> Path:
    """Write a transcript with a compaction summary splitting two turns."""
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "type": "user",
            "uuid": "user-pre",
            "cwd": "/repo",
            "message": {"role": "user", "content": "first question before compaction"},
        },
        {
            "type": "assistant",
            "uuid": "assistant-pre",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "early reply"}]},
        },
        {
            "type": "user",
            "uuid": "compact-1",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "summary of the conversation so far"},
        },
        {
            "type": "user",
            "uuid": "user-post",
            "message": {"role": "user", "content": "follow-up after compaction"},
        },
        {
            "type": "assistant",
            "uuid": "assistant-post",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "later reply"}]},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    return transcript


def test_load_claude_session_keeps_full_history_below_size_threshold(tmp_path: Path) -> None:
    """A small transcript imports whole, even when it contains a compaction summary."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_compaction(tmp_path, session_id)

    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.trimmed is False

    # Pre-compaction turn, the summary, and the post-compaction turn all present.
    texts = [
        block["text"]
        for item in imported.items
        for block in item.data.model_dump().get("content", [])
        if isinstance(block, dict) and "text" in block
    ]
    assert "first question before compaction" in texts
    assert "summary of the conversation so far" in texts
    assert "follow-up after compaction" in texts


def test_load_claude_session_trims_to_last_compaction_when_large(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A transcript past the size threshold imports only from the last compaction summary."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_compaction(tmp_path, session_id)
    # Force the large-file path without writing multiple megabytes.
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    with caplog.at_level("WARNING", logger=local_import.__name__):
        imported = load_claude_session(session_id, claude_home=tmp_path)

    # A compaction that names no kept turns is not incomplete.
    assert "metadata is incomplete" not in caplog.text
    assert imported.trimmed is True

    texts = [
        block["text"]
        for item in imported.items
        for block in item.data.model_dump().get("content", [])
        if isinstance(block, dict) and "text" in block
    ]
    # Pre-compaction records the live agent no longer sees are dropped; the
    # summary and everything after it are kept.
    assert "first question before compaction" not in texts
    assert "early reply" not in texts
    assert "summary of the conversation so far" in texts
    assert "follow-up after compaction" in texts
    assert "later reply" in texts


def test_load_claude_session_large_without_compaction_imports_all(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large transcript that never compacted keeps its full history."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_titles(tmp_path, session_id, ai_title=None, custom_title=None)
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.trimmed is False

    # No isCompactSummary boundary → trimming is a no-op, first message stays.
    assert imported.title == "inspect TODO.md"
    assert imported.items


def test_load_claude_session_trims_to_final_compaction_with_multiple(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With several compactions, only the last boundary onward is imported."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "type": "user",
            "uuid": "user-0",
            "cwd": "/repo",
            "message": {"role": "user", "content": "original"},
        },
        {
            "type": "user",
            "uuid": "compact-1",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "first summary"},
        },
        {
            "type": "user",
            "uuid": "compact-2",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "second summary"},
        },
        {
            "type": "user",
            "uuid": "user-final",
            "message": {"role": "user", "content": "after second"},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.trimmed is True

    texts = [
        block["text"]
        for item in imported.items
        for block in item.data.model_dump().get("content", [])
        if isinstance(block, dict) and "text" in block
    ]
    assert "original" not in texts
    assert "first summary" not in texts
    assert "second summary" in texts
    assert "after second" in texts


def _retained_compaction_records(
    session_id: str, *, segment_only: bool = False
) -> list[dict[str, Any]]:
    """The shared kept-turns compaction, plus one turn after it."""
    return [
        *retained_compaction_transcript(session_id=session_id, segment_only=segment_only),
        claude_record("user", "next", "summary", "post-compaction request", session_id=session_id),
    ]


def _compact_metadata(records: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``compactMetadata`` of the records' compaction boundary."""
    return next(record for record in records if record.get("type") == "system")["compactMetadata"]


def _write_claude_records(tmp_path: Path, session_id: str, records: list[dict[str, Any]]) -> Path:
    """Write ``records`` as the session's transcript under a fake Claude home."""
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    return transcript


@pytest.mark.parametrize("segment_only", [False, True], ids=["messages", "segment"])
@pytest.mark.parametrize("request_written_last", [False, True], ids=["as-written", "reordered"])
def test_load_claude_session_trim_keeps_the_turns_the_compaction_kept(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    segment_only: bool,
    request_written_last: bool,
) -> None:
    """A trimmed import keeps the turns Claude kept outside its summary, after the summary.

    They follow the compaction's own order, as the live snapshot does, even when the
    file has them in another order. The turn before them stays summarized.
    """
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    records = _retained_compaction_records(session_id, segment_only=segment_only)
    call = next(record for record in records if record["uuid"] == "call")
    call["message"]["content"].insert(0, {"type": "text", "text": "reading the file"})
    if request_written_last:
        records.insert(3, records.pop(1))
    _write_claude_records(tmp_path, session_id, records)
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.trimmed is True

    data = [item.data.model_dump(exclude_none=True) for item in imported.items]
    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "message",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert data[0]["content"][0]["text"] == "summary of older context"
    assert data[1]["content"][0]["text"] == "continue the retained request"
    assert data[2]["content"][0]["text"] == "reading the file"
    assert (data[3]["call_id"], data[4]["call_id"]) == ("call-1", "call-1")
    assert data[4]["output"] == "retained tool result"
    assert data[5]["content"][0]["text"] == "post-compaction request"
    # The kept request is the first real user turn left, so it titles the import.
    assert imported.title == "continue the retained request"


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("names-none", None),
        ("message-missing", "Claude retained message is not available yet"),
        ("segment-missing", "Incomplete Claude preserved segment"),
    ],
)
def test_load_claude_session_trim_starts_at_the_summary_without_kept_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fault: str,
    reason: str | None,
) -> None:
    """A boundary that names no kept turns, or names a missing one, trims from the summary on.

    Naming none is the usual case and stays quiet; a missing record logs why.
    """
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    records = _retained_compaction_records(session_id, segment_only=fault == "segment-missing")
    metadata = _compact_metadata(records)
    if fault == "names-none":
        del metadata["preservedMessages"], metadata["preservedSegment"]
    elif fault == "segment-missing":
        metadata["preservedSegment"]["tailUuid"] = "missing"
    else:
        metadata["preservedMessages"]["uuids"].append("missing")
    _write_claude_records(tmp_path, session_id, records)
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    with caplog.at_level("WARNING", logger=local_import.__name__):
        imported = load_claude_session(session_id, claude_home=tmp_path)

    texts = [item.data.model_dump()["content"][0]["text"] for item in imported.items]
    assert imported.trimmed is True
    assert texts == ["summary of older context", "post-compaction request"]
    if reason is None:
        assert "metadata is incomplete" not in caplog.text
    else:
        assert f"Claude compaction metadata is incomplete ({reason})" in caplog.text


def test_claude_compaction_records_hold_turns_only_when_a_compaction_names_kept_ones(
    tmp_path: Path,
) -> None:
    """Without kept-turn metadata, a trim reads only the compaction's own records."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    records = _retained_compaction_records(session_id)
    transcript = _write_claude_records(tmp_path, session_id, records)

    assert set(local_import._claude_compaction_records(transcript)) == {
        record["uuid"] for record in records
    }

    metadata = _compact_metadata(records)
    del metadata["preservedMessages"], metadata["preservedSegment"]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    assert set(local_import._claude_compaction_records(transcript)) == {"boundary", "summary"}


def test_load_claude_session_trims_at_real_two_mb_threshold(tmp_path: Path) -> None:
    """Past the real 2 MB threshold, pre-compaction records are dropped (no patch)."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    filler = "x" * 4096  # ~4 KB per record; ~600 records clears 2 MB.
    records: list[dict[str, object]] = [
        {
            "type": "user",
            "uuid": f"pre-{i}",
            "cwd": "/repo",
            "message": {"role": "user", "content": f"pre-compaction {i} {filler}"},
        }
        for i in range(600)
    ]
    records.append(
        {
            "type": "user",
            "uuid": "compact-1",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "post compaction summary marker"},
        }
    )
    records.append(
        {
            "type": "user",
            "uuid": "post-1",
            "message": {"role": "user", "content": "question after compaction marker"},
        }
    )
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )
    assert transcript.stat().st_size > 2 * 1024 * 1024

    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.trimmed is True

    texts = [
        block["text"]
        for item in imported.items
        for block in item.data.model_dump().get("content", [])
        if isinstance(block, dict) and "text" in block
    ]
    assert not any(text.startswith("pre-compaction") for text in texts)
    assert any("post compaction summary marker" in text for text in texts)
    assert any("question after compaction marker" in text for text in texts)


def _claude_cold_resume_context(
    imported: LocalSessionImport, *, cwd: Path
) -> list[tuple[str, object]]:
    """Each message a cold resume sends Claude from the import, as ``(role, content)``."""
    from omnigent.harnesses.claude_native.main import (
        _claude_transcript_records_from_session_items,
    )

    stored_items = [
        {
            "id": f"item_{index}",
            "type": item.type,
            "response_id": item.response_id,
            **item.data.model_dump(mode="json", exclude_none=True),
        }
        for index, item in enumerate(imported.items)
    ]
    records = _claude_transcript_records_from_session_items(
        stored_items,
        session_id="conv_import",
        external_session_id=imported.external_session_id,
        cwd=cwd,
        bridge_dir=cwd,
    )
    return [
        (record["message"]["role"], record["message"]["content"])
        for record in records
        if isinstance(record.get("message"), dict)
    ]


_KEPT_TURNS_RESUME = [
    ("user", "summary of older context"),
    ("user", "continue the retained request"),
    (
        "assistant",
        [{"type": "tool_use", "id": "call-1", "name": "Read", "input": {"file_path": "test.txt"}}],
    ),
    (
        "user",
        [{"type": "tool_result", "tool_use_id": "call-1", "content": "retained tool result"}],
    ),
]


@pytest.mark.parametrize("segment_only", [False, True], ids=["messages", "segment"])
def test_load_claude_session_full_history_keeps_every_turn_and_resumes_where_the_agent_did(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    segment_only: bool,
) -> None:
    """``full_history`` keeps the summarized turns, and a resume matches the trimmed import.

    The summary becomes a compaction item whose context is the summary, then the turns
    the compaction kept, so a cold resume starts from them as the agent did.
    """
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_records(
        tmp_path, session_id, _retained_compaction_records(session_id, segment_only=segment_only)
    )
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)
    assert not imported.trimmed

    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "function_call",
        "function_call_output",
        "compaction",
        "message",
    ]
    assert imported.items[4].data.model_dump()["summary"] == "summary of older context"
    assert not imported.trimmed
    resumed = _claude_cold_resume_context(imported, cwd=tmp_path)
    assert resumed == [*_KEPT_TURNS_RESUME, ("user", "post-compaction request")]
    trimmed = load_claude_session(session_id, claude_home=tmp_path)
    assert _claude_cold_resume_context(trimmed, cwd=tmp_path) == resumed


def test_load_claude_session_full_history_resumes_from_a_summary_that_kept_no_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A compaction that kept nothing resumes from its summary, as the trimmed import does."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_compaction(tmp_path, session_id)
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "compaction",
        "message",
        "message",
    ]
    resumed = _claude_cold_resume_context(imported, cwd=tmp_path)
    assert resumed == [
        ("user", "summary of the conversation so far"),
        ("user", "follow-up after compaction"),
        ("assistant", [{"type": "text", "text": "later reply"}]),
    ]
    trimmed = load_claude_session(session_id, claude_home=tmp_path)
    assert _claude_cold_resume_context(trimmed, cwd=tmp_path) == resumed


def test_load_claude_session_full_history_with_two_compactions_resumes_from_the_second(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each summary becomes a compaction item; resume and the item cap use the last one."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    turns = [
        ("user-0", False, "original"),
        ("compact-1", True, "first summary"),
        ("user-between", False, "between compactions"),
        ("compact-2", True, "second summary"),
        ("user-final", False, "after second"),
    ]
    transcript.write_text(
        "".join(
            json.dumps(
                {
                    "type": "user",
                    "uuid": uuid_value,
                    "cwd": "/repo",
                    "isCompactSummary": is_summary,
                    "message": {"role": "user", "content": text},
                }
            )
            + "\n"
            for uuid_value, is_summary, text in turns
        ),
        encoding="utf-8",
    )

    imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    assert [item.type for item in imported.items] == [
        "message",
        "compaction",
        "message",
        "compaction",
        "message",
    ]
    assert [
        item.data.model_dump()["summary"] for item in imported.items if item.type == "compaction"
    ] == ["first summary", "second summary"]
    assert _claude_cold_resume_context(imported, cwd=tmp_path) == [
        ("user", "second summary"),
        ("user", "after second"),
    ]

    monkeypatch.setattr(local_import, "MAX_IMPORT_ITEMS", 4)
    capped = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    assert [item.type for item in capped.items] == ["compaction", "message"]
    assert capped.items[0].data.model_dump()["summary"] == "second summary"
    assert capped.trimmed


@pytest.mark.parametrize("content", ["", [], [{"type": "text", "text": "  "}]])
def test_load_claude_session_full_history_resumes_from_fallback_text_for_an_empty_summary(
    tmp_path: Path,
    content: object,
) -> None:
    """An empty summary shows and resumes from the fallback text, never an empty turn."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "type": "user",
            "uuid": "u0",
            "cwd": "/repo",
            "message": {"role": "user", "content": "before"},
        },
        {
            "type": "user",
            "uuid": "c1",
            "isCompactSummary": True,
            "message": {"role": "user", "content": content},
        },
        {"type": "user", "uuid": "u1", "message": {"role": "user", "content": "after"}},
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    fallback = local_import._CLAUDE_COMPACTION_FALLBACK_SUMMARY
    assert imported.items[1].data.model_dump()["summary"] == fallback
    assert _claude_cold_resume_context(imported, cwd=tmp_path) == [
        ("user", fallback),
        ("user", "after"),
    ]


def test_load_claude_session_full_history_keeps_a_summary_as_a_message_when_kept_turns_are_missing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Metadata naming a record the transcript lacks leaves no compaction item to resume from.

    The summary stays a message, so a resume replays the whole history instead of
    dropping the turns the compaction kept.
    """
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    records = _retained_compaction_records(session_id)
    _compact_metadata(records)["preservedMessages"]["uuids"].append("missing")
    _write_claude_records(tmp_path, session_id, records)

    with caplog.at_level("WARNING", logger=local_import.__name__):
        imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    assert "compaction" not in [item.type for item in imported.items]
    kept_turns = _KEPT_TURNS_RESUME[1:]
    assert _claude_cold_resume_context(imported, cwd=tmp_path) == [
        ("user", "older context already summarized"),
        *kept_turns,
        ("user", "summary of older context"),
        ("user", "post-compaction request"),
    ]
    assert "Claude compaction metadata is incomplete" in caplog.text


def test_load_claude_session_full_history_trims_to_the_last_compaction_above_the_item_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Past the import's item cap, a full-history import keeps its last compaction onward."""
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_records(tmp_path, session_id, _retained_compaction_records(session_id))
    monkeypatch.setattr(local_import, "MAX_IMPORT_ITEMS", 4)

    imported = load_claude_session(session_id, claude_home=tmp_path, full_history=True)

    assert [item.type for item in imported.items] == ["compaction", "message"]
    assert imported.trimmed
    assert _claude_cold_resume_context(imported, cwd=tmp_path) == [
        *_KEPT_TURNS_RESUME,
        ("user", "post-compaction request"),
    ]


def test_load_claude_session_titles_from_user_message_not_compaction_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A trimmed-to-compaction import titles from a real user turn, not the summary.

    The continuation summary leads the trimmed items, so without flagging it meta
    the title would be "summary of the conversation so far", an instruction-like
    title. It is durable context (is_meta), so the title falls through to the
    first real user message.
    """
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    _write_claude_transcript_with_compaction(tmp_path, session_id)
    monkeypatch.setattr(local_import, "_IMPORT_COMPACT_TRIM_BYTES", 0)

    imported = load_claude_session(session_id, claude_home=tmp_path)

    assert imported.title == "follow-up after compaction"
    # The summary still imports (durable context) but is flagged meta so it is
    # hidden from the user-facing transcript and skipped for the title.
    summary = imported.items[0].data.model_dump()
    assert summary["content"][0]["text"] == "summary of the conversation so far"
    assert summary["is_meta"] is True


def test_list_recent_codex_sessions_excludes_non_interactive_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recent-import lists only interactive Codex sessions, like Codex's own picker.

    ``exec`` runs and sub-agent threads are automation the user never opened
    interactively (their first message is an injected instruction), so they are
    excluded; a rollout predating the ``source`` field defaults to interactive.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge-root")
    sessions = tmp_path / "sessions" / "2026" / "07" / "16"
    sessions.mkdir(parents=True)
    cases = {
        "019f7777-0001-7000-8000-00000000000c": ("cli", 4),
        "019f7777-0001-7000-8000-00000000000e": ("exec", 3),
        "019f7777-0001-7000-8000-00000000000a": ({"subagent": {"review": {}}}, 2),
        "019f7777-0001-7000-8000-00000000000f": (None, 1),  # no source field
    }
    for session_id, (source, modified_at) in cases.items():
        rollout = sessions / f"rollout-2026-07-16T00-00-0{modified_at}-{session_id}.jsonl"
        payload: dict[str, object] = {"id": session_id, "cwd": "/repo"}
        if source is not None:
            payload["source"] = source
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": payload}) + "\n",
            encoding="utf-8",
        )
        os.utime(rollout, (modified_at, modified_at))

    recent = list_recent_local_session_ids("codex", limit=10)

    # cli (newest) and the source-less legacy rollout only; exec + subagent dropped.
    assert recent == (
        "019f7777-0001-7000-8000-00000000000c",
        "019f7777-0001-7000-8000-00000000000f",
    )


def test_imported_teammate_context_preserves_assistant_response_identity(tmp_path: Path) -> None:
    session_id = "a1b2c3d4-1234-5678-9abc-def012345678"
    transcript = tmp_path / "projects" / "-repo" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        ("assistant", "Before"),
        ("user", '<teammate-message teammate_id="reviewer">Done.</teammate-message>'),
        ("assistant", "After"),
        ("user", "A new question"),
        ("assistant", "A new answer"),
    ]
    transcript.write_text(
        "".join(
            json.dumps(
                {"type": role, "uuid": str(index), "message": {"role": role, "content": text}}
            )
            + "\n"
            for index, (role, text) in enumerate(records)
        ),
        encoding="utf-8",
    )
    imported = load_claude_session(session_id, claude_home=tmp_path)
    assert imported.title == "A new question"
    assert imported.items[1].data.is_meta is True
    assert imported.items[1].data.content[0]["text"] == records[1][1]
    assert not imported.items[3].data.model_dump().get("is_meta")
    assert imported.items[0].response_id == imported.items[2].response_id
    assert imported.items[4].response_id != imported.items[2].response_id


def test_list_recent_claude_sessions_orders_parents_and_applies_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery skips subagents and resume copies before taking the newest parents."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    project = tmp_path / "projects" / "-repo"
    project.mkdir(parents=True)
    transcripts = [
        (project / "old.jsonl", 1),
        (project / "middle.jsonl", 2),
        (project / "new.jsonl", 3),
    ]
    for path, modified_at in transcripts:
        path.touch()
        os.utime(path, (modified_at, modified_at))
    subagent = project / "subagents" / "subagent.jsonl"
    subagent.parent.mkdir()
    subagent.touch()
    os.utime(subagent, (4, 4))
    resume_copy = project / "copy.jsonl"
    resume_copy.touch()
    os.utime(resume_copy, (5, 5))
    resume_copy.with_suffix(".omnigent-resume-copy").touch()

    recent = list_recent_local_session_ids("claude", limit=2)

    assert recent == ("new", "middle")


def test_load_codex_session_normalizes_response_items(tmp_path: Path) -> None:
    """Codex response items retain turn grouping and omit scaffolding."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = (
        tmp_path
        / "sessions"
        / "2026"
        / "07"
        / "15"
        / f"rollout-2026-07-15T12-00-00-{session_id}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    records = [
        {
            "type": "session_meta",
            "payload": {"id": session_id, "cwd": "/repo"},
        },
        {
            "type": "turn_context",
            "payload": {"turn_id": "turn_1", "cwd": "/repo"},
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "internal"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": "<environment_context>\n<cwd>/repo</cwd>\n</environment_context>",
                    }
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "inspect TODO.md"},
                    {"type": "input_image", "image_url": "data:image/png;base64,abc"},
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "shell",
                "arguments": '{"command":"cat TODO.md"}',
                "call_id": "call_1",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": [
                    {"type": "input_text", "text": "first line\n"},
                    {"type": "input_text", "text": "second line"},
                ],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "*** Begin Patch",
                "call_id": "call_2",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call_2",
                "output": [{"type": "output_text", "text": ""}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call",
                "name": "sleep",
                "namespace": "container",
                "arguments": '{"seconds":2}',
                "call_id": "call_3",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "function_call_output",
                "call_id": "call_3",
                "output": "slept",
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Done."}],
            },
        },
    ]
    rollout.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records),
        encoding="utf-8",
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert imported.source == "codex"
    assert imported.workspace == "/repo"
    assert imported.title == "inspect TODO.md"
    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "function_call",
        "function_call_output",
        "function_call",
        "function_call_output",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert {item.response_id for item in imported.items} == {"codex:turn_1"}
    assert imported.items[0].data.model_dump()["is_meta"] is True
    assert imported.items[1].data.model_dump()["content"][1] == {
        "type": "input_image",
        "image_url": "data:image/png;base64,abc",
    }
    assert imported.items[2].data.model_dump() == {
        "agent": "codex-native-ui",
        "name": "shell",
        "arguments": '{"command":"cat TODO.md"}',
        "call_id": "call_1",
    }
    assert imported.items[3].data.model_dump() == {
        "call_id": "call_1",
        "output": "first line\nsecond line",
    }
    assert imported.items[5].data.model_dump() == {
        "call_id": "call_2",
        "output": "",
    }
    # The Responses backend refuses to continue a thread whose replayed
    # namespaced call lost its namespace, so import must keep it.
    assert imported.items[6].data.model_dump() == {
        "agent": "codex-native-ui",
        "name": "sleep",
        "arguments": '{"seconds":2}',
        "call_id": "call_3",
        "namespace": "container",
    }


def _codex_item_texts(imported: LocalSessionImport) -> list[str]:
    """Flatten the text of every message item in an imported Codex session."""
    return [
        block["text"]
        for item in imported.items
        for block in item.data.model_dump().get("content", [])
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]


def _write_codex_rollout_with_compaction(
    tmp_path: Path,
    session_id: str,
    *,
    extra_pre: list[dict] | None = None,
    compaction: dict[str, object] | None = None,
) -> Path:
    """Write a Codex rollout with a ``compacted`` record between two turns.

    ``compaction`` adds or overrides fields of that record's payload.
    """
    rollout = (
        tmp_path
        / "sessions"
        / "2026"
        / "07"
        / "15"
        / f"rollout-2026-07-15T12-00-00-{session_id}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    records: list[dict] = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": "/repo"}},
        {"type": "turn_context", "payload": {"turn_id": "turn_1", "cwd": "/repo"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "pre compaction question"}],
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "pre compaction answer"}],
            },
        },
    ]
    records.extend(extra_pre or [])
    records.append(
        {
            "type": "compacted",
            "payload": {
                "replacement_history": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "compaction summary baseline"}],
                    }
                ],
                "window_id": 1,
                **(compaction or {}),
            },
        }
    )
    records.extend(
        [
            {"type": "turn_context", "payload": {"turn_id": "turn_2", "cwd": "/repo"}},
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "post compaction question"}],
                },
            },
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "post compaction answer"}],
                },
            },
        ]
    )
    rollout.write_text("".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8")
    return rollout


def _codex_compaction_baselines(imported: LocalSessionImport) -> list[list[str]]:
    """Return the texts carried by each compaction item's ``compacted_messages``, in order."""
    return [
        [
            block["text"]
            for message in item.data.model_dump()["compacted_messages"]
            for block in message.get("content", [])
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        for item in imported.items
        if item.type == "compaction"
    ]


@pytest.mark.parametrize(
    ("compaction", "summary", "window_id"),
    [
        ({}, "[Codex compaction — context was compacted in Codex]", 1),
        (
            {"message": "Summary of turn 1.", "window_id": "01a11f4f-af66-74e3-92a6-6ea6e33fd77d"},
            "Summary of turn 1.",
            "01a11f4f-af66-74e3-92a6-6ea6e33fd77d",
        ),
    ],
    ids=["fallback-summary", "message-and-uuid-window"],
)
def test_load_codex_session_keeps_history_and_records_compaction_boundary(
    tmp_path: Path, compaction: dict[str, object], summary: str, window_id: int | str
) -> None:
    """Every turn stays visible; the ``compacted`` record becomes a compaction item in place.

    Its ``message`` becomes the summary, else a fixed note, and its ``window_id`` is kept.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    _write_codex_rollout_with_compaction(tmp_path, session_id, compaction=compaction)

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "pre compaction question",
        "pre compaction answer",
        "post compaction question",
        "post compaction answer",
    ]
    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "compaction",
        "message",
        "message",
    ]
    # The replacement_history baseline rides on the compaction item, as a live
    # codex-native session persists it, so a cold resume rebuilds the same context.
    assert _codex_compaction_baselines(imported) == [["compaction summary baseline"]]
    compaction_data = imported.items[2].data.model_dump()
    assert compaction_data["summary"] == summary
    assert compaction_data["window_id"] == window_id
    assert imported.title == "pre compaction question"


def test_load_codex_session_records_each_compaction_in_order(tmp_path: Path) -> None:
    """With two compactions, the history between them stays and both baselines are kept."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    extra_pre = [
        {
            "type": "compacted",
            "payload": {
                "replacement_history": [
                    {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "first summary baseline"}],
                    }
                ]
            },
        },
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "between compactions"}],
            },
        },
    ]
    _write_codex_rollout_with_compaction(tmp_path, session_id, extra_pre=extra_pre)

    imported = load_codex_session(session_id, codex_home=tmp_path)

    texts = _codex_item_texts(imported)
    assert "pre compaction question" in texts
    assert "between compactions" in texts
    assert "post compaction question" in texts
    assert _codex_compaction_baselines(imported) == [
        ["first summary baseline"],
        ["compaction summary baseline"],
    ]


def test_load_codex_session_skips_compaction_boundary_without_baseline(tmp_path: Path) -> None:
    """A compacted record with no usable replacement_history adds no compaction item."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = (
        tmp_path
        / "sessions"
        / "2026"
        / "07"
        / "15"
        / f"rollout-2026-07-15T12-00-00-{session_id}.jsonl"
    )
    rollout.parent.mkdir(parents=True)
    records = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": "/repo"}},
        {"type": "turn_context", "payload": {"turn_id": "turn_1", "cwd": "/repo"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "only real turn"}],
            },
        },
        {"type": "compacted", "payload": {"replacement_history": []}},
    ]
    rollout.write_text("".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8")

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["only real turn"]
    assert [item.type for item in imported.items] == ["message"]


def _codex_cold_resume(
    imported: LocalSessionImport, *, cwd: Path
) -> tuple[list[list[str]], list[str]]:
    """Rebuild a Codex rollout from the imported items, as a cold resume does.

    Returns each ``compacted`` record's baseline texts and the message texts replayed after them.
    """
    from omnigent.harnesses.codex_native.main import _codex_rollout_records_from_session_items

    stored_items = [
        {
            "id": f"item_{index}",
            "type": item.type,
            "response_id": item.response_id,
            **item.data.model_dump(mode="json", exclude_none=True),
        }
        for index, item in enumerate(imported.items)
    ]
    records = _codex_rollout_records_from_session_items(
        stored_items,
        session_id="conv_import",
        external_session_id=imported.external_session_id,
        cwd=cwd,
        model_provider="openai",
        cli_version="0.154.0",
    )
    baselines = [
        [entry["content"][0]["text"] for entry in record["payload"]["replacement_history"]]
        for record in records
        if record["type"] == "compacted"
    ]
    replayed = [
        record["payload"]["content"][0]["text"]
        for record in records
        if record["type"] == "response_item" and record["payload"].get("type") == "message"
    ]
    return baselines, replayed


def test_load_codex_session_keeps_full_history_past_two_mb(tmp_path: Path) -> None:
    """A multi-megabyte compacted rollout still imports every turn; size never trims it."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    filler = "x" * 4096
    extra_pre = [
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"pre bulk {i} {filler}"}],
            },
        }
        for i in range(600)
    ]
    rollout = _write_codex_rollout_with_compaction(tmp_path, session_id, extra_pre=extra_pre)
    assert rollout.stat().st_size > 2 * 1024 * 1024

    imported = load_codex_session(session_id, codex_home=tmp_path)

    texts = _codex_item_texts(imported)
    assert sum(text.startswith("pre bulk") for text in texts) == 600
    assert "pre compaction question" in texts
    assert "post compaction question" in texts
    assert _codex_compaction_baselines(imported) == [["compaction summary baseline"]]


@pytest.mark.parametrize(
    ("cap", "json_chars_cap", "compacted", "trimmed"),
    [
        (5, None, True, False),
        (4, None, True, True),
        (2, None, True, True),
        (2, None, False, False),
        (5, 400, True, True),
    ],
    ids=["at-cap", "over-cap", "suffix-over-cap", "over-cap-without-compaction", "over-size-cap"],
)
def test_load_codex_session_trims_to_the_last_compaction_only_above_the_item_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cap: int,
    json_chars_cap: int | None,
    compacted: bool,
    trimmed: bool,
) -> None:
    """Within the item and size caps the whole history imports; past either, the last
    compaction onward.

    A suffix still over a cap is not cut further, and a thread with no compaction
    stays whole, so the import fails for either one.
    """
    monkeypatch.setattr(local_import, "MAX_IMPORT_ITEMS", cap)
    if json_chars_cap is not None:
        monkeypatch.setattr(local_import, "_MAX_IMPORT_ITEMS_JSON_CHARS", json_chars_cap)
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    post = ["post compaction question", "post compaction answer"]
    pre = ["pre compaction question", "pre compaction answer"]
    if compacted:
        _write_codex_rollout_with_compaction(tmp_path, session_id)
    else:
        _write_codex_turns(
            tmp_path / "sessions" / "2026" / "10" / "02" / f"rollout-x-{session_id}.jsonl",
            session_id,
            [(pre[0], pre[1]), (post[0], post[1])],
        )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == (post if trimmed else pre + post)
    assert imported.trimmed is trimmed
    assert imported.items[0].type == ("compaction" if trimmed else "message")
    baseline = [["compaction summary baseline"]] if compacted else []
    assert _codex_compaction_baselines(imported) == baseline
    baselines, replayed = _codex_cold_resume(imported, cwd=tmp_path)
    assert baselines == baseline
    assert replayed == (post if compacted else pre + post)


def _write_codex_rollout(
    tmp_path: Path,
    session_id: str,
    *,
    first_message: str,
    archived: bool = False,
) -> Path:
    """Write a minimal importable Codex rollout with one user message."""
    root = (
        tmp_path / "archived_sessions"
        if archived
        else tmp_path / "sessions" / "2026" / "07" / "15"
    )
    rollout = root / f"rollout-2026-07-15T12-00-00-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {"type": "session_meta", "payload": {"id": session_id, "cwd": "/repo"}},
        {"type": "turn_context", "payload": {"turn_id": "turn_1", "cwd": "/repo"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": first_message}],
            },
        },
    ]
    rollout.write_text("".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8")
    return rollout


def _write_codex_threads_db(
    tmp_path: Path,
    session_id: str,
    *,
    title: str,
    first_user_message: str,
    rollout_path: Path | None = None,
    archived: bool = False,
    legacy_schema: bool = False,
) -> None:
    """Write a codex ``state_5.sqlite`` holding one thread's row."""
    write_codex_thread_store(
        tmp_path,
        [CodexThreadRow(session_id, title, first_user_message, rollout_path, archived)],
        legacy_schema=legacy_schema,
    )


def _write_codex_turns(
    path: Path,
    session_id: str,
    turns: list[tuple[str, str]],
    *,
    start_ordinal: int = 0,
    **meta: object,
) -> int:
    """Write paginated Codex turns from ``start_ordinal``; return the next ordinal."""
    rollout = CodexRollout(session_id, start_ordinal=start_ordinal, **{"cwd": "/repo", **meta})
    for index, (question, answer) in enumerate(turns, start=1):
        rollout.turn(index, question, answer)
    rollout.write(path)
    return rollout.next_ordinal


@pytest.mark.parametrize(
    "home_name", ["codex", "codex?query", "codex#fragment", "codex%3F", "co dex"]
)
def test_load_codex_session_reads_rollout_named_by_threads_rollout_path(
    tmp_path: Path, home_name: str
) -> None:
    """The state DB's rollout_path wins over an older rollout whose filename matches the id.

    URI metacharacters in the Codex home path must not break the read-only state DB open.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    home = tmp_path / home_name
    sessions = home / "sessions" / "2026" / "10" / "02"
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T09-00-00-{session_id}.jsonl",
        session_id,
        [("question 1", "answer 1"), ("question 2", "answer 2")],
    )
    current = sessions / "rollout-2026-10-02T09-30-00-019f680e-3edc-7fa3-9d50-1c4be395fa27.jsonl"
    _write_codex_turns(
        current,
        session_id,
        [("question 1", "answer 1"), ("question 2", "answer 2"), ("question 3", "final answer")],
    )
    _write_codex_threads_db(
        home,
        session_id,
        title="question 1",
        first_user_message="question 1",
        rollout_path=current,
    )

    imported = load_codex_session(session_id, codex_home=home)

    assert _codex_item_texts(imported)[-1] == "final answer"
    # A misparsed URI would open (and create) a database at the truncated path.
    assert sorted(path.name for path in tmp_path.iterdir()) == [home_name]


@pytest.mark.parametrize("base_has_ordinals", [True, False], ids=["paginated", "legacy-base"])
def test_load_codex_session_follows_history_base_of_forked_thread(
    tmp_path: Path, base_has_ordinals: bool
) -> None:
    """A fork child inherits the parent records before ``history_base.end_ordinal_exclusive``.

    The base turn that starts at the cutoff is excluded. ``end_byte_offset`` only lets Codex
    check that the base file still holds the prefix, so its value here is deliberately unrelated.
    A base written without ``ordinal`` fields is cut at the same line position.
    """
    parent_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    parent = sessions / f"rollout-2026-10-02T10-00-00-{parent_id}.jsonl"
    _write_codex_turns(
        parent,
        parent_id,
        [("parent question 1", "parent answer 1"), ("after the fork", "after the fork")],
    )
    if not base_has_ordinals:
        records = [json.loads(line) for line in parent.read_text().splitlines()]
        parent.write_text(
            "".join(
                json.dumps({k: v for k, v in r.items() if k != "ordinal"}) + "\n" for r in records
            ),
            encoding="utf-8",
        )
    cutoff = _codex_turn_end(0, 1)
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl",
        child_id,
        [("child question", "child answer")],
        start_ordinal=cutoff,
        forked_from_id=parent_id,
        forked_from_ordinal_exclusive=cutoff,
        history_base={
            "thread_id": parent_id,
            "end_ordinal_exclusive": cutoff,
            "end_byte_offset": 0,
        },
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "parent question 1",
        "parent answer 1",
        "child question",
        "child answer",
    ]


def test_load_codex_session_keeps_a_compaction_inherited_from_the_fork_base(
    tmp_path: Path,
) -> None:
    """A base compaction before the fork cutoff is imported, and cold resume starts from it."""
    parent_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    parent = CodexRollout(parent_id, cwd="/repo")
    parent.turn(1, "parent question 1", "parent answer 1")
    parent.append(
        "compacted",
        {
            "message": "summary of turn 1",
            "replacement_history": [codex_message("user", "summary of turn 1")],
        },
    )
    parent.turn(2, "parent question 2", "parent answer 2")
    cutoff = parent.next_ordinal
    parent.turn(3, "after the fork", "after the fork")
    parent.write(sessions / f"rollout-2026-10-02T10-00-00-{parent_id}.jsonl")
    child = CodexRollout(
        child_id,
        cwd="/repo",
        history_base={"thread_id": parent_id, "end_ordinal_exclusive": cutoff},
    )
    child.turn(1, "child question", "child answer")
    child.write(sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl")

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "parent question 1",
        "parent answer 1",
        "parent question 2",
        "parent answer 2",
        "child question",
        "child answer",
    ]
    assert _codex_compaction_baselines(imported) == [["summary of turn 1"]]
    baselines, replayed = _codex_cold_resume(imported, cwd=tmp_path)
    assert baselines == [["summary of turn 1"]]
    assert replayed == ["parent question 2", "parent answer 2", "child question", "child answer"]


@pytest.mark.parametrize("newer", ["active", "archived"])
def test_load_codex_session_falls_back_to_filename_when_rollout_path_is_stale(
    tmp_path: Path, newer: str
) -> None:
    """A rollout_path whose file is gone resolves the newest active or archived rollout."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    name = f"rollout-2026-10-02T09-00-00-{session_id}.jsonl"
    rollouts = {"active": sessions / name, "archived": tmp_path / "archived_sessions" / name}
    for label, path in rollouts.items():
        _write_codex_turns(path, session_id, [(f"{label} question", f"{label} answer")])
        modified_at = 2_000 if label == newer else 1_000
        os.utime(path, (modified_at, modified_at))
    _write_codex_threads_db(
        tmp_path,
        session_id,
        title="question 1",
        first_user_message="question 1",
        rollout_path=sessions / "rollout-2026-10-02T09-30-00-gone.jsonl",
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [f"{newer} question", f"{newer} answer"]
    assert imported.archived is (newer == "archived")


@pytest.mark.parametrize(
    "recorded", ["absolute-outside", "relative-escape", "not-jsonl", "relative-inside"]
)
def test_load_codex_session_ignores_a_rollout_path_outside_the_rollout_directories(
    tmp_path: Path, recorded: str
) -> None:
    """Only a ``.jsonl`` under ``sessions/`` or ``archived_sessions/`` can be a recorded rollout.

    A relative path inside them resolves against the home; any other ``rollout_path``
    falls back to the filename match inside the home.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    home = tmp_path / "codex"
    name = f"rollout-2026-10-02T09-00-00-{session_id}.jsonl"
    _write_codex_turns(
        home / "sessions" / "2026" / "10" / "02" / name,
        session_id,
        [("inside question", "inside answer")],
    )
    outside = tmp_path / "elsewhere" / name
    _write_codex_turns(outside, session_id, [("outside question", "outside answer")])
    not_jsonl = home / "sessions" / "notes.txt"
    _write_codex_turns(not_jsonl, session_id, [("notes question", "notes answer")])
    current_name = "rollout-x-019f680e-3edc-7fa3-9d50-1c4be395fa27.jsonl"
    current = Path("sessions") / "2026" / "10" / "02" / current_name
    _write_codex_turns(home / current, session_id, [("recorded question", "recorded answer")])
    rollout_path = {
        "absolute-outside": outside,
        "relative-escape": Path("sessions") / ".." / ".." / "elsewhere" / name,
        "not-jsonl": not_jsonl,
        "relative-inside": current,
    }[recorded]
    _write_codex_threads_db(
        home,
        session_id,
        title="question 1",
        first_user_message="question 1",
        rollout_path=rollout_path,
    )

    imported = load_codex_session(session_id, codex_home=home)

    used = "recorded" if recorded == "relative-inside" else "inside"
    assert _codex_item_texts(imported) == [f"{used} question", f"{used} answer"]


@pytest.mark.parametrize(
    ("newest_store", "title", "archived"),
    [
        ("corrupt", None, False),
        ("no-threads-table", None, False),
        ("without-the-thread", "Stale title", True),
        ("with-the-thread", "Current title", False),
    ],
)
def test_load_codex_session_reads_an_older_store_only_for_a_thread_the_newest_lacks(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    newest_store: str,
    title: str | None,
    archived: bool,
) -> None:
    """An older ``state_<n>.sqlite`` answers only when the newest is readable and lacks the row.

    The newest store's row wins over a conflicting older one, and an unreadable newest
    store leaves no row rather than the older store's stale one.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    _write_codex_rollout(tmp_path, session_id, first_message="current question")
    _write_codex_threads_db(
        tmp_path,
        session_id,
        title="Stale title",
        first_user_message="current question",
        archived=True,
    )
    newest = tmp_path / "state_6.sqlite"
    if newest_store == "corrupt":
        newest.write_bytes(b"not a sqlite database" * 64)
    else:
        con = sqlite3.connect(newest)
        if newest_store == "no-threads-table":
            con.execute("CREATE TABLE other (id TEXT)")
        else:
            con.execute("CREATE TABLE threads (id TEXT, title TEXT, first_user_message TEXT)")
        if newest_store == "with-the-thread":
            con.execute(
                "INSERT INTO threads VALUES (?, ?, ?)",
                (session_id, "Current title", "current question"),
            )
        con.commit()
        con.close()

    with caplog.at_level("WARNING", logger=local_import.__name__):
        imported = load_codex_session(session_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["current question"]
    assert imported.native_title == title
    assert imported.archived is archived
    unreadable = newest_store in ("corrupt", "no-threads-table")
    assert ("could not be read" in caplog.text) is unreadable


def test_load_codex_session_follows_a_symlinked_sessions_root(tmp_path: Path) -> None:
    """A ``sessions/`` root linked to another disk still holds the recorded rollout."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    home = tmp_path / "codex"
    disk = tmp_path / "disk" / "sessions"
    day = disk / "2026" / "10" / "02"
    _write_codex_turns(
        day / f"rollout-2026-10-02T09-00-00-{session_id}.jsonl",
        session_id,
        [("question 1", "answer 1")],
    )
    current = day / "rollout-2026-10-02T09-30-00-019f680e-3edc-7fa3-9d50-1c4be395fa27.jsonl"
    _write_codex_turns(current, session_id, [("question 1", "answer 1"), ("question 2", "linked")])
    home.mkdir()
    (home / "sessions").symlink_to(disk, target_is_directory=True)
    _write_codex_threads_db(
        home,
        session_id,
        title="question 1",
        first_user_message="question 1",
        rollout_path=home / "sessions" / "2026" / "10" / "02" / current.name,
    )

    imported = load_codex_session(session_id, codex_home=home)

    assert _codex_item_texts(imported)[-1] == "linked"


def test_load_codex_session_imports_metadata_only_fork_from_its_base(tmp_path: Path) -> None:
    """A fork that has not taken a turn yet imports the history it inherits."""
    parent_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    parent_end = _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-00-00-{parent_id}.jsonl",
        parent_id,
        [("parent question 1", "parent answer 1")],
    )
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl",
        child_id,
        [],
        start_ordinal=parent_end,
        cwd="/fork",
        history_base={
            "thread_id": parent_id,
            "end_ordinal_exclusive": parent_end,
            "end_byte_offset": 0,
        },
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["parent question 1", "parent answer 1"]
    # The fork's own cwd wins over the inherited session_meta.
    assert imported.workspace == "/fork"
    assert imported.title == "parent question 1"


_CODEX_ROOT_TEXTS = ["root question 1", "root answer 1", "root question 2", "root answer 2"]


@pytest.mark.parametrize(
    ("leaf_cut", "legacy_middle", "inherited"),
    [
        ("middle-end", False, [*_CODEX_ROOT_TEXTS, "middle question 1", "middle answer 1"]),
        ("inside-root", False, ["root question 1", "root answer 1"]),
        ("after-middle-turn-1", True, [*_CODEX_ROOT_TEXTS, "middle question 1"]),
    ],
    ids=["whole-lineage", "cutoff-inside-the-base-inherited-range", "legacy-middle-fork"],
)
def test_load_codex_session_follows_fork_lineage_through_intermediate_forks(
    tmp_path: Path, leaf_cut: str, legacy_middle: bool, inherited: list[str]
) -> None:
    """A fork of a fork inherits the lineage, each rollout cut at its history_base ordinal.

    A leaf cutoff inside the middle fork's inherited range also bounds the root. Codex
    links only paginated rollouts, but a middle fork without ``ordinal`` fields is still
    numbered from its own cutoff.
    """
    root_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    middle_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    leaf_id = "01a11f4f-af66-74e3-92a6-6e9c14bf68a2"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    root_end = _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-00-00-{root_id}.jsonl",
        root_id,
        [("root question 1", "root answer 1"), ("root question 2", "root answer 2")],
    )
    middle = sessions / f"rollout-2026-10-02T10-30-00-{middle_id}.jsonl"
    middle_end = _write_codex_turns(
        middle,
        middle_id,
        [("middle question 1", "middle answer 1")],
        start_ordinal=root_end,
        history_base={"thread_id": root_id, "end_ordinal_exclusive": root_end},
    )
    if legacy_middle:
        records = [json.loads(line) for line in middle.read_text().splitlines()]
        middle.write_text(
            "".join(
                json.dumps({k: v for k, v in r.items() if k != "ordinal"}) + "\n" for r in records
            ),
            encoding="utf-8",
        )
    leaf_cutoff = {
        "middle-end": middle_end,
        "inside-root": _codex_turn_end(0, 1),
        # Ends after the middle fork's user message; line positions alone keep its answer too.
        "after-middle-turn-1": root_end + 3,
    }[leaf_cut]
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T11-00-00-{leaf_id}.jsonl",
        leaf_id,
        [("leaf question", "leaf answer")],
        start_ordinal=leaf_cutoff,
        history_base={"thread_id": middle_id, "end_ordinal_exclusive": leaf_cutoff},
    )

    imported = load_codex_session(leaf_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [*inherited, "leaf question", "leaf answer"]


def _codex_turn_end(start_ordinal: int, turns: int) -> int:
    """Exclusive ordinal after ``turns`` turns of a rollout written by ``_write_codex_turns``."""
    return start_ordinal + 1 + 3 * turns


@pytest.mark.parametrize("with_thread_store", [True, False])
def test_load_codex_session_keeps_history_from_before_a_revert(
    tmp_path: Path, with_thread_store: bool
) -> None:
    """A reverted thread's new rollout inherits the original rollout up to the revert point."""
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    original = sessions / f"rollout-2026-10-02T09-00-00-{thread_id}.jsonl"
    _write_codex_turns(
        original,
        thread_id,
        [("question 1", "answer 1"), ("question 2", "answer 2"), ("dropped", "dropped")],
    )
    revert_point = _codex_turn_end(0, 2)
    reverted = sessions / f"rollout-2026-10-02T09-30-00-{thread_id}_{rollout_id}.jsonl"
    _write_codex_turns(
        reverted,
        thread_id,
        [("question after revert", "answer after revert")],
        start_ordinal=revert_point,
        history_base={"thread_id": thread_id, "end_ordinal_exclusive": revert_point},
    )
    os.utime(original, (1, 1))
    if with_thread_store:
        _write_codex_threads_db(
            tmp_path,
            thread_id,
            title="question 1",
            first_user_message="question 1",
            rollout_path=reverted,
        )

    imported = load_codex_session(thread_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "question 1",
        "answer 1",
        "question 2",
        "answer 2",
        "question after revert",
        "answer after revert",
    ]


def test_load_codex_session_reads_fork_base_by_rollout_id_after_base_revert(
    tmp_path: Path,
) -> None:
    """A fork inherits the base rollout it names, whichever rollout the base thread is on now.

    A fork made before the parent reverted reads the original rollout; one made after
    reads the revert rollout, which inherits the original prefix in turn.
    """
    parent_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    revert_rollout_id = "01a11f4f-af66-74e3-92a6-6e9c14bf68a2"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    late_child_id = "01a3c5e7-1b2d-7f40-8a6c-9e0b2d4f6a81"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    parent_end = _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-00-00-{parent_id}.jsonl",
        parent_id,
        [("parent question 1", "parent answer 1"), ("parent question 2", "parent answer 2")],
    )
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl",
        child_id,
        [("child question", "child answer")],
        start_ordinal=parent_end,
        history_base={"thread_id": parent_id, "end_ordinal_exclusive": parent_end},
    )
    # The parent is reverted to its first turn after the fork and continues elsewhere.
    revert_point = _codex_turn_end(0, 1)
    parent_current = (
        sessions / f"rollout-2026-10-02T11-00-00-{parent_id}_{revert_rollout_id}.jsonl"
    )
    revert_end = _write_codex_turns(
        parent_current,
        parent_id,
        [("parent question after revert", "parent answer after revert")],
        start_ordinal=revert_point,
        history_base={"thread_id": parent_id, "end_ordinal_exclusive": revert_point},
    )
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T11-30-00-{late_child_id}.jsonl",
        late_child_id,
        [("late child question", "late child answer")],
        start_ordinal=revert_end,
        history_base={"thread_id": revert_rollout_id, "end_ordinal_exclusive": revert_end},
    )
    _write_codex_threads_db(
        tmp_path,
        parent_id,
        title="parent question 1",
        first_user_message="parent question 1",
        rollout_path=parent_current,
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "parent question 1",
        "parent answer 1",
        "parent question 2",
        "parent answer 2",
        "child question",
        "child answer",
    ]
    late = load_codex_session(late_child_id, codex_home=tmp_path)
    assert _codex_item_texts(late) == [
        "parent question 1",
        "parent answer 1",
        "parent question after revert",
        "parent answer after revert",
        "late child question",
        "late child answer",
    ]


def test_load_codex_session_stops_following_a_history_base_cycle(tmp_path: Path) -> None:
    """Rollouts whose ``history_base`` pointers form a cycle import each rollout once."""
    first_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    second_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    cutoff = _codex_turn_end(0, 1)
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-00-00-{second_id}.jsonl",
        second_id,
        [("second question", "second answer")],
        history_base={"thread_id": first_id, "end_ordinal_exclusive": cutoff},
    )
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{first_id}.jsonl",
        first_id,
        [("first question", "first answer")],
        start_ordinal=cutoff,
        history_base={"thread_id": second_id, "end_ordinal_exclusive": cutoff},
    )

    imported = load_codex_session(first_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == [
        "second question",
        "second answer",
        "first question",
        "first answer",
    ]


@pytest.mark.parametrize("cutoff", [True, 0, -1, "7", None])
def test_load_codex_session_ignores_a_history_base_with_an_invalid_cutoff(
    tmp_path: Path, cutoff: object
) -> None:
    """A non-positive or non-integer ``end_ordinal_exclusive`` inherits nothing."""
    parent_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-00-00-{parent_id}.jsonl",
        parent_id,
        [("parent question", "parent answer")],
    )
    history_base: dict[str, object] = {"thread_id": parent_id}
    if cutoff is not None:
        history_base["end_ordinal_exclusive"] = cutoff
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl",
        child_id,
        [("child question", "child answer")],
        history_base=history_base,
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["child question", "child answer"]


def test_a_malformed_base_record_does_not_shift_the_fork_cutoff(tmp_path: Path) -> None:
    """A malformed record before the cutoff keeps its place, so a later record stays past it."""
    base_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    stamp = "2026-10-02T00:00:00.000Z"

    def user(text: str) -> dict[str, object]:
        message = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": text}],
        }
        return {"timestamp": stamp, "type": "response_item", "payload": message}

    base_lines = [
        {"timestamp": stamp, "type": "session_meta", "payload": {"id": base_id, "cwd": "/repo"}},
        # No top-level type: malformed, and it occupies position 1.
        {"timestamp": stamp, "payload": {"type": "message", "role": "user", "content": []}},
        # Position 2 is past the cutoff of 2.
        user("inherited past cutoff"),
    ]
    child_lines = [
        {
            "timestamp": stamp,
            "type": "session_meta",
            "payload": {
                "id": child_id,
                "cwd": "/repo",
                "history_base": {"thread_id": base_id, "end_ordinal_exclusive": 2},
            },
        },
        user("own question"),
    ]
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    sessions.mkdir(parents=True)
    base_path = sessions / f"rollout-2026-10-02T00-00-00-{base_id}.jsonl"
    fork_path = sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl"
    base_path.write_text("".join(json.dumps(line) + "\n" for line in base_lines), encoding="utf-8")
    fork_path.write_text(
        "".join(json.dumps(line) + "\n" for line in child_lines), encoding="utf-8"
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["own question"]


_FORK_STAMP = "2026-10-02T00:00:00.000Z"
_FORK_DAMAGE = {
    "payload-only": json.dumps(
        {"timestamp": _FORK_STAMP, "payload": {"type": "message", "role": "user", "content": []}}
    ).encode()
    + b"\n",
    "not-json": b"not-json\n",
}
# An unfinished last line, as a writer leaves it when it is cut off mid-record.
_FORK_TORN_TAIL = (
    b'{"timestamp": "2026-10-02T00:00:00.000Z", "type": "response_item", '
    b'"payload": {"type": "message", "role": "user", "content": [{"text": "hel'
)


_FORK_TURN = (
    json.dumps(
        {
            "timestamp": _FORK_STAMP,
            "type": "turn_context",
            "payload": {"turn_id": "t0", "cwd": "/repo"},
        }
    ).encode()
    + b"\n"
)


def _write_fork_pair(tmp_path: Path, base_after_meta: list[bytes], cutoff: int) -> str:
    """A base whose first record is its metadata, then ``base_after_meta`` (each element with
    its own newline), and a metadata-only child inheriting it up to ``cutoff``."""
    base_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    meta = json.dumps(
        {"timestamp": _FORK_STAMP, "type": "session_meta", "payload": {"id": base_id}}
    ).encode()
    child = json.dumps(
        {
            "timestamp": _FORK_STAMP,
            "type": "session_meta",
            "payload": {
                "id": child_id,
                "cwd": "/repo",
                "history_base": {"thread_id": base_id, "end_ordinal_exclusive": cutoff},
            },
        }
    ).encode()
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    sessions.mkdir(parents=True, exist_ok=True)
    # Each element carries its own newline, so a torn tail really is unterminated.
    base_lines = [meta + b"\n", *base_after_meta]
    (sessions / f"rollout-2026-10-02T00-00-00-{base_id}.jsonl").write_bytes(b"".join(base_lines))
    (sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl").write_bytes(child + b"\n")
    return child_id


@pytest.mark.parametrize(
    "tail",
    [
        pytest.param([_FORK_TURN, _FORK_DAMAGE["payload-only"]], id="payload-only-record"),
        pytest.param([_FORK_TURN, _FORK_DAMAGE["not-json"]], id="not-json-line"),
        pytest.param([_FORK_TURN, _FORK_TORN_TAIL], id="torn-tail"),
    ],
)
def test_damage_at_or_past_a_fork_cutoff_leaves_a_metadata_only_child_empty(
    tmp_path: Path, tail: list[bytes]
) -> None:
    """Damage at position 2 is past a cutoff of 2, so the child never reads it."""
    child_id = _write_fork_pair(tmp_path, tail, cutoff=2)
    with pytest.raises(SessionImportEmptyError):
        load_codex_session(child_id, codex_home=tmp_path)


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(_FORK_DAMAGE["payload-only"], id="payload-only-record"),
        pytest.param(_FORK_DAMAGE["not-json"], id="not-json-line"),
    ],
)
def test_damage_before_a_fork_cutoff_still_counts(tmp_path: Path, damage: bytes) -> None:
    """Damage the child inherits is malformed history, so it isn't reported as empty."""
    # Position 2 is the cutoff; the damage sits at position 1, inside it.
    child_id = _write_fork_pair(tmp_path, [damage], cutoff=2)
    with pytest.raises(json.JSONDecodeError):
        load_codex_session(child_id, codex_home=tmp_path)


def test_load_codex_session_imports_fork_alone_when_base_rollout_is_missing(
    tmp_path: Path,
) -> None:
    """A fork whose base thread is gone from this machine still imports its own turns."""
    child_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T10-30-00-{child_id}.jsonl",
        child_id,
        [("child question", "child answer")],
        start_ordinal=10,
        history_base={
            "thread_id": "019e96aa-0be2-7343-8d3b-6f914d60936b",
            "end_ordinal_exclusive": 10,
        },
    )

    imported = load_codex_session(child_id, codex_home=tmp_path)

    assert _codex_item_texts(imported) == ["child question", "child answer"]


def test_load_codex_session_reports_archived_state_from_thread_store(tmp_path: Path) -> None:
    """``threads.archived`` marks the import archived; an active thread stays active."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    for home, archived in ((tmp_path / "archived", True), (tmp_path / "active", False)):
        rollout = home / "sessions" / "2026" / "10" / "02" / f"rollout-x-{session_id}.jsonl"
        _write_codex_turns(rollout, session_id, [("question", "answer")])
        _write_codex_threads_db(
            home,
            session_id,
            title="question",
            first_user_message="question",
            rollout_path=rollout,
            archived=archived,
        )

        imported = load_codex_session(session_id, codex_home=home)

        assert imported.archived is archived


@pytest.mark.parametrize("legacy_schema", [False, True], ids=["current", "legacy-schema"])
def test_load_codex_session_uses_custom_thread_title(tmp_path: Path, legacy_schema: bool) -> None:
    """A renamed Codex thread (title != first message) carries its custom name.

    An older thread store without ``rollout_path``/``archived`` still supplies the title;
    the rollout then comes from the filename and the thread is not archived.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    _write_codex_rollout(tmp_path, session_id, first_message="inspect TODO.md")
    _write_codex_threads_db(
        tmp_path,
        session_id,
        title="my renamed thread",
        first_user_message="inspect TODO.md",
        legacy_schema=legacy_schema,
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert imported.native_title == "my renamed thread"
    assert imported.title == "my renamed thread"
    assert _codex_item_texts(imported) == ["inspect TODO.md"]
    assert imported.archived is False


def test_load_codex_session_ignores_auto_thread_title(tmp_path: Path) -> None:
    """An un-renamed thread (title == first message) synthesizes from items instead."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    _write_codex_rollout(tmp_path, session_id, first_message="inspect TODO.md")
    _write_codex_threads_db(
        tmp_path, session_id, title="inspect TODO.md", first_user_message="inspect TODO.md"
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert imported.native_title is None
    assert imported.title == "inspect TODO.md"


def test_load_codex_session_uses_session_index_rename(tmp_path: Path) -> None:
    """A rename lives in session_index.jsonl even when threads.title still lags.

    Renaming a Codex thread records ``thread_name`` in ``session_index.jsonl``
    while ``threads.title`` can keep the original first message — so the index
    must win.
    """
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    _write_codex_rollout(tmp_path, session_id, first_message="inspect TODO.md")
    _write_codex_threads_db(
        tmp_path, session_id, title="inspect TODO.md", first_user_message="inspect TODO.md"
    )
    # An earlier auto entry, then the user's rename — last entry for the id wins.
    (tmp_path / "session_index.jsonl").write_text(
        json.dumps({"id": session_id, "thread_name": "inspect TODO.md"})
        + "\n"
        + json.dumps({"id": session_id, "thread_name": "my-renamed-thread"})
        + "\n",
        encoding="utf-8",
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert imported.native_title == "my-renamed-thread"
    assert imported.title == "my-renamed-thread"


def test_load_codex_session_finds_archived_rollout(tmp_path: Path) -> None:
    """Archived Codex sessions remain importable by their original id."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = tmp_path / "archived_sessions" / f"rollout-2026-07-15-{session_id}.jsonl"
    rollout.parent.mkdir()
    rollout.write_text(
        "".join(
            [
                json.dumps(
                    {"type": "session_meta", "payload": {"id": session_id, "cwd": "/repo"}}
                ),
                "\n",
                json.dumps(
                    {
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": "archived prompt"}],
                        },
                    }
                ),
                "\n",
            ]
        ),
        encoding="utf-8",
    )

    imported = load_codex_session(session_id, codex_home=tmp_path)

    assert imported.workspace == "/repo"
    assert imported.title == "archived prompt"
    assert imported.archived is True


def test_load_codex_session_rejects_empty_history(tmp_path: Path) -> None:
    """A structurally present but unreadable history must not claim an import."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = tmp_path / "sessions" / "2026" / "07" / "15" / f"rollout-x-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text("not-json\n", encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        load_codex_session(session_id, codex_home=tmp_path)


def test_list_recent_codex_sessions_includes_archived_and_deduplicates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Codex batch discovery combines active and archived rollout identities."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge-root")
    first_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    second_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    active_dir = tmp_path / "sessions" / "2026" / "07" / "16"
    archived_dir = tmp_path / "archived_sessions"
    active_dir.mkdir(parents=True)
    archived_dir.mkdir()
    rollouts = [
        (active_dir / f"rollout-old-{first_id}.jsonl", 1),
        (active_dir / f"rollout-new-{second_id}.jsonl", 3),
        (archived_dir / f"rollout-archived-{first_id}.jsonl", 4),
        (active_dir / "rollout-malformed.jsonl", 5),
    ]
    for path, modified_at in rollouts:
        path.touch()
        os.utime(path, (modified_at, modified_at))

    recent = list_recent_local_session_ids("codex", limit=10)

    assert recent == (first_id, second_id)


def test_list_recent_codex_sessions_lists_a_reverted_thread_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reverted thread's ``<thread>_<rollout>`` file lists under the thread id, and loads.

    Without a thread-store row the loader picks the newest file for that thread id, as Codex does.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge-root")
    thread_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    other_id = "019f680e-3edc-7fa3-9d50-1c4be395fa27"
    rollout_id = "01a11f4f-af66-74e3-92a6-6e9c14bf68a2"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    stale = sessions / f"rollout-2026-10-02T09-00-00-{thread_id}.jsonl"
    other = sessions / f"rollout-2026-10-02T09-10-00-{other_id}.jsonl"
    current = sessions / f"rollout-2026-10-02T09-30-00-{thread_id}_{rollout_id}.jsonl"
    for path, session_id, answer, modified_at in (
        (stale, thread_id, "stale answer", 1),
        (other, other_id, "other answer", 2),
        (current, thread_id, "current answer", 3),
    ):
        _write_codex_turns(path, session_id, [("question", answer)])
        os.utime(path, (modified_at, modified_at))

    recent = list_recent_local_session_ids("codex", limit=10)

    # The current file's rollout id never surfaces as a separate session.
    assert recent == (thread_id, other_id)
    assert _codex_item_texts(load_codex_session(thread_id, codex_home=tmp_path)) == [
        "question",
        "current answer",
    ]


def test_list_recent_codex_sessions_uses_the_id_the_loader_resolves(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rollout whose filename uuid differs from ``session_meta.id`` lists under the former.

    The filename's thread id is the identity: Codex names each rollout for its thread, and a
    reverted thread's new rollout records a different ``session_meta.id``.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "omnigent-data"))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "bridge-root")
    filename_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    sessions = tmp_path / "sessions" / "2026" / "10" / "02"
    _write_codex_turns(
        sessions / f"rollout-2026-10-02T09-00-00-{filename_id}.jsonl",
        "019f680e-3edc-7fa3-9d50-1c4be395fa27",
        [("question", "answer")],
    )
    # Without a thread id in its name the loader cannot find it, so it is not listed.
    _write_codex_turns(
        sessions / "rollout-oddname.jsonl",
        "01a11f4f-af66-74e3-92a6-6e9c14bf68a2",
        [("unlisted question", "unlisted answer")],
    )

    recent = list_recent_local_session_ids("codex", limit=10)

    assert recent == (filename_id,)
    assert _codex_item_texts(load_codex_session(filename_id, codex_home=tmp_path)) == [
        "question",
        "answer",
    ]


def test_codex_discovery_includes_configured_and_private_homes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery merges regular, explicit, and private Codex rollout roots."""
    home = tmp_path / "home"
    data_root = tmp_path / "data"
    config_root = tmp_path / "config"
    configured_home = tmp_path / "configured-codex"
    bridge_root = tmp_path / "bridge-root"
    private_home = bridge_root / "private-bridge" / "codex-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_root))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_root))
    monkeypatch.setenv("CODEX_HOME", str(configured_home))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", bridge_root)

    regular_id = "019f7777-0001-7000-8000-000000000011"
    configured_id = "019f7777-0001-7000-8000-000000000012"
    private_id = "019f7777-0001-7000-8000-000000000013"
    archived_id = "019f7777-0001-7000-8000-000000000014"
    duplicate_id = "019f7777-0001-7000-8000-000000000015"
    rollouts = [
        (_write_codex_rollout(home / ".codex", regular_id, first_message="regular"), 1),
        (
            _write_codex_rollout(configured_home, configured_id, first_message="configured"),
            2,
        ),
        (_write_codex_rollout(private_home, private_id, first_message="private"), 3),
        (
            _write_codex_rollout(
                private_home, archived_id, first_message="archived", archived=True
            ),
            4,
        ),
        (
            _write_codex_rollout(home / ".codex", duplicate_id, first_message="regular newest"),
            6,
        ),
        (
            _write_codex_rollout(
                private_home, duplicate_id, first_message="private older", archived=True
            ),
            5,
        ),
    ]
    for path, modified_at in rollouts:
        os.utime(path, (modified_at, modified_at))
    _write_codex_threads_db(
        private_home,
        private_id,
        title="Private renamed thread",
        first_user_message="private",
    )

    assert list_recent_local_session_ids("codex", limit=10) == (
        duplicate_id,
        archived_id,
        private_id,
        configured_id,
        regular_id,
    )
    imported = load_codex_session(private_id)
    assert _codex_item_texts(imported) == ["private"]
    assert imported.native_title == "Private renamed thread"
    assert imported.title == "Private renamed thread"
    newest_duplicate = load_codex_session(duplicate_id)
    assert _codex_item_texts(newest_duplicate) == ["regular newest"]
    scoped_duplicate = load_codex_session(duplicate_id, codex_home=private_home)
    assert _codex_item_texts(scoped_duplicate) == ["private older"]


@pytest.mark.parametrize("home_count", [1, 32])
@pytest.mark.parametrize("with_thread_store", [False, True])
def test_codex_thread_location_scans_rollout_candidates_at_most_once(
    tmp_path: Path, home_count: int, with_thread_store: bool
) -> None:
    """Private homes must not each rescan every other home's rollout candidates."""

    class CountedRollouts(list[local_import._CodexRolloutFile]):
        visited = 0

        def __iter__(self) -> Iterator[local_import._CodexRolloutFile]:
            for rollout in super().__iter__():
                self.visited += 1
                yield rollout

    homes = tuple(tmp_path / f"home-{index}" for index in range(home_count))
    session_id = "019f7777-0001-7000-8000-000000000000"
    newest = None
    for index, home in enumerate(homes):
        thread_id = (
            session_id if index in (0, len(homes) - 1) else f"019f7777-0001-7000-8000-{index:012d}"
        )
        newest = _write_codex_rollout(home, thread_id, first_message=f"question {index}")
        os.utime(newest, (index + 1, index + 1))
    if with_thread_store:
        _write_codex_threads_db(
            homes[-1],
            session_id,
            title="Newest thread",
            first_user_message=f"question {home_count - 1}",
            rollout_path=newest,
        )
    rollouts = CountedRollouts(local_import._codex_rollout_candidates(homes))

    selected = local_import._codex_thread_location(homes, session_id, rollouts)

    assert selected is not None
    assert selected[:2] == (newest, homes[-1])
    if with_thread_store:
        assert selected[2] is not None
        assert selected[2]["title"] == "Newest thread"
    else:
        assert selected[2] is None
    assert rollouts.visited == (0 if home_count == 1 and with_thread_store else len(rollouts))


@pytest.mark.parametrize("named_rollout", [True, False], ids=["named-rollout", "store-only"])
def test_load_codex_session_reads_a_private_fork_whose_base_is_in_another_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    named_rollout: bool,
) -> None:
    """A thread in a later Codex home uses that home's thread store; its base can be elsewhere.

    The store's ``rollout_path``, title, and archive flag come from the home holding the
    thread, even with no rollout there named for it, and the fork base resolves from
    ``~/.codex``.
    """
    home = tmp_path / "home"
    bridge_root = tmp_path / "bridge-root"
    private_home = bridge_root / "private-bridge" / "codex-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "configured-codex"))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", bridge_root)
    parent_id = "019f7777-0001-7000-8000-000000000021"
    child_id = "019f7777-0001-7000-8000-000000000022"
    parent = CodexRollout(parent_id, cwd="/repo")
    parent.turn(1, "parent question", "parent answer")
    cutoff = parent.next_ordinal
    parent.turn(2, "after the fork", "after the fork")
    parent.write(
        home / ".codex" / "sessions" / "2026" / "10" / "02" / f"rollout-x-{parent_id}.jsonl"
    )
    sessions = private_home / "sessions" / "2026" / "10" / "02"
    history_base = {"thread_id": parent_id, "end_ordinal_exclusive": cutoff}
    if named_rollout:
        _write_codex_turns(
            sessions / f"rollout-2026-10-02T10-00-00-{child_id}.jsonl",
            child_id,
            [("older child question", "older child answer")],
            start_ordinal=cutoff,
            history_base=history_base,
        )
    current = sessions / "rollout-2026-10-02T10-30-00-019f7777-0001-7000-8000-000000000023.jsonl"
    _write_codex_turns(
        current,
        child_id,
        [("child question", "child answer")],
        start_ordinal=cutoff,
        history_base=history_base,
    )
    write_codex_thread_store(
        private_home,
        [CodexThreadRow(child_id, "Private fork", "child question", current, archived=True)],
    )

    imported = load_codex_session(child_id)

    assert _codex_item_texts(imported) == [
        "parent question",
        "parent answer",
        "child question",
        "child answer",
    ]
    assert imported.native_title == "Private fork"
    assert imported.archived is True


def test_codex_explicit_home_does_not_expand_to_private_storage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit loader home remains the only Codex storage it reads."""
    data_root = tmp_path / "data"
    bridge_root = tmp_path / "bridge-root"
    configured_home = tmp_path / "configured-codex"
    private_home = bridge_root / "private-bridge" / "codex-home"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_root))
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", bridge_root)
    session_id = "019f7777-0001-7000-8000-000000000016"
    _write_codex_rollout(private_home, session_id, first_message="private")

    assert _codex_item_texts(load_codex_session(session_id)) == ["private"]
    with pytest.raises(SessionImportNotFoundError, match="was not found"):
        load_codex_session(session_id, codex_home=configured_home)


def test_codex_private_discovery_uses_producer_bridge_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Private discovery follows the producer bridge root, not data or config overrides."""
    home = tmp_path / "home"
    data_root = tmp_path / "data"
    config_root = tmp_path / "config"
    producer_root = tmp_path / "producer-root"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_root))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_root))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", producer_root)
    producer_id = "019f7777-0001-7000-8000-000000000017"
    data_id = "019f7777-0001-7000-8000-000000000018"
    config_id = "019f7777-0001-7000-8000-000000000019"
    _write_codex_rollout(
        producer_root / "producer-bridge" / "codex-home",
        producer_id,
        first_message="producer",
    )
    _write_codex_rollout(
        data_root / "codex-native" / "data-bridge" / "codex-home",
        data_id,
        first_message="data",
    )
    _write_codex_rollout(
        config_root / "codex-native" / "config-bridge" / "codex-home",
        config_id,
        first_message="config",
    )

    assert list_recent_local_session_ids("codex", limit=10) == (producer_id,)
    imported = load_codex_session(producer_id)
    assert _codex_item_texts(imported) == ["producer"]
    with pytest.raises(SessionImportNotFoundError, match="was not found"):
        load_codex_session(data_id)


def test_codex_discovery_skips_unreadable_private_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One unreadable private bridge does not hide readable Codex history."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    bridge_root = tmp_path / "bridge-root"
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", bridge_root)
    session_id = "019f7777-0001-7000-8000-000000000020"
    _write_codex_rollout(
        bridge_root / "readable-bridge" / "codex-home",
        session_id,
        first_message="readable",
    )
    unreadable_bridge = bridge_root / "unreadable-bridge"
    unreadable_bridge.mkdir()

    path_type = type(unreadable_bridge)
    original_is_dir = path_type.is_dir

    def is_dir(path: Path) -> bool:
        if path == unreadable_bridge:
            raise OSError("permission denied")
        return original_is_dir(path)

    monkeypatch.setattr(path_type, "is_dir", is_dir)

    assert list_recent_local_session_ids("codex", limit=10) == (session_id,)


def test_load_qwen_session_normalizes_recorded_messages(tmp_path: Path) -> None:
    """A Qwen recording imports its visible user and assistant messages."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "uuid": "user-1",
            "sessionId": session_id,
            "type": "user",
            "cwd": "/repo",
            "message": {"role": "user", "parts": [{"text": "inspect TODO.md"}]},
        },
        {
            "uuid": "assistant-1",
            "sessionId": session_id,
            "type": "assistant",
            "cwd": "/repo",
            "message": {"role": "model", "parts": [{"text": "Done."}]},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records),
        encoding="utf-8",
    )

    imported = load_qwen_session(session_id, qwen_home=tmp_path)

    assert imported.source == "qwen"
    assert imported.external_session_id == f"-repo:{session_id}"
    assert imported.workspace == "/repo"
    assert imported.title == "inspect TODO.md"
    assert [item.data.model_dump()["role"] for item in imported.items] == [
        "user",
        "assistant",
    ]
    assert imported.items[1].data.model_dump()["agent"] == "qwen-native-ui"


def test_load_qwen_session_follows_the_current_branch(tmp_path: Path) -> None:
    """Qwen import excludes stale siblings from its linked recording."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {
            "uuid": "root-user",
            "parentUuid": None,
            "type": "user",
            "cwd": "/repo",
            "message": {"parts": [{"text": "start"}]},
        },
        {
            "uuid": "stale-assistant",
            "parentUuid": "root-user",
            "type": "assistant",
            "message": {"parts": [{"text": "stale answer"}]},
        },
        {
            "uuid": "active-user",
            "parentUuid": "root-user",
            "type": "user",
            "message": {"parts": [{"text": "try again"}]},
        },
        {
            "uuid": "active-assistant",
            "parentUuid": "active-user",
            "type": "assistant",
            "message": {"parts": [{"text": "active answer"}]},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_qwen_session(session_id, qwen_home=tmp_path)

    assert [item.data.model_dump()["content"][0]["text"] for item in imported.items] == [
        "start",
        "try again",
        "active answer",
    ]


@pytest.mark.parametrize(
    "records",
    [
        [
            {
                "uuid": "duplicate",
                "parentUuid": None,
                "type": "user",
                "message": {"parts": [{"text": "first"}]},
            },
            {
                "uuid": "duplicate",
                "parentUuid": None,
                "type": "assistant",
                "message": {"parts": [{"text": "second"}]},
            },
        ],
        [
            {
                "uuid": "orphan",
                "parentUuid": "missing",
                "type": "user",
                "message": {"parts": [{"text": "partial"}]},
            }
        ],
    ],
)
def test_load_qwen_session_rejects_malformed_links(
    tmp_path: Path,
    records: list[dict[str, object]],
) -> None:
    """Malformed Qwen links cannot create a permanently partial import."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    with pytest.raises(FileNotFoundError, match="broken parent chain"):
        load_qwen_session(session_id, qwen_home=tmp_path)


def test_load_qwen_session_qualifies_ambiguous_project_id(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Project-qualified Qwen locators keep duplicate native ids importable."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    monkeypatch.setenv("QWEN_HOME", str(tmp_path))
    for project in ("-repo-a", "-repo-b"):
        transcript = tmp_path / "projects" / project / "chats" / f"{session_id}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps(
                {
                    "uuid": f"user-{project}",
                    "type": "user",
                    "message": {"parts": [{"text": project}]},
                }
            )
            + "\n",
            encoding="utf-8",
        )

    with pytest.raises(SessionImportNotFoundError, match="ambiguous; use one of"):
        load_qwen_session(session_id, qwen_home=tmp_path)
    locators = list_recent_local_session_ids("qwen", limit=10)
    assert set(locators) == {f"-repo-a:{session_id}", f"-repo-b:{session_id}"}
    imported = load_qwen_session(f"-repo-a:{session_id}", qwen_home=tmp_path)
    assert imported.external_session_id == f"-repo-a:{session_id}"
    assert imported.title == "-repo-a"


def test_list_recent_qwen_sessions_scans_projects(tmp_path: Path, monkeypatch) -> None:
    """Qwen batch discovery returns the newest recordings across projects."""
    monkeypatch.setenv("QWEN_HOME", str(tmp_path))
    recordings = [
        (tmp_path / "projects" / "-old" / "chats" / "old.jsonl", 1),
        (tmp_path / "projects" / "-new" / "chats" / "new.jsonl", 3),
        (tmp_path / "projects" / "-middle" / "chats" / "middle.jsonl", 2),
    ]
    for path, modified_at in recordings:
        path.parent.mkdir(parents=True)
        path.touch()
        os.utime(path, (modified_at, modified_at))

    recent = list_recent_local_session_ids("qwen", limit=2)

    assert recent == ("-new:new", "-middle:middle")


def test_qwen_locator_bounds_an_overlong_session_stem(tmp_path: Path, monkeypatch) -> None:
    """Canonical Qwen identity always fits the import API's 128-char limit."""
    monkeypatch.setenv("QWEN_HOME", str(tmp_path))
    session_id = "s" * 180
    transcript = tmp_path / "projects" / "-repo" / "chats" / f"{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps(
            {
                "uuid": "user-1",
                "type": "user",
                "message": {"parts": [{"text": "hello"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    (locator,) = list_recent_local_session_ids("qwen", limit=1)
    imported = load_qwen_session(locator, qwen_home=tmp_path)

    assert len(locator) <= 128
    assert imported.external_session_id == locator


def test_load_kiro_session_uses_metadata_and_visible_messages(tmp_path: Path) -> None:
    """A Kiro session imports JSONL messages with workspace metadata."""
    session_id = "kiro-session-1"
    sessions = tmp_path / ".kiro" / "sessions" / "cli"
    sessions.mkdir(parents=True)
    (sessions / f"{session_id}.json").write_text(
        json.dumps({"cwd": "/repo", "created_at": "2026-07-21T12:00:00Z"}),
        encoding="utf-8",
    )
    records = [
        {
            "kind": "Prompt",
            "data": {
                "message_id": "user-1",
                "content": [{"kind": "text", "data": "inspect TODO.md"}],
            },
        },
        {
            "kind": "AssistantMessage",
            "data": {
                "message_id": "assistant-1",
                "content": [{"kind": "text", "data": "Done."}],
            },
        },
    ]
    (sessions / f"{session_id}.jsonl").write_text(
        "\n".join(json.dumps(record) for record in records),
        encoding="utf-8",
    )

    imported = load_kiro_session(session_id, kiro_home=tmp_path)

    assert imported.source == "kiro"
    assert imported.workspace == "/repo"
    assert imported.title == "inspect TODO.md"
    assert [item.data.model_dump()["role"] for item in imported.items] == [
        "user",
        "assistant",
    ]
    assert imported.items[1].data.model_dump()["agent"] == "kiro-native-ui"


def test_list_recent_kiro_sessions_requires_metadata(tmp_path: Path, monkeypatch) -> None:
    """Kiro batch discovery orders complete metadata/transcript pairs."""
    monkeypatch.setenv("HOME", str(tmp_path))
    sessions = tmp_path / ".kiro" / "sessions" / "cli"
    sessions.mkdir(parents=True)
    for session_id, modified_at in (("old", 1), ("new", 3)):
        (sessions / f"{session_id}.json").write_text(
            json.dumps({"cwd": "/repo"}), encoding="utf-8"
        )
        transcript = sessions / f"{session_id}.jsonl"
        transcript.touch()
        os.utime(transcript, (modified_at, modified_at))
    incomplete = sessions / "incomplete.jsonl"
    incomplete.touch()
    os.utime(incomplete, (4, 4))

    recent = list_recent_local_session_ids("kiro", limit=10)

    assert recent == ("new", "old")


def test_load_pi_session_follows_the_current_branch(tmp_path: Path) -> None:
    """Pi import follows parent links from the last entry instead of stale branches."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "root-user",
            "parentId": None,
            "message": {"role": "user", "content": [{"type": "text", "text": "start"}]},
        },
        {
            "type": "message",
            "id": "stale-assistant",
            "parentId": "root-user",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "stale branch"}],
            },
        },
        {
            "type": "message",
            "id": "active-user",
            "parentId": "root-user",
            "message": {"role": "user", "content": "take another approach"},
        },
        {
            "type": "message",
            "id": "active-assistant",
            "parentId": "active-user",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "active answer"}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_pi_session(session_id, pi_home=tmp_path)

    assert imported.source == "pi"
    assert imported.workspace == "/repo"
    assert [item.data.model_dump()["content"][0]["text"] for item in imported.items] == [
        "start",
        "take another approach",
        "active answer",
    ]


def test_load_pi_session_preserves_tool_calls_and_results(tmp_path: Path) -> None:
    """Pi assistant tool blocks and tool results remain ordinary tool items."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "assistant-tool",
            "parentId": None,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "bash",
                        "arguments": {"cmd": "ls"},
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "tool-result",
            "parentId": "assistant-tool",
            "message": {
                "role": "toolResult",
                "toolCallId": "call-1",
                "content": [{"type": "text", "text": "README.md"}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_pi_session(session_id, pi_home=tmp_path)

    assert [item.type for item in imported.items] == [
        "message",
        "function_call",
        "function_call_output",
    ]
    assert imported.items[1].data.model_dump() == {
        "agent": "pi-native-ui",
        "name": "bash",
        "arguments": '{"cmd":"ls"}',
        "call_id": "call-1",
    }
    assert imported.items[2].data.model_dump() == {
        "call_id": "call-1",
        "output": "README.md",
    }


def test_load_pi_session_rejects_an_orphaned_active_leaf(tmp_path: Path) -> None:
    """A broken Pi parent chain cannot be claimed as a partial import."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "orphan",
            "parentId": "missing",
            "message": {"role": "user", "content": "partial"},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    with pytest.raises(FileNotFoundError, match="broken parent chain"):
        load_pi_session(session_id, pi_home=tmp_path)


def test_load_pi_session_migrates_legacy_linear_history(tmp_path: Path) -> None:
    """Pi v1 entries without tree ids import in their original linear order."""
    session_id = "legacy.session"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 1, "id": session_id, "cwd": "/repo"},
        {"type": "message", "message": {"role": "user", "content": "hello"}},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "hi"}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_pi_session(session_id, pi_home=tmp_path)

    assert [item.data.model_dump()["content"][0]["text"] for item in imported.items] == [
        "hello",
        "hi",
    ]


def test_load_pi_session_preserves_images_tool_order_and_aborted_state(tmp_path: Path) -> None:
    """Pi content retains images, tool position, and interrupted assistant state."""
    session_id = "my-feature"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "11111111",
            "parentId": None,
            "message": {
                "role": "user",
                "content": [
                    {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                    {"type": "text", "text": "inspect this"},
                ],
            },
        },
        {
            "type": "message",
            "id": "22222222",
            "parentId": "11111111",
            "message": {
                "role": "assistant",
                "stopReason": "aborted",
                "content": [
                    {"type": "text", "text": "Before."},
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "bash",
                        "arguments": {"cmd": "ls"},
                    },
                    {"type": "text", "text": "After."},
                ],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_pi_session(session_id, pi_home=tmp_path)

    assert [item.type for item in imported.items] == [
        "message",
        "message",
        "function_call",
        "message",
    ]
    assert imported.items[0].data.model_dump()["content"] == [
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        {"type": "input_text", "text": "inspect this"},
    ]
    assert imported.items[1].data.model_dump()["interrupted"] is True
    assert imported.items[3].data.model_dump()["interrupted"] is True


def test_load_pi_session_preserves_active_branch_summary(tmp_path: Path) -> None:
    """Pi branch summaries remain durable context for later active turns."""
    session_id = "branch-summary"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "11111111",
            "parentId": None,
            "message": {"role": "user", "content": "start"},
        },
        {
            "type": "branch_summary",
            "id": "22222222",
            "parentId": "11111111",
            "fromId": "stale-leaf",
            "summary": "Changed auth.py and found a token race.",
        },
        {
            "type": "message",
            "id": "33333333",
            "parentId": "22222222",
            "message": {"role": "user", "content": "continue"},
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_pi_session(session_id, pi_home=tmp_path)

    assert [item.data.is_meta for item in imported.items] == [False, True, False]
    assert "Changed auth.py" in imported.items[1].data.model_dump()["content"][0]["text"]


def test_list_recent_pi_sessions_scans_project_directories(tmp_path: Path, monkeypatch) -> None:
    """Pi batch discovery extracts session UUIDs from timestamped files."""
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    session_ids = (
        "019f8648-2797-7170-bf73-837f2655c471",
        "019f8648-2797-7170-bf73-837f2655c472",
    )
    for index, session_id in enumerate(session_ids, start=1):
        transcript = tmp_path / "sessions" / f"--repo-{index}--" / f"stamp_{session_id}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(
            json.dumps({"type": "session", "version": 3, "id": session_id}) + "\n",
            encoding="utf-8",
        )
        os.utime(transcript, (index, index))

    recent = list_recent_local_session_ids("pi", limit=10)

    assert recent == tuple(reversed(session_ids))


def test_list_recent_pi_sessions_supports_custom_ids(tmp_path: Path, monkeypatch) -> None:
    """Pi discovery reads safe custom session ids from transcript headers."""
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    transcript = tmp_path / "sessions" / "--repo--" / "stamp_my-feature.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"type": "session", "version": 3, "id": "my-feature", "cwd": "/repo"}) + "\n",
        encoding="utf-8",
    )

    assert list_recent_local_session_ids("pi", limit=10) == ("my-feature",)


def test_load_omp_session_reads_title_and_branch(tmp_path: Path) -> None:
    """omp import scans past the leading title record and follows the active branch."""
    session_id = "01a2750a-5a65-75ec-87b4-6825982e8c11"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "title", "title": "omnigent"},
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "root-user",
            "parentId": None,
            "message": {"role": "user", "content": [{"type": "text", "text": "start"}]},
        },
        {
            "type": "message",
            "id": "stale-assistant",
            "parentId": "root-user",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "stale branch"}],
            },
        },
        {
            "type": "message",
            "id": "active-user",
            "parentId": "root-user",
            "message": {"role": "user", "content": "take another approach"},
        },
        {
            "type": "message",
            "id": "active-assistant",
            "parentId": "active-user",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "active answer"}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_omp_session(session_id, omp_home=tmp_path)

    assert imported.source == "omp"
    assert imported.native_title == "omnigent"
    assert imported.workspace == "/repo"
    assert [item.data.model_dump()["content"][0]["text"] for item in imported.items] == [
        "start",
        "take another approach",
        "active answer",
    ]


def test_load_omp_session_preserves_tool_calls_and_results(tmp_path: Path) -> None:
    """omp assistant tool blocks and tool results remain ordinary tool items."""
    session_id = "019f8648-2797-7170-bf73-837f2655c47e"
    transcript = tmp_path / "sessions" / "--repo--" / f"stamp_{session_id}.jsonl"
    transcript.parent.mkdir(parents=True)
    records = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
        {
            "type": "message",
            "id": "assistant-tool",
            "parentId": None,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "toolCall",
                        "id": "call-1",
                        "name": "bash",
                        "arguments": {"cmd": "ls"},
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "tool-result",
            "parentId": "assistant-tool",
            "message": {
                "role": "toolResult",
                "toolCallId": "call-1",
                "content": [{"type": "text", "text": "README.md"}],
            },
        },
    ]
    transcript.write_text(
        "".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8"
    )

    imported = load_omp_session(session_id, omp_home=tmp_path)

    assert [item.type for item in imported.items] == [
        "message",
        "function_call",
        "function_call_output",
    ]
    assert imported.items[1].data.model_dump() == {
        "agent": "pi-native-ui",
        "name": "bash",
        "arguments": '{"cmd":"ls"}',
        "call_id": "call-1",
    }
    assert imported.items[2].data.model_dump() == {
        "call_id": "call-1",
        "output": "README.md",
    }


def test_load_omp_session_rejects_missing(tmp_path: Path) -> None:
    """An omp id with no matching transcript reports not-found."""
    with pytest.raises(SessionImportNotFoundError):
        load_omp_session("019f8648-2797-7170-bf73-837f2655c47e", omp_home=tmp_path)


def test_list_recent_omp_sessions_scans_project_directories(tmp_path: Path, monkeypatch) -> None:
    """omp batch discovery extracts session UUIDs from timestamped files."""
    # omp is a pi-coding-agent fork: it honours PI_CODING_AGENT_DIR (there is no
    # OMP_CODING_AGENT_DIR), so discovery reads that override.
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    session_ids = (
        "019f8648-2797-7170-bf73-837f2655c471",
        "019f8648-2797-7170-bf73-837f2655c472",
    )
    for index, session_id in enumerate(session_ids, start=1):
        transcript = tmp_path / "sessions" / f"--repo-{index}--" / f"stamp_{session_id}.jsonl"
        transcript.parent.mkdir(parents=True)
        # omp leads with a title record, so discovery must scan past it.
        transcript.write_text(
            json.dumps({"type": "title", "title": f"repo {index}"})
            + "\n"
            + json.dumps({"type": "session", "version": 3, "id": session_id})
            + "\n",
            encoding="utf-8",
        )
        os.utime(transcript, (index, index))

    recent = list_recent_local_session_ids("omp", limit=10)

    assert recent == tuple(reversed(session_ids))


def test_load_kimi_session_normalizes_wire_messages(tmp_path: Path) -> None:
    """A Kimi wire log imports visible prompts and completed assistant text."""
    session_id = "session_20260721_abc"
    session_dir = tmp_path / "sessions" / "wd_repo" / session_id
    wire = session_dir / "agents" / "main" / "wire.jsonl"
    wire.parent.mkdir(parents=True)
    (tmp_path / "session_index.jsonl").write_text(
        json.dumps({"sessionDir": str(session_dir), "workDir": "/repo"}) + "\n",
        encoding="utf-8",
    )
    records = [
        {
            "type": "turn.prompt",
            "origin": {"kind": "user"},
            "input": [{"type": "text", "text": "inspect TODO.md"}],
        },
        {
            "type": "context.append_loop_event",
            "event": {
                "type": "content.part",
                "uuid": "assistant-1",
                "part": {"type": "think", "think": "private reasoning"},
            },
        },
        {
            "type": "context.append_loop_event",
            "event": {
                "type": "content.part",
                "uuid": "assistant-1",
                "part": {"type": "text", "text": "Done."},
            },
        },
    ]
    wire.write_text("".join(f"{json.dumps(record)}\n" for record in records), encoding="utf-8")

    imported = load_kimi_session(session_id, kimi_home=tmp_path)

    assert imported.source == "kimi"
    assert imported.workspace == "/repo"
    assert imported.title == "inspect TODO.md"
    assert [item.data.model_dump()["role"] for item in imported.items] == [
        "user",
        "assistant",
    ]
    assert imported.items[1].data.model_dump()["agent"] == "kimi-native-ui"


def test_list_recent_kimi_sessions_uses_wire_recency(tmp_path: Path, monkeypatch) -> None:
    """Kimi batch discovery identifies session directories by wire-log recency."""
    monkeypatch.setenv("KIMI_CODE_HOME", str(tmp_path))
    for session_id, modified_at in (("session_old", 1), ("session_new", 3)):
        wire = tmp_path / "sessions" / "wd_repo" / session_id / "agents" / "main" / "wire.jsonl"
        wire.parent.mkdir(parents=True)
        wire.touch()
        os.utime(wire, (modified_at, modified_at))

    recent = list_recent_local_session_ids("kimi", limit=10)

    assert recent == ("session_new", "session_old")


def test_list_recent_sessions_across_harnesses_merges_by_global_recency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """'all' keeps the globally-newest sessions, not `limit` per harness."""
    per_source = {
        "claude": [("c_new", 100.0), ("c_old", 10.0)],
        "codex": [("x_mid", 50.0), ("x_older", 5.0)],
    }

    def fake_recency(source: str, *, limit: int) -> list[tuple[str, float]]:
        return per_source.get(source, [])[:limit]

    monkeypatch.setattr(local_import, "_recent_local_sessions_with_recency", fake_recency)

    result = local_import.list_recent_sessions_across_harnesses(limit=3)

    # Top 3 by global recency, newest first — not 3 from each harness.
    assert result == [("claude", "c_new"), ("codex", "x_mid"), ("claude", "c_old")]


def test_list_recent_sessions_across_harnesses_normalizes_millisecond_recency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A millisecond timestamp (OpenCode) must not always outrank mtime seconds."""
    per_source = {
        # OpenCode reports epoch millis; claude's mtime seconds is actually newer.
        "opencode": [("o1", 1_700_000_000_000.0)],
        "claude": [("c1", 1_700_000_500.0)],
    }

    def fake_recency(source: str, *, limit: int) -> list[tuple[str, float]]:
        return per_source.get(source, [])[:limit]

    monkeypatch.setattr(local_import, "_recent_local_sessions_with_recency", fake_recency)

    result = local_import.list_recent_sessions_across_harnesses(limit=1)

    assert result == [("claude", "c1")]


@pytest.mark.parametrize("version", [1, 3])
@pytest.mark.parametrize(
    "boundary", ["recent", "recent-image", "recent-image-only", "all", "missing", "repeated"]
)
def test_pi_import_retains_compaction_for_resume(
    tmp_path: Path, version: int, boundary: str
) -> None:
    """Keep readable history while resuming only the summary and retained tail."""
    keep_recent = boundary.startswith("recent")
    records = [
        {"type": "session", "version": version, "id": "old-pi", "cwd": "/repo"},
        {"type": "message", "message": {"role": "user", "content": "old large prompt"}},
        {"type": "message", "message": {"role": "assistant", "content": "old large answer"}},
        {"type": "message", "message": {"role": "user", "content": "recent question"}},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "toolCall",
                        "id": "read-1",
                        "name": "read",
                        "arguments": {"path": "a.txt"},
                    }
                ],
            },
        },
        {
            "type": "message",
            "message": {
                "role": "toolResult",
                "toolCallId": "read-1",
                "content": [{"type": "text", "text": "recent file"}],
            },
        },
        {
            "type": "compaction",
            "summary": "Remember the migration decision.",
            "tokensBefore": 10000,
        },
        {"type": "message", "message": {"role": "user", "content": "continue after compaction"}},
    ]
    if "image" in boundary:
        records[3]["message"]["content"] = [
            *([] if boundary.endswith("only") else [{"type": "text", "text": "recent question"}]),
            {"type": "image", "mimeType": "image/png", "data": "aW1hZ2U="},
        ]
    for index, record in enumerate(records[1:], 1):
        record.update(id=f"entry-{index}", parentId=f"entry-{index - 1}" if index > 1 else None)
    records[6]["firstKeptEntryId"] = "entry-3" if keep_recent else "entry-6"
    if boundary == "missing":
        records[6]["firstKeptEntryId"] = "missing"
    if boundary == "repeated":
        records.append(
            {
                "type": "compaction",
                "id": "entry-8",
                "parentId": "entry-7",
                "summary": "Updated migration decision.",
                "firstKeptEntryId": "entry-7",
                "firstKeptEntryIndex": 7,
            }
        )
    if version == 1:
        # Pi's migrateV1ToV2 indexes entries including the session header.
        records[6]["firstKeptEntryIndex"] = (
            3 if keep_recent else 99 if boundary == "missing" else 6
        )
        records[6].pop("firstKeptEntryId")
        for record in records[1:]:
            record.pop("id")
            record.pop("parentId")
            record.pop("firstKeptEntryId", None)
    path = tmp_path / "sessions" / "repo" / "old.jsonl"
    path.parent.mkdir(parents=True)
    original = "".join(json.dumps(record) + "\n" for record in records)
    path.write_text(original)

    imported = load_pi_session("old-pi", pi_home=tmp_path)
    assert path.read_text() == original
    assert "old large answer" in json.dumps([item.data.model_dump() for item in imported.items])
    checkpoints = [item for item in imported.items if item.type == "compaction"]
    assert len(checkpoints) == {"missing": 0, "repeated": 2}.get(boundary, 1)
    if "image" in boundary:
        assert "data:image/png;base64,aW1hZ2U=" in json.dumps(
            [item.data.model_dump() for item in imported.items]
        )
    rebuilt = pi_session_records_from_session_items(
        [
            {"type": item.type, "response_id": item.response_id, **item.data.model_dump()}
            for item in imported.items
        ],
        session_id="imported",
        external_session_id="old-pi",
        cwd=Path("/repo"),
    )
    context = json.dumps(rebuilt)
    assert "continue after compaction" in context
    if boundary == "missing":
        assert "old large answer" in context
        assert "recent file" in context
        return
    if boundary == "repeated":
        assert "Updated migration decision." in context
        assert "Remember the migration decision." not in context
    else:
        assert "Remember the migration decision." in context
    assert "old large" not in context
    assert ("recent question" in context) is (keep_recent and not boundary.endswith("only"))
    assert ("recent file" in context) is keep_recent
    if keep_recent:
        result = next(
            row["message"] for row in rebuilt if row.get("message", {}).get("role") == "toolResult"
        )
        assert result["toolName"] == "read"


def test_load_codex_session_does_not_hold_ignored_records(tmp_path: Path) -> None:
    """Records the import ignores are read past, so peak memory does not grow with them."""
    session_id = "019e96aa-0be2-7343-8d3b-6f914d60936b"
    rollout = tmp_path / "sessions" / "2026" / "07" / "15" / f"rollout-x-{session_id}.jsonl"
    rollout.parent.mkdir(parents=True)
    ignored = json.dumps(
        {"type": "event_msg", "payload": {"type": "token_count", "info": "x" * 2000}}
    )
    with rollout.open("w", encoding="utf-8") as handle:
        handle.write(
            json.dumps({"type": "session_meta", "payload": {"id": session_id, "cwd": "/repo"}})
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "prompt"}],
                    },
                }
            )
            + "\n"
        )
        # About 8 MiB of records the import ignores.
        handle.writelines(ignored + "\n" for _ in range(4000))

    tracemalloc.start()
    try:
        imported = load_codex_session(session_id, codex_home=tmp_path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert imported.title == "prompt"
    # Holding every raw line would peak near the file size, which is several MiB here.
    assert peak < 2 * 1024 * 1024
