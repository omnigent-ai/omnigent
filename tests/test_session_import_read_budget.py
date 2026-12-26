"""A local transcript over the read budget is read only that far, with a notice.

A read the budget ends before any history is a read error, not an empty session, and a
transcript no larger than the budget reads as it would without one.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import ErrorData
from omnigent.session_import import local as local_module
from omnigent.session_import.local import load_local_session
from omnigent.session_import.models import LocalSessionImport, SessionReadBudgetError
from tests.test_session_import_read_faults import (
    _codex_lines,
    _rec,
    _texts,
    codex,
    jsonl,
)
from tests.test_session_import_trim import assert_importable

_CODEX_ID = "0199a5c0-0000-7abc-8def-000000000001"
_CLAUDE_ID = "c-budget"


def _claude_prompt(text: str) -> dict[str, Any]:
    return {"type": "user", "message": {"role": "user", "content": text}}


def _claude_answer(text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def _codex_message(role: str, text: str) -> bytes:
    block = "output_text" if role == "assistant" else "input_text"
    return _rec(
        "response_item",
        {"type": "message", "role": role, "content": [{"type": block, "text": text}]},
    )


def _size(lines: list[bytes]) -> int:
    return sum(len(line) + 1 for line in lines)


class HomeTestCase(unittest.TestCase):
    """A throwaway HOME for Claude and Codex transcripts."""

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
        self.enterContext(mock.patch.object(Path, "home", classmethod(lambda _cls: self.home)))

    def claude(self, records: list[dict[str, Any]], session_id: str = _CLAUDE_ID) -> Path:
        return jsonl(self.home, Path(".claude/projects/-w") / f"{session_id}.jsonl", records)

    @staticmethod
    def load(source: str, session_id: str, budget: int | None) -> LocalSessionImport:
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            return load_local_session(source, session_id)  # type: ignore[arg-type]


class ReadBudgetTest(HomeTestCase):
    def test_a_transcript_as_large_as_the_budget_reads_whole(self) -> None:
        # One byte less and the read stops before the last line: what was read is kept,
        # and the notice says the rest was left out. A last line still being written is
        # the line the budget stops before, not a read error.
        claude_records = [_claude_prompt("c0"), _claude_answer("c1"), _claude_prompt("c2")]
        unfinished = self.claude(claude_records, "c-unfinished")
        with unfinished.open("ab") as handle:
            handle.write(b'{"type":"assistant","message":{"role":"assis')
        cases = {
            "claude": (_CLAUDE_ID, self.claude(claude_records), 1, None),
            "claude-unfinished": ("c-unfinished", unfinished, 0, None),
            "codex": (
                _CODEX_ID,
                codex(self.home, _CODEX_ID, _codex_lines(_CODEX_ID, 2)),
                1,
                "/repo",
            ),
        }
        for case, (session_id, path, unread_texts, workspace) in cases.items():
            source = case.partition("-")[0]
            with self.subTest(case=case):
                size = path.stat().st_size
                whole = self.load(source, session_id, None)
                assert self.load(source, session_id, size) == whole
                short = self.load(source, session_id, size - 1)
                assert (short.trimmed_item_count, short.later_history_omitted) == (0, True)
                texts = _texts(whole)
                assert _texts(short) == texts[: len(texts) - unread_texts]
                assert short.title == whole.title
                assert short.workspace == whole.workspace == workspace
                assert_importable(short)
                kept = len(short.items) - 1
                notice = short.items[-1].data
                assert isinstance(notice, ErrorData)
                assert notice.message == (
                    f"This session was too long to import in full, so only its first {kept:,} "
                    f"{'item was' if kept == 1 else 'items were'} imported; later history was "
                    "left out."
                )

    def test_a_budget_under_the_compaction_threshold_still_starts_at_the_summary(self) -> None:
        # The compaction threshold stays at its production size, far above this transcript
        # and its budget: the budgeted read still starts at the last summary.
        turns = [
            record
            for n in range(40)
            for record in (_claude_prompt(f"turn {n}"), _claude_answer(f"answer {n}"))
        ]
        summary = {
            "type": "user",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "final summary"},
        }
        path = self.claude([*turns, summary, _claude_prompt("after the summary")])
        assert path.stat().st_size < local_module._IMPORT_COMPACT_TRIM_BYTES
        session = self.load("claude", _CLAUDE_ID, 1024)
        assert _texts(session) == ["final summary", "after the summary"]
        assert session.trimmed is True

    def test_an_omp_transcript_over_budget_finds_the_header_past_the_title(self) -> None:
        # An omp transcript leads with a ``title`` record, not the ``session`` header.
        # Over the read budget the header read must scan past the title (and any other
        # leading records) for the session header, or the import reports a mismatch.
        session_id = "019f8648-2797-7170-bf73-837f2655c472"
        records = [
            {"type": "title", "title": "omp budgeted"},
            {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
            {
                "type": "message",
                "id": "u1",
                "parentId": None,
                "message": {"role": "user", "content": "hello"},
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]},
            },
        ]
        path = jsonl(
            self.home, Path(".omp/agent/sessions/-repo") / f"stamp_{session_id}.jsonl", records
        )
        size = path.stat().st_size
        # A budget that ends mid-transcript still reads the header (past the title) and
        # the tail history; it must not raise a mismatched-metadata error.
        session = self.load("omp", session_id, size - 1)
        assert session.source == "omp"
        assert session.native_title == "omp budgeted"
        assert session.workspace == "/repo"
        assert _texts(session)[-1] == "hi"

    def test_an_omp_transcript_as_large_as_the_budget_reads_whole(self) -> None:
        session_id = "019f8648-2797-7170-bf73-837f2655c473"
        records = [
            {"type": "title", "title": "omp whole"},
            {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"},
            {
                "type": "message",
                "id": "u1",
                "parentId": None,
                "message": {"role": "user", "content": "first"},
            },
            {
                "type": "message",
                "id": "a1",
                "parentId": "u1",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "last"}]},
            },
        ]
        path = jsonl(
            self.home, Path(".omp/agent/sessions/-repo") / f"stamp_{session_id}.jsonl", records
        )
        size = path.stat().st_size
        whole = self.load("omp", session_id, None)
        assert self.load("omp", session_id, size) == whole
        assert _texts(whole) == ["first", "last"]


class UnreadableTest(HomeTestCase):
    def test_a_budget_used_up_before_any_history_is_a_read_error_not_empty(self) -> None:
        # Records that hold no history still count toward the budget. When they use it up,
        # the history after them is never read: the session can't be read, but it isn't empty.
        claude_prefix = [
            *({"type": "system", "subtype": "info", "content": "x" * 40} for _ in range(20)),
            *({**_claude_prompt("side"), "isSidechain": True} for _ in range(20)),
        ]
        self.claude([*claude_prefix, _claude_prompt("real prompt")])
        hidden = [
            _codex_lines(_CODEX_ID, 0)[0],
            _codex_message("developer", "<permissions instructions>x</permissions instructions>"),
            _codex_message("user", "# AGENTS.md instructions for /repo\n\n" + "be brief. " * 50),
            _codex_message("user", "<environment_context>\n</environment_context>"),
        ]
        codex(self.home, _CODEX_ID, [*hidden, _codex_message("user", "real prompt")])
        cases = {
            "claude": (_CLAUDE_ID, _size([json.dumps(r).encode() for r in claude_prefix])),
            "codex": (_CODEX_ID, _size(hidden)),
        }
        for source, (session_id, prefix_bytes) in cases.items():
            with self.subTest(source=source):
                assert _texts(self.load(source, session_id, None))
                with self.assertRaises(SessionReadBudgetError):
                    self.load(source, session_id, prefix_bytes)


if __name__ == "__main__":
    unittest.main()
