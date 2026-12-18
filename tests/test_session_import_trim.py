"""An over-long local history imports its first items, with a notice item at the end."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import (
    CompactionData,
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
from omnigent.session_import.models import SessionReadBudgetError, from_last_compaction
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


def write_codex_rollout_ending_at_the_cap(home: Path, session_id: str, *, cap: int) -> int:
    """A Codex rollout whose budgeted read holds exactly ``cap`` items, its last compaction last.

    The ``compacted`` records after it hold no history, so the start search's checks run
    out on them and the read starts at the beginning. Returns the budget that ends the
    read right after the compaction, with history still to come.
    """
    prompts = [
        _codex_line(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": f"prompt {n}"}],
            },
        )
        for n in range(cap - 1)
    ]
    read = [*prompts, _codex_compacted("latest summary")]
    empty = [_codex_line("compacted", {"message": "", "replacement_history": []})] * 40
    later = prompts[:3]
    path = _write_codex(home, session_id, [*read, *empty, *later], internal=False)
    lines = path.read_bytes().splitlines(keepends=True)
    budget = sum(len(line) for line in lines[: 1 + len(read)])
    assert all(len(line) <= budget for line in lines) and len(empty[0]) * len(empty) > budget
    return budget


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


class _RecordingFile:
    """A real file object that records the size of each read made through it.

    ``after_seek`` runs once, before the first read after a seek past the file's start:
    the read of a window chosen from the file's end.
    """

    def __init__(
        self, handle: Any, sizes: list[int], after_seek: Callable[[], None] | None = None
    ) -> None:
        self._handle = handle
        self._sizes = sizes
        self._after_seek = after_seek
        self._sought = False

    def seek(self, offset: int, whence: int = 0) -> int:
        self._sought = self._sought or offset > 0
        return self._handle.seek(offset, whence)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._handle, name)

    def __enter__(self) -> _RecordingFile:
        return self

    def __exit__(self, *exc: object) -> None:
        self._handle.close()

    def __iter__(self) -> _RecordingFile:
        return self

    def __next__(self) -> Any:
        self._before_read()
        return self._record(next(self._handle))

    def read(self, size: int = -1) -> Any:
        self._before_read()
        return self._record(self._handle.read(size))

    def readline(self, size: int = -1) -> Any:
        self._before_read()
        return self._record(self._handle.readline(size))

    def _before_read(self) -> None:
        if self._sought and self._after_seek is not None:
            after_seek, self._after_seek = self._after_seek, None
            after_seek()

    def _record(self, data: bytes | str) -> bytes | str:
        self._sizes.append(len(data))
        return data


class BudgetTestCase(LoaderTrimTestCase):
    """Real transcripts with a small read budget; the cap is large unless a test lowers it."""

    cap = 1000

    def setUp(self) -> None:
        super().setUp()
        self.budget(4096)
        # Fixtures are tiny; let the compaction trim apply as it would past 2 MiB.
        self.enterContext(mock.patch.object(local_module, "_IMPORT_COMPACT_TRIM_BYTES", 0))

    def budget(self, size: int) -> None:
        self.enterContext(mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", size))

    def reads(self, path: Path, *, append_before_window_read: bytes = b"") -> list[int]:
        """The size of each read from a file object opened on ``path``, from now on.

        With ``append_before_window_read``, those bytes are appended to the file once the
        window to read has been chosen, just before it is read.
        """
        sizes: list[int] = []
        real_open = Path.open

        def append() -> None:
            with open(path, "ab") as handle:
                handle.write(append_before_window_read)

        def opening(target: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            handle = real_open(target, mode, *args, **kwargs)
            if target != path:
                return handle
            return _RecordingFile(handle, sizes, append if append_before_window_read else None)

        self.enterContext(mock.patch.object(Path, "open", opening))
        return sizes

    def full_read(self, source: str, session_id: str, **kwargs: Any) -> Any:
        """The same transcript read without a budget."""
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", None):
            return load_local_session(source, session_id, **kwargs)  # type: ignore[arg-type]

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


class ClaudeBudgetTest(BudgetTestCase):
    def test_a_giant_later_record_ends_the_read_before_it(self) -> None:
        records = [
            *_claude_turn(0),
            _summary("summary"),
            *_claude_turn(1),
            {"type": "user", "message": {"role": "user", "content": "B" * 20_000}},
        ]
        records += [r for n in range(2, 5) for r in _claude_turn(n)]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "summary"
        assert [i.type for i in session.items[1:]] == [
            "message",
            "message",
            "function_call",
            "function_call_output",
            "error",
        ]
        assert session.later_history_omitted is True
        # The summary is meta, so the title is the first prompt read after it.
        assert session.title == "turn 1"
        # Neither finding the summary nor reading from it takes the giant record whole.
        assert max(reads) <= 4096 + 1

    def test_records_that_say_they_are_not_summaries_are_not_candidates(self) -> None:
        # Each record sits past what the read from the summary reaches, so only a check
        # of it as a start would read it.
        not_summary = {
            "type": "user",
            "isCompactSummary": False,
            "message": {"role": "user", "content": "C" * 3_000},
        }
        records = [r for n in range(10) for r in _claude_turn(n)]
        records.append(_summary("summary"))
        records += [r for n in range(10, 40) for r in _claude_turn(n)]
        records += [not_summary] * 3
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "summary"
        assert max(reads) < 3_000

    def test_a_candidate_larger_than_the_budget_is_skipped(self) -> None:
        # The read couldn't hold a start record this large, so it starts at the summary
        # before it, and the large one isn't read at all.
        records = [r for n in range(10) for r in _claude_turn(n)]
        records.append(_summary("first summary"))
        records += [r for n in range(10, 12) for r in _claude_turn(n)]
        records.append(_summary("S" * 20_000))
        records += [r for n in range(12, 14) for r in _claude_turn(n)]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "first summary"
        assert _text(session.items[1]) == "turn 10"
        assert session.later_history_omitted is True
        assert max(reads) <= 4096 + 1

    def test_checks_that_use_up_the_budget_start_the_read_at_the_beginning(self) -> None:
        # Candidates that convert to no summary are checked from the last back. Once the
        # next check would read past the budget the search stops, and the read starts at
        # the beginning as it would without a compaction: the summary it reads is kept in place.
        records = [*_claude_turn(0), _summary("summary"), *_claude_turn(1)]
        records += [{"type": "user", "isCompactSummary": True}] * 30
        path = _write_claude(self.home, _CLAUDE_ID, records)
        marker_lines = [
            line for line in path.read_bytes().splitlines(keepends=True) if b"Summary" in line
        ]
        assert sum(len(line) for line in marker_lines[1:]) > 4096
        session = load_local_session("claude", _CLAUDE_ID)
        assert [_text(item) for item in session.items if isinstance(item.data, MessageData)][
            :4
        ] == ["turn 0", "ok 0", "summary", "turn 1"]
        assert session.later_history_omitted is True
        assert session.trimmed is False

    def test_starts_at_the_last_compaction_like_the_full_read(self) -> None:
        records = [r for n in range(100) for r in _claude_turn(n)]
        records[60:60] = [_summary("first summary")]
        records[-30:-30] = [_summary("last summary")]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        self.budget(path.stat().st_size // 2)
        session = load_local_session("claude", _CLAUDE_ID)
        full = self.full_read("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "last summary" and _msg(session.items[0]).is_meta
        assert not _has_notice(session)
        assert [(i.type, i.data) for i in session.items] == [(i.type, i.data) for i in full.items]
        assert session.title == full.title

    def test_compaction_markers_that_are_not_boundaries_are_skipped(self) -> None:
        # Each record below names the flag, but the transcript reader makes no summary of
        # it, so the full read's baseline is the real summary and the budgeted read's is too.
        quoted = {
            "type": "user",
            "message": {"role": "user", "content": 'look: {"isCompactSummary":true}'},
        }
        sidechain = {**_summary("sidechain summary"), "isSidechain": True}
        no_message = {"type": "user", "isCompactSummary": True}
        assistant = {
            "type": "assistant",
            "isCompactSummary": True,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "a summary"}]},
        }
        records = [r for n in range(100) for r in _claude_turn(n)]
        records[-60:-60] = [_summary("real summary")]
        records[-30:-30] = [quoted, sidechain]
        records[-9:-9] = [no_message]
        records[-3:-3] = [assistant]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        self.budget(path.stat().st_size // 2)
        session = load_local_session("claude", _CLAUDE_ID)
        full = self.full_read("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "real summary"
        assert not _has_notice(session)
        assert [(i.type, i.data) for i in session.items] == [(i.type, i.data) for i in full.items]

    def test_an_invalid_utf8_summary_is_not_a_boundary(self) -> None:
        # The full read drops a record that isn't valid UTF-8, so the boundary is the valid
        # summary before it, and the budgeted read must not fail on the dropped one.
        records = [r for n in range(100) for r in _claude_turn(n)]
        records[-30:-30] = [_summary("real summary")]
        records[-10:-10] = [_summary("UNDECODABLE")]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        path.write_bytes(path.read_bytes().replace(b"UNDECODABLE", b"bad\xffbyte"))
        self.budget(path.stat().st_size // 2)
        session = load_local_session("claude", _CLAUDE_ID)
        full = self.full_read("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "real summary"
        assert [(i.type, i.data) for i in session.items] == [(i.type, i.data) for i in full.items]

    def test_budgeted_read_from_the_summary_drops_the_turns_before_it(self) -> None:
        # The agent resumes from the summary, so a budgeted read starts there. Turns between a
        # compaction's kept turns and its summary are discarded, and the turns the compaction
        # kept sit before the summary too: a read from the summary imports neither, and the
        # import says the older history was cut.
        records = retained_compaction_transcript(session_id=_CLAUDE_ID)
        discarded = claude_record(
            "user", "discarded", "result", "discarded prompt", session_id=_CLAUDE_ID
        )
        boundary = next(i for i, r in enumerate(records) if r.get("type") == "system")
        records.insert(boundary, discarded)
        records.append(
            claude_record(
                "user", "next", "summary", "post-compaction request", session_id=_CLAUDE_ID
            )
        )
        lines = [json.dumps(r) for r in records]
        _write_claude(self.home, _CLAUDE_ID, lines)
        self.budget(sum(len(line.encode()) + 1 for line in lines[boundary + 1 :]))
        session = load_local_session("claude", _CLAUDE_ID)
        texts = [_text(item) for item in session.items if isinstance(item.data, MessageData)]
        assert texts == ["summary of older context", "post-compaction request"]
        assert "continue the retained request" not in texts
        assert session.later_history_omitted is False
        assert session.trimmed is True

    def test_budgeted_full_history_import_reads_the_whole_transcript(self) -> None:
        lines = [json.dumps(r) for r in _retained_compaction_transcript()]
        _write_claude(self.home, _CLAUDE_ID, lines)
        self.budget(sum(len(line.encode()) + 1 for line in lines[1:]))
        session = load_local_session("claude", _CLAUDE_ID, full_history=True)
        full = self.full_read("claude", _CLAUDE_ID, full_history=True)
        assert not _has_notice(session)
        assert [i.type for i in session.items] == [
            "message",
            "message",
            "function_call",
            "function_call_output",
            "compaction",
            "message",
        ]
        assert [(i.type, i.data) for i in session.items] == [(i.type, i.data) for i in full.items]

    def test_the_title_comes_from_title_records_alone(self) -> None:
        # A giant record that mentions a title isn't a title record, so it isn't read; the
        # last rename still beats a later AI title.
        records: list[dict[str, Any] | str] = [r for n in range(10) for r in _claude_turn(n)]
        records.append(
            json.dumps({"type": "custom-title", "customTitle": "Renamed", "sessionId": _CLAUDE_ID})
        )
        records.append(_summary("summary"))
        records += [r for n in range(10, 12) for r in _claude_turn(n)]
        records.append(
            {
                "type": "user",
                "message": {"role": "user", "content": "the -title is " + "T" * 20_000},
            }
        )
        records.append(
            json.dumps({"type": "ai-title", "aiTitle": "Generated", "sessionId": _CLAUDE_ID})
        )
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert session.title == "Renamed"
        assert max(reads) <= 4096 + 1

    def test_a_title_record_larger_than_the_budget_leaves_no_title(self) -> None:
        # The last rename can't be read under the budget, so the earlier one may not be the
        # name that wins; the import takes no native title rather than a stale one.
        records: list[dict[str, Any] | str] = [r for n in range(10) for r in _claude_turn(n)]
        records.append(
            json.dumps(
                {"type": "custom-title", "customTitle": "Old name", "sessionId": _CLAUDE_ID}
            )
        )
        records.append(_summary("summary"))
        records += [r for n in range(10, 12) for r in _claude_turn(n)]
        records.append(
            json.dumps(
                {"type": "custom-title", "customTitle": "N" * 20_000, "sessionId": _CLAUDE_ID}
            )
        )
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert session.native_title is None
        assert max(reads) <= 4096 + 1

    def test_the_workspace_skips_a_record_larger_than_the_budget(self) -> None:
        # The first record naming a cwd is too large to read under the budget, so the
        # workspace comes from the next one.
        records: list[dict[str, Any] | str] = [
            json.dumps({"type": "system", "subtype": "info", "content": "no cwd here"}),
            {
                "type": "user",
                "cwd": "/giant",
                "message": {"role": "user", "content": "G" * 20_000},
            },
            *(r for n in range(10) for r in _claude_turn(n)),
            _summary("summary"),
            *(r for n in range(10, 12) for r in _claude_turn(n)),
        ]
        path = _write_claude(self.home, _CLAUDE_ID, records)
        reads = self.reads(path)
        session = load_local_session("claude", _CLAUDE_ID)
        assert _text(session.items[0]) == "summary"
        assert session.workspace == "/repo"
        assert max(reads) <= 4096 + 1


class CodexBudgetTest(BudgetTestCase):
    def test_codex_stops_at_the_budget(self) -> None:
        _write_codex(self.home, _CODEX_ID, [line for n in range(150) for line in _codex_turn(n)])
        session = load_local_session("codex", _CODEX_ID)
        full = self.full_read("codex", _CODEX_ID)
        kept = len(session.items) - 1
        assert 0 < kept < len(full.items)
        assert session.items[:kept] == full.items[:kept]
        assert _notice(session).message.endswith("later history was left out.")
        # The injected <environment_context> message is meta, so the title is the first prompt.
        assert session.title == "turn 0" and session.workspace == "/repo"
        self.assert_importable(session)

    def test_codex_past_the_budget_starts_at_the_full_read_last_compaction(self) -> None:
        lines = [line for n in range(150) for line in _codex_turn(n)]
        # A compaction record with no history converts to nothing, so it isn't a baseline.
        lines[880:880] = [_codex_line("compacted", {"message": "", "replacement_history": []})]
        # The last compaction comes mid-turn, after turn 145's prompt, and the rest of that
        # turn follows it with no turn_context of its own.
        lines[872:872] = [_codex_compacted("last summary")]
        # The workspace moves before the compaction, and nothing after it names one.
        lines[400:400] = [_codex_line("session_meta", {"id": _CODEX_ID, "cwd": "/moved"})]
        lines[100:100] = [_codex_compacted("first summary")]
        path = _write_codex(self.home, _CODEX_ID, lines)
        (self.home / ".codex" / "session_index.jsonl").write_text(
            json.dumps({"id": _CODEX_ID, "thread_name": "Codex rename"}) + "\n", encoding="utf-8"
        )
        self.budget(path.stat().st_size // 2)
        session = load_local_session("codex", _CODEX_ID)
        full = self.full_read("codex", _CODEX_ID)
        first = session.items[0].data
        assert isinstance(first, CompactionData) and first.compacted_messages is not None
        assert first.compacted_messages[0]["content"][0][
            "text"
        ] == "last summary" and not _has_notice(session)
        # A rollout past the read budget cannot import whole: it keeps the full read's
        # items from the last compaction on, with the same turn ids and workspace.
        assert session.items == from_last_compaction(full.items)
        assert {item.response_id for item in session.items[1:4]} == {"codex:t145"}
        assert session.workspace == full.workspace == "/moved"
        assert session.trimmed is True
        assert session.title == "Codex rename"

    def test_a_read_stopped_at_the_cap_keeps_its_last_compaction_for_the_resend(self) -> None:
        # The budget notice takes the place of the read's last item, its latest compaction;
        # the resend still starts there, and says later history was left out too.
        self.enterContext(mock.patch.object(local_module, "IMPORT_MAX_ITEMS", 10))
        self.budget(write_codex_rollout_ending_at_the_cap(self.home, _CODEX_ID, cap=10))
        session = load_local_session("codex", _CODEX_ID)
        assert [i.type for i in session.items] == ["message"] * 9 + ["error"]
        assert _notice(session).message.endswith("later history was left out.")
        assert (session.trimmed_item_count, session.later_history_omitted) == (0, True)
        assert session.resend_items is not None
        assert [i.type for i in session.resend_items] == ["compaction", "error"]
        assert _err(session.resend_items[-1]).message.endswith("later history was left out.")
        assert session.resend_trimmed_item_count == 0

    def test_codex_giant_later_record_ends_the_read_before_it(self) -> None:
        lines = [*_codex_turn(0), *_codex_turn(1, prompt="E" * 20_000), *_codex_turn(2)]
        path = _write_codex(self.home, _CODEX_ID, lines)
        reads = self.reads(path)
        session = load_local_session("codex", _CODEX_ID)
        assert len(session.items) == 1 + 4 + 1 and session.later_history_omitted is True
        # Neither the search for a compaction nor the read takes the giant record whole.
        assert max(reads) <= 4096 + 1
        # Nor a first session_meta larger than the budget: nothing fits before it.
        giant_meta = {"id": _CODEX_ID, "cwd": "/repo", "base_instructions": "M" * 20_000}
        path.write_text(
            "\n".join([_codex_line("session_meta", giant_meta), *lines]) + "\n", encoding="utf-8"
        )
        reads.clear()
        with self.assertRaises(SessionReadBudgetError):
            load_local_session("codex", _CODEX_ID)
        assert max(reads) <= 4096 + 1


def _tree_history(*, giant: str = "") -> list[tuple[str, str | None, str]]:
    """``(id, parent, text)`` in file order: an abandoned branch, then the current one.

    The current branch has a sibling off ``c15`` that it moved on from, and ends at the
    last record. The abandoned branch's last record holds ``giant``.
    """
    nodes: list[tuple[str, str | None, str]] = [("r0", None, "root")]
    nodes += [(f"a{n}", "r0" if n == 1 else f"a{n - 1}", f"abandoned {n}") for n in range(1, 6)]
    nodes[-1] = (nodes[-1][0], nodes[-1][1], "abandoned 5" + giant)
    nodes += [(f"c{n}", "r0" if n == 1 else f"c{n - 1}", f"current {n}") for n in range(1, 16)]
    nodes.append(("s1", "c15", "sibling"))
    nodes += [(f"c{n}", f"c{n - 1}", f"current {n}") for n in range(16, 26)]
    return nodes


class TailWindowTest(BudgetTestCase):
    """A Qwen, Pi, Kiro or Kimi transcript past the budget is read from its end.

    That keeps its newest history: a Qwen or Pi branch ends at the transcript's last record.
    """

    def setUp(self) -> None:
        super().setUp()
        env = {
            "QWEN_HOME": str(self.home / ".qwen"),
            "PI_CODING_AGENT_DIR": str(self.home / ".pi"),
            "KIMI_CODE_HOME": str(self.home / ".kimi-code"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))

    def lines(self, path: Path, records: list[dict[str, Any]]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def kiro(self, texts: list[str]) -> Path:
        root = self.home / ".kiro" / "sessions" / "cli"
        root.mkdir(parents=True, exist_ok=True)
        (root / "kiro-tail.json").write_text(json.dumps({"cwd": "/w"}), encoding="utf-8")
        prompts = [
            {
                "kind": "Prompt",
                "data": {"message_id": f"m{n}", "content": [{"kind": "text", "data": text}]},
            }
            for n, text in enumerate(texts)
        ]
        return self.lines(root / "kiro-tail.jsonl", prompts)

    def kimi(self, rows: list[dict[str, Any]]) -> Path:
        wire = self.home / ".kimi-code" / "sessions" / "ws" / "session_tail" / "agents" / "main"
        return self.lines(wire / "wire.jsonl", rows)

    @staticmethod
    def kimi_prompt(text: str) -> dict[str, Any]:
        return {"type": "turn.prompt", "input": [{"type": "text", "text": text}]}

    def write(self, source: str, records: list[dict[str, Any]]) -> Path:
        path = (
            self.home / f".{source}" / ("projects/p/chats" if source == "qwen" else "sessions/p")
        )
        path = path / f"{source}-tree.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        return path

    def qwen(self, nodes: list[tuple[str, str | None, str]]) -> Path:
        return self.write(
            "qwen",
            [
                {
                    "uuid": node_id,
                    "parentUuid": parent,
                    "type": "user",
                    "cwd": "/w",
                    "message": {"role": "user", "parts": [{"text": text}]},
                }
                for node_id, parent, text in nodes
            ],
        )

    def pi(self, nodes: list[tuple[str, str | None, str]], *, version: int = 3) -> Path:
        header = {"type": "session", "version": version, "id": "pi-tree", "cwd": "/w"}
        entries: list[dict[str, Any]] = [
            {
                "type": "message",
                "id": node_id,
                "parentId": parent,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
            for node_id, parent, text in nodes
        ]
        return self.write("pi", [header, *entries])

    @staticmethod
    def budget_from(path: Path, node_id: str) -> int:
        """The budget whose window starts at the line of the record ``node_id``."""
        lines = path.read_bytes().splitlines(keepends=True)
        start = next(n for n, line in enumerate(lines) if f'"{node_id}"'.encode() in line)
        return sum(len(line) for line in lines[start:])

    def test_the_window_keeps_the_end_of_the_current_branch(self) -> None:
        for source, session_id in (("qwen", "qwen-tree"), ("pi", "pi-tree")):
            with self.subTest(source=source):
                writer = self.qwen if source == "qwen" else self.pi
                path = writer(_tree_history(giant=" " + "G" * 20_000))
                full = self.full_read(source, session_id)
                budget = self.budget_from(path, "c8")
                self.budget(budget)
                reads = self.reads(path)
                session = load_local_session(source, session_id)  # type: ignore[arg-type]
                # The full read's branch is the root, then c1 to c25: c8 is its ninth item.
                assert session.items[1:] == full.items[8:]
                assert _err(session.items[0]).message == (
                    "This session was too long to import in full, so only its last 18 items "
                    "were imported; earlier history was left out."
                )
                assert "sibling" not in [_text(item) for item in session.items[1:]]
                assert (session.earlier_history_omitted, session.later_history_omitted) == (
                    True,
                    False,
                )
                assert session.workspace == full.workspace == "/w"
                assert max(reads) <= budget + 1

    def test_a_linear_legacy_pi_window_keeps_all_of_it(self) -> None:
        # A legacy transcript has no parent links, so its window is all one branch, and
        # whatever came before it was left out.
        nodes: list[tuple[str, str | None, str]] = [
            (f"e{n}", None, f"legacy {n}") for n in range(40)
        ]
        path = self.pi(nodes, version=1)
        legacy = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        for entry in legacy[1:]:
            del entry["id"], entry["parentId"]
        path.write_text("".join(json.dumps(r) + "\n" for r in legacy), encoding="utf-8")
        self.budget(self.budget_from(path, "legacy 30"))
        session = load_local_session("pi", "pi-tree")
        assert [_text(item) for item in session.items[1:]] == [
            f"legacy {n}" for n in range(30, 40)
        ]
        assert _err(session.items[0]).title == "Earlier history not imported"
        assert session.earlier_history_omitted is True

    def test_a_window_without_a_readable_branch_is_unreadable(self) -> None:
        # A duplicate id in the window is still a broken parent chain, and a window whose
        # branch holds no history is a budget stop, not an empty session; neither is read
        # past the window.
        duplicate = _tree_history(giant=" " + "G" * 20_000)
        duplicate.append(("c20", "c25", "duplicate of c20"))
        no_history: list[tuple[str, str | None, str]] = [
            (f"r{n}", None if n == 0 else f"r{n - 1}", f"prompt {n}") for n in range(5)
        ]
        cases: list[tuple[list[tuple[str, str | None, str]], str, type[Exception], str]] = [
            (duplicate, "c8", FileNotFoundError, "broken parent chain"),
            (no_history, "q0", SessionReadBudgetError, "within the read budget"),
        ]
        # A linear log whose window holds only a record without history is a budget stop,
        # though the prompt before it would fit in the budget.
        quiet_kiro = self.kiro(["the only prompt"])
        with quiet_kiro.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"kind": "ToolResults", "data": {"out": "x" * 300}}) + "\n")
        quiet_kimi = self.kimi(
            [
                self.kimi_prompt("the only prompt"),
                {"type": "llm.request", "model": "kimi-k2", "messages": "x" * 300},
            ]
        )
        for source, session_id, quiet in (
            ("kiro", "kiro-tail", quiet_kiro),
            ("kimi", "session_tail", quiet_kimi),
        ):
            with self.subTest(source=source):
                assert self.full_read(source, session_id).items
                self.budget(len(quiet.read_bytes().splitlines(keepends=True)[-1]))
                with self.assertRaises(SessionReadBudgetError):
                    load_local_session(source, session_id)  # type: ignore[arg-type]
        # A Pi window past a message larger than the budget holds only the header, read on
        # its own, so every history record was left out.
        self.pi([("m0", None, "G" * 20_000)])
        with self.subTest(source="pi"):
            assert self.full_read("pi", "pi-tree").items
            self.budget(4096)
            with self.assertRaises(SessionReadBudgetError):
                load_local_session("pi", "pi-tree")
        for nodes, start, error, message in cases:
            with self.subTest(error=error.__name__):
                path = self.qwen(nodes)
                if error is SessionReadBudgetError:
                    quiet = [
                        {
                            "uuid": f"q{n}",
                            "parentUuid": "r4" if n == 0 else f"q{n - 1}",
                            "type": "system",
                        }
                        for n in range(5)
                    ]
                    with path.open("a", encoding="utf-8") as handle:
                        handle.write("".join(json.dumps(r) + "\n" for r in quiet))
                budget = self.budget_from(path, start)
                self.budget(budget)
                reads = self.reads(path)
                with self.assertRaises(error) as raised:
                    load_local_session("qwen", "qwen-tree")
                assert message in str(raised.exception)
                assert max(reads) <= budget + 1

    def test_a_transcript_within_the_budget_is_read_as_before(self) -> None:
        # Within the budget the read is whole. A budget that leaves out the first history
        # record, here a giant one, reads the whole lines after it: the import is the end
        # of the whole one, after the notice, and the giant record isn't read.
        giant = "first " + "G" * 20_000
        nodes: list[tuple[str, str | None, str]] = [
            ("r0", None, giant),
            *((f"c{n}", "r0" if n == 1 else f"c{n - 1}", f"t{n}") for n in range(1, 6)),
        ]
        texts = [giant, *(f"t{n}" for n in range(1, 6))]
        cases = {
            "qwen": ("qwen-tree", self.qwen(nodes), '"c1"'),
            "pi": ("pi-tree", self.pi(nodes), '"c1"'),
            "kiro": ("kiro-tail", self.kiro(texts), '"m1"'),
            "kimi": ("session_tail", self.kimi([self.kimi_prompt(t) for t in texts]), '"t1"'),
        }
        for source, (session_id, path, second) in cases.items():
            with self.subTest(source=source):
                whole = self.full_read(source, session_id)
                self.budget(path.stat().st_size)
                assert load_local_session(source, session_id) == whole  # type: ignore[arg-type]
                lines = path.read_bytes().splitlines(keepends=True)
                start = next(n for n, line in enumerate(lines) if second.encode() in line)
                budget = sum(len(line) for line in lines[start:])
                self.budget(budget)
                reads = self.reads(path)
                short = load_local_session(source, session_id)  # type: ignore[arg-type]
                assert short.items[1:] == whole.items[1:]
                assert _err(short.items[0]).message == (
                    "This session was too long to import in full, so only its last 5 items "
                    "were imported; earlier history was left out."
                )
                assert (short.earlier_history_omitted, short.later_history_omitted) == (
                    True,
                    False,
                )
                assert short.workspace == whole.workspace
                assert max(reads) <= budget + 1

    def test_a_record_written_after_the_window_is_chosen_is_not_read(self) -> None:
        # A large record appended between choosing the window and reading it is newer than
        # the import: the read stops at the end the file had, after the window's own lines,
        # and the import says only that earlier history was left out.
        late_text = "late " + "L" * 50_000
        qwen_nodes: list[tuple[str, str | None, str]] = [
            (f"c{n}", None if n == 0 else f"c{n - 1}", f"t{n}") for n in range(10)
        ]
        texts = [f"t{n}" for n in range(10)]
        late_qwen = {
            "uuid": "late",
            "parentUuid": "c9",
            "type": "user",
            "cwd": "/w",
            "message": {"role": "user", "parts": [{"text": late_text}]},
        }
        late_kiro = {
            "kind": "Prompt",
            "data": {"message_id": "late", "content": [{"kind": "text", "data": late_text}]},
        }
        cases = {
            "qwen": ("qwen-tree", self.qwen(qwen_nodes), late_qwen),
            "kiro": ("kiro-tail", self.kiro(texts), late_kiro),
            "kimi": (
                "session_tail",
                self.kimi([self.kimi_prompt(t) for t in texts]),
                self.kimi_prompt(late_text),
            ),
        }
        for source, (session_id, path, late) in cases.items():
            with self.subTest(source=source):
                whole = self.full_read(source, session_id)
                window = sum(
                    len(line) for line in path.read_bytes().splitlines(keepends=True)[-5:]
                )
                self.budget(window)
                reads = self.reads(
                    path, append_before_window_read=json.dumps(late).encode() + b"\n"
                )
                session = load_local_session(source, session_id)  # type: ignore[arg-type]
                assert session.items[1:] == whole.items[-5:]
                assert _err(session.items[0]).title == "Earlier history not imported"
                assert (session.earlier_history_omitted, session.later_history_omitted) == (
                    True,
                    False,
                )
                assert max(reads) <= window + 1

    def test_a_compaction_whose_kept_entries_start_before_the_window_is_kept(self) -> None:
        # The compaction keeps entries from e20 on, but the window starts at e25: the
        # import keeps the compaction, with the kept entries the window holds, and a resend
        # still starts at it. Read whole, it keeps all of them, as it always has.
        nodes: list[tuple[str, str | None, str]] = [
            (f"e{n}", None if n == 0 else f"e{n - 1}", f"entry {n}") for n in range(30)
        ]
        path = self.pi(nodes)
        compaction = {
            "type": "compaction",
            "id": "k0",
            "parentId": "e29",
            "firstKeptEntryId": "e20",
            "summary": "kept summary",
        }
        after = {
            "type": "message",
            "id": "x0",
            "parentId": "k0",
            "message": {"role": "user", "content": [{"type": "text", "text": "after"}]},
        }
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(compaction) + "\n" + json.dumps(after) + "\n")

        def kept(session: Any) -> list[str]:
            (data,) = [i.data for i in session.items if isinstance(i.data, CompactionData)]
            assert isinstance(data, CompactionData) and data.summary == "kept summary"
            assert data.compacted_messages is not None
            return [message["content"][0]["text"] for message in data.compacted_messages[1:]]

        whole = self.full_read("pi", "pi-tree")
        assert kept(whole) == [f"entry {n}" for n in range(20, 30)]
        self.budget(self.budget_from(path, "e25"))
        session = load_local_session("pi", "pi-tree")
        assert session.earlier_history_omitted is True
        assert kept(session) == [f"entry {n}" for n in range(25, 30)]
        suffix = from_last_compaction(session.items)
        assert suffix is not None and [i.type for i in suffix] == ["compaction", "message"]

    def test_a_legacy_compaction_in_a_window_is_dropped(self) -> None:
        # A legacy compaction names its first kept entry by its index from the file's start.
        # A window starting at entry 20 doesn't hold that start, so wherever the index
        # points, before the window or inside it, the window import keeps no compaction.
        # Read whole, the compaction keeps its entries as before.
        for first_kept_index in (10, 30):
            with self.subTest(first_kept_index=first_kept_index):
                nodes: list[tuple[str, str | None, str]] = [
                    (f"e{n}", None, f"legacy {n}") for n in range(60)
                ]
                path = self.pi(nodes, version=1)
                records = [
                    json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                ]
                for entry in records[1:]:
                    del entry["id"], entry["parentId"]
                records.append(
                    {
                        "type": "compaction",
                        "summary": "legacy summary",
                        "firstKeptEntryIndex": first_kept_index,
                    }
                )
                path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
                whole = self.full_read("pi", "pi-tree")
                (data,) = [i.data for i in whole.items if isinstance(i.data, CompactionData)]
                assert data.compacted_messages is not None
                assert [m["content"][0]["text"] for m in data.compacted_messages[1:]] == [
                    f"legacy {n}" for n in range(first_kept_index - 1, 60)
                ]
                self.budget(self.budget_from(path, "legacy 20"))
                session = load_local_session("pi", "pi-tree")
                assert session.earlier_history_omitted is True
                assert not [i for i in session.items if i.type == "compaction"]
                assert [_text(i) for i in session.items[1:]] == [
                    f"legacy {n}" for n in range(20, 60)
                ]

    def test_a_window_over_the_cap_keeps_its_last_items_and_resends_its_compaction(self) -> None:
        # The window holds 20 items under a cap of 10: the import keeps its last 9. Its
        # compaction is the 6th, which that cut leaves out, so the resend starts there.
        nodes: list[tuple[str, str | None, str]] = [
            (f"e{n}", None if n == 0 else f"e{n - 1}", f"old {n}") for n in range(30)
        ]
        nodes += [(f"w{n}", "e29" if n == 0 else f"w{n - 1}", f"window {n}") for n in range(5)]
        path = self.pi(nodes)
        records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        compaction = {
            "type": "compaction",
            "id": "k0",
            "parentId": "w4",
            "firstKeptEntryId": "w4",
            "summary": "window summary",
        }
        later = [
            {
                "type": "message",
                "id": f"x{n}",
                "parentId": "k0" if n == 0 else f"x{n - 1}",
                "message": {"role": "user", "content": [{"type": "text", "text": f"after {n}"}]},
            }
            for n in range(14)
        ]
        path.write_text(
            "".join(json.dumps(r) + "\n" for r in [*records, compaction, *later]), encoding="utf-8"
        )
        # The window starts before the compaction, or at it, where it is the first item.
        for start in ("window 0", "k0"):
            with self.subTest(start=start):
                self.budget(self.budget_from(path, start))
                with mock.patch.object(local_module, "IMPORT_MAX_ITEMS", 10):
                    session = load_local_session("pi", "pi-tree")
                assert _err(session.items[0]).title == "Earlier history not imported"
                assert [_text(item) for item in session.items[1:]] == [
                    f"after {n}" for n in range(5, 14)
                ]
                assert (session.trimmed_item_count, session.earlier_history_omitted) == (0, True)
                assert session.resend_items is not None
                assert [i.type for i in session.resend_items] == ["compaction"] + [
                    "message"
                ] * 8 + ["error"]
                assert _err(session.resend_items[-1]).message.endswith(
                    "the 6 later items were left out."
                )
                assert session.resend_trimmed_item_count == 6
