"""An over-long local history imports its first items, with a notice item at the end."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import (
    ErrorData,
    MessageData,
    NewConversationItem,
    parse_item_data,
)
from omnigent.server.routes import imports as imports_module
from omnigent.session_import import local as local_module
from omnigent.session_import.local import (
    IMPORT_MAX_ITEMS,
    IMPORT_TRIMMED_NOTICE_CODE,
    cap_import_items,
    load_local_session,
)
from tests._helpers.claude_compaction import claude_record, retained_compaction_transcript

_CLAUDE_ID = "a1b2c3d4-1234-5678-9abc-def012345670"


_CODEX_ID = "0199a5c0-1234-7abc-8def-0123456789ab"


def _user(text: str, response_id: str) -> NewConversationItem:
    return NewConversationItem(
        type="message",
        response_id=response_id,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )


def _turn(n: int) -> list[NewConversationItem]:
    """user prompt, assistant text, tool call, tool output: one 4-item turn."""
    rid = f"r{n}"
    return [
        _user(f"turn {n}", rid),
        NewConversationItem(
            type="message",
            response_id=rid,
            data=parse_item_data(
                "message",
                {
                    "role": "assistant",
                    "agent": "a",
                    "content": [{"type": "output_text", "text": f"ok {n}"}],
                },
            ),
        ),
        NewConversationItem(
            type="function_call",
            response_id=rid,
            data=parse_item_data(
                "function_call",
                {"agent": "a", "name": "Bash", "arguments": "{}", "call_id": f"c{n}"},
            ),
        ),
        NewConversationItem(
            type="function_call_output",
            response_id=rid,
            data=parse_item_data(
                "function_call_output", {"call_id": f"c{n}", "output": f"out {n}"}
            ),
        ),
    ]


def _turns(count: int) -> list[NewConversationItem]:
    return [item for n in range(count) for item in _turn(n)]


def _err(item: NewConversationItem) -> ErrorData:
    assert isinstance(item.data, ErrorData), item
    return item.data


def _msg(item: NewConversationItem) -> MessageData:
    assert isinstance(item.data, MessageData), item
    return item.data


def _text(item: NewConversationItem) -> str:
    assert isinstance(item.data, MessageData)
    return str(item.data.content[0]["text"])


class CapImportItemsTest(unittest.TestCase):
    def test_under_the_cap_is_unchanged(self) -> None:
        items = _turns(3)
        kept, dropped = cap_import_items(items, max_items=12)
        assert dropped == 0
        assert list(kept) == items

    def test_over_the_cap_keeps_the_first_items_and_ends_with_the_notice(self) -> None:
        # 10 turns = 40 items; a cap of 12 keeps the first 11 and the notice.
        items = _turns(10)
        kept, dropped = cap_import_items(items, max_items=12)
        assert len(kept) == 12
        assert list(kept[:11]) == items[:11]
        assert kept[-1].type == "error"
        assert dropped == 29
        # The cut may end on a tool call without its output.
        assert kept[-2].type == "function_call"

    def test_notice_is_a_visible_info_item_that_round_trips(self) -> None:
        kept, _dropped = cap_import_items(_turns(10), max_items=10)
        notice = kept[-1]
        assert isinstance(notice.data, ErrorData)
        assert notice.data.level == "info"
        assert notice.data.code == IMPORT_TRIMMED_NOTICE_CODE
        assert notice.data.title == "Later history not imported"
        assert notice.data.message == (
            "This session was too long to import in full, so only its first 9 items were "
            "imported; the 31 later items were left out."
        )
        # The CLI and host send items as JSON; the server re-parses them.
        wire = notice.data.model_dump(mode="json", exclude_none=True)
        assert parse_item_data(notice.type, wire) == notice.data
        reparsed = imports_module.ImportItemInput.model_validate(
            {"type": notice.type, "response_id": notice.response_id, "data": wire}
        ).to_item()
        assert reparsed.data == notice.data

    def test_notice_wording_for_one_item_kept(self) -> None:
        kept, _dropped = cap_import_items(_turns(1)[:3], max_items=2)
        assert _err(kept[-1]).message.endswith(
            "only its first 1 item was imported; the 2 later items were left out."
        )

    def test_default_cap_is_the_server_limit(self) -> None:
        assert IMPORT_MAX_ITEMS == imports_module.MAX_IMPORT_ITEMS


def _claude_record(record: dict[str, Any], session_id: str, n: int) -> dict[str, Any]:
    return {
        "uuid": str(uuid.UUID(int=n + 1)),
        "parentUuid": str(uuid.UUID(int=n)) if n else None,
        "sessionId": session_id,
        "cwd": "/repo",
        "timestamp": "2026-10-01T00:00:00.000Z",
        "isSidechain": False,
        "userType": "external",
        "version": "2.1.0",
        **record,
    }


def write_claude_transcript(
    home: Path,
    session_id: str,
    *,
    turns: int,
    compact_after: int | None = None,
    title: str | None = None,
) -> Path:
    """A Claude Code transcript of ``turns`` 4-item turns (prompt "turn N")."""
    records: list[dict[str, Any]] = []
    for n in range(turns):
        records.append({"type": "user", "message": {"role": "user", "content": f"turn {n}"}})
        records.append(
            {
                "type": "assistant",
                "message": {
                    "id": f"msg_{n}",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-sonnet-4-5",
                    "content": [
                        {"type": "text", "text": f"ok {n}"},
                        {
                            "type": "tool_use",
                            "id": f"toolu_{n}",
                            "name": "Bash",
                            "input": {"command": "true"},
                        },
                    ],
                },
            }
        )
        records.append(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {"type": "tool_result", "tool_use_id": f"toolu_{n}", "content": f"out {n}"}
                    ],
                },
            }
        )
        if compact_after is not None and n == compact_after:
            records.append(
                {
                    "type": "user",
                    "isCompactSummary": True,
                    "message": {
                        "role": "user",
                        "content": "This session is being continued from a previous conversation.",
                    },
                }
            )
    lines = [json.dumps(_claude_record(r, session_id, i)) for i, r in enumerate(records)]
    if title is not None:
        lines.append(json.dumps({"type": "ai-title", "aiTitle": title, "sessionId": session_id}))
    path = home / ".claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_codex_rollout(home: Path, session_id: str, *, turns: int) -> Path:
    """A Codex rollout of ``turns`` 4-item turns (prompt "turn N"), no native title."""

    def rec(kind: str, payload: dict[str, Any]) -> str:
        return json.dumps(
            {"timestamp": "2026-10-01T00:00:00.000Z", "type": kind, "payload": payload}
        )

    lines = [
        rec(
            "session_meta",
            {"id": session_id, "cwd": "/repo", "originator": "codex_cli_rs", "source": "cli"},
        )
    ]
    for n in range(turns):
        lines.append(rec("turn_context", {"turn_id": f"t{n}", "cwd": "/repo"}))
        lines.append(
            rec(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"turn {n}"}],
                },
            )
        )
        lines.append(
            rec(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"ok {n}"}],
                },
            )
        )
        lines.append(
            rec(
                "response_item",
                {"type": "function_call", "name": "shell", "arguments": "{}", "call_id": f"c{n}"},
            )
        )
        lines.append(
            rec(
                "response_item",
                {"type": "function_call_output", "call_id": f"c{n}", "output": f"out {n}"},
            )
        )
    path = (
        home
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "01"
        / f"rollout-2026-10-01T00-00-00-{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class LoaderTrimTestCase(unittest.TestCase):
    """A throwaway HOME holding real transcripts, with a small import cap."""

    cap = 10

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "CODEX_HOME": str(self.home / ".codex"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))
        os.environ.pop("CLAUDE_CONFIG_DIR")
        self.enterContext(mock.patch.object(local_module, "IMPORT_MAX_ITEMS", self.cap))
        self.enterContext(mock.patch.object(Path, "home", classmethod(lambda _cls: self.home)))


class LoadLocalSessionTrimTest(LoaderTrimTestCase):
    def test_claude_history_keeps_its_first_turns(self) -> None:
        write_claude_transcript(self.home, _CLAUDE_ID, turns=10)
        session = load_local_session("claude", _CLAUDE_ID)
        assert len(session.items) == self.cap
        assert _text(session.items[0]) == "turn 0"
        assert _notice(session).message.endswith("the 31 later items were left out.")
        assert session.trimmed_item_count == 31
        assert session.native_title is None
        assert session.title == "turn 0"

    def test_codex_history_keeps_its_first_turns(self) -> None:
        write_codex_rollout(self.home, _CODEX_ID, turns=10)
        session = load_local_session("codex", _CODEX_ID)
        assert len(session.items) == self.cap
        assert _text(session.items[0]) == "turn 0"
        assert session.items[-1].type == "error"
        assert session.title == "turn 0"

    def test_native_title_still_wins(self) -> None:
        write_claude_transcript(self.home, _CLAUDE_ID, turns=10, title="My renamed session")
        session = load_local_session("claude", _CLAUDE_ID)
        assert session.trimmed_item_count > 0
        assert session.title == "My renamed session"

    def test_under_the_cap_imports_unchanged(self) -> None:
        write_claude_transcript(self.home, _CLAUDE_ID, turns=2)
        session = load_local_session("claude", _CLAUDE_ID)
        assert session.trimmed_item_count == 0
        assert len(session.items) == 8
        assert all(item.type != "error" for item in session.items)
        assert session == local_module.load_claude_session(_CLAUDE_ID)

    def test_compaction_trim_applies_first(self) -> None:
        # Past the size threshold the loader starts at the last compaction
        # summary; the item cap then keeps the first items after it.
        write_claude_transcript(self.home, _CLAUDE_ID, turns=20, compact_after=4)
        with mock.patch.object(local_module, "_IMPORT_COMPACT_TRIM_BYTES", 0):
            compacted = local_module.load_claude_session(_CLAUDE_ID)
            session = load_local_session("claude", _CLAUDE_ID)
        # 1 summary + 15 turns after it.
        assert len(compacted.items) == 1 + 15 * 4
        assert session.items[: self.cap - 1] == compacted.items[: self.cap - 1]
        assert session.trimmed_item_count == len(compacted.items) - (self.cap - 1)
        # The summary is meta, so the title is the first real prompt after it.
        assert session.title == "turn 5"


def _notice(session: Any) -> ErrorData:
    notice = _err(session.items[-1])
    assert notice.code == IMPORT_TRIMMED_NOTICE_CODE, notice
    return notice


def _has_notice(session: Any) -> bool:
    last = session.items[-1]
    return isinstance(last.data, ErrorData) and last.data.code == IMPORT_TRIMMED_NOTICE_CODE


def _claude_turn(
    n: int, *, prompt: str | None = None, output: str | None = None
) -> list[dict[str, Any]]:
    """The three records of one 4-item Claude turn."""
    return [
        {"type": "user", "message": {"role": "user", "content": prompt or f"turn {n}"}},
        {
            "type": "assistant",
            "message": {
                "id": f"msg_{n}",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-5",
                "content": [
                    {"type": "text", "text": f"ok {n}"},
                    {
                        "type": "tool_use",
                        "id": f"toolu_{n}",
                        "name": "Bash",
                        "input": {"command": "true"},
                    },
                ],
            },
        },
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": f"toolu_{n}",
                        "content": output or f"out {n}",
                    }
                ],
            },
        },
    ]


def _claude_tool_step(n: int) -> list[dict[str, Any]]:
    """An assistant tool call and its result, with no prompt (one long turn)."""
    return _claude_turn(n)[1:]


def _retained_compaction_transcript() -> list[dict[str, Any]]:
    """A compaction that kept a request and its tool pair, then a turn after the summary."""
    return [
        *retained_compaction_transcript(session_id=_CLAUDE_ID),
        claude_record("user", "next", "summary", "post-compaction request", session_id=_CLAUDE_ID),
    ]


def _summary(
    text: str = "This session is being continued from a previous conversation.",
) -> dict[str, Any]:
    return {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": text}}


def _write_claude(
    home: Path, session_id: str, records: Sequence[dict[str, Any] | str], *, tail: str = ""
) -> Path:
    """Dicts become numbered Claude records; strings are written as raw lines."""
    lines = [
        r if isinstance(r, str) else json.dumps(_claude_record(r, session_id, n))
        for n, r in enumerate(records)
    ]
    path = home / ".claude" / "projects" / "-repo" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n" + tail, encoding="utf-8")
    return path


def _codex_line(kind: str, payload: dict[str, Any]) -> str:
    return json.dumps({"timestamp": "2026-10-01T00:00:00.000Z", "type": kind, "payload": payload})


def _codex_turn(n: int, *, prompt: str | None = None) -> list[str]:
    return [
        _codex_line("turn_context", {"turn_id": f"t{n}", "cwd": "/repo"}),
        _codex_line(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": prompt or f"turn {n}"}],
            },
        ),
        _codex_line(
            "response_item", {"type": "reasoning", "summary": [], "encrypted_content": "x"}
        ),
        _codex_line(
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": f"ok {n}"}],
            },
        ),
        _codex_line(
            "response_item",
            {"type": "function_call", "name": "shell", "arguments": "{}", "call_id": f"c{n}"},
        ),
        _codex_line(
            "response_item",
            {"type": "function_call_output", "call_id": f"c{n}", "output": f"out {n}"},
        ),
    ]


def _codex_compacted(summary: str) -> str:
    history = [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": summary}]}
    ]
    return _codex_line("compacted", {"message": "", "replacement_history": history})


def _write_codex(
    home: Path,
    session_id: str,
    lines: list[str],
    *,
    cwd: str = "/repo",
    tail: str = "",
    internal: bool = True,
) -> Path:
    meta = _codex_line(
        "session_meta",
        {"id": session_id, "cwd": cwd, "originator": "codex_cli_rs", "source": "cli"},
    )
    context = _codex_line(
        "response_item",
        {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "<environment_context>\n</environment_context>"}
            ],
        },
    )
    path = (
        home
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "01"
        / f"rollout-2026-10-01T00-00-00-{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join([meta, *([context] if internal else []), *lines]) + "\n" + tail, encoding="utf-8"
    )
    return path


class LoaderShapeTest(LoaderTrimTestCase):
    """Loader outputs for tool-only sessions and Codex native titles."""

    def assert_importable(self, session: Any) -> None:
        """What the CLI and the host would send passes the server's own validation."""
        imports_module.ImportSessionRequest.model_validate(
            {
                "source": session.source,
                "external_session_id": session.external_session_id,
                "workspace": session.workspace,
                "title": session.title,
                "items": [
                    {
                        "type": i.type,
                        "response_id": i.response_id,
                        "data": i.data.model_dump(mode="json", exclude_none=True),
                    }
                    for i in session.items
                ],
            }
        )
        assert len(session.items) <= IMPORT_MAX_ITEMS

    def test_a_session_of_only_tool_items_imports_untitled(self) -> None:
        _write_claude(self.home, _CLAUDE_ID, [r for n in range(300) for r in _claude_tool_step(n)])
        session = load_local_session("claude", _CLAUDE_ID)
        assert not any(
            isinstance(i.data, MessageData) and i.data.role == "user" for i in session.items
        )
        assert session.title is None
        self.assert_importable(session)

    def test_codex_tool_items_only(self) -> None:
        steps = [
            _codex_line(
                "response_item",
                {"type": "function_call", "name": "shell", "arguments": "{}", "call_id": f"c{n}"},
            )
            for n in range(400)
        ]
        _write_codex(self.home, _CODEX_ID, steps)
        session = load_local_session("codex", _CODEX_ID)
        assert session.title is None
        self.assert_importable(session)

    def test_codex_native_title_wins(self) -> None:
        _write_codex(self.home, _CODEX_ID, [line for n in range(150) for line in _codex_turn(n)])
        index = self.home / ".codex" / "session_index.jsonl"
        index.write_text(
            json.dumps({"id": _CODEX_ID, "thread_name": "Codex rename"}) + "\n", encoding="utf-8"
        )
        assert load_local_session("codex", _CODEX_ID).title == "Codex rename"
