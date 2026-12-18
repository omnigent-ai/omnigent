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
    kimi,
    kiro,
)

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
    """A throwaway HOME for Claude, Codex, Kiro and Kimi transcripts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "CODEX_HOME": str(self.home / ".codex"),
            "KIMI_CODE_HOME": str(self.home / ".kimi-code"),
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
            "claude": (_CLAUDE_ID, self.claude(claude_records), 1),
            "claude-unfinished": ("c-unfinished", unfinished, 0),
            "codex": (_CODEX_ID, codex(self.home, _CODEX_ID, _codex_lines(_CODEX_ID, 2)), 1),
            "kiro": ("k1", kiro(self.home, "k1", 3), 1),
            "kimi": ("session_1", kimi(self.home, "session_1", 3), 1),
        }
        for case, (session_id, path, unread_texts) in cases.items():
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
                kept = len(short.items) - 1
                notice = short.items[-1].data
                assert isinstance(notice, ErrorData)
                assert notice.message == (
                    f"This session was too long to import in full, so only its first {kept:,} "
                    f"{'item was' if kept == 1 else 'items were'} imported; later history was "
                    "left out."
                )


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
        kiro_path = kiro(self.home, "k1", 1)
        kiro_rest = kiro_path.read_bytes()
        kiro_prefix = [json.dumps({"kind": "ToolResults", "data": {}}).encode()] * 20
        kiro_path.write_bytes(b"".join(line + b"\n" for line in kiro_prefix) + kiro_rest)
        kimi_prefix = [{"type": "llm.request", "model": "kimi-k2"}] * 20
        kimi_path = kimi(self.home, "session_1", 1)
        kimi_rest = kimi_path.read_bytes()
        kimi_path.write_bytes(
            b"".join(json.dumps(row).encode() + b"\n" for row in kimi_prefix) + kimi_rest
        )
        cases = {
            "claude": (_CLAUDE_ID, _size([json.dumps(r).encode() for r in claude_prefix])),
            "codex": (_CODEX_ID, _size(hidden)),
            "kiro": ("k1", _size(kiro_prefix)),
            "kimi": ("session_1", _size([json.dumps(row).encode() for row in kimi_prefix])),
        }
        for source, (session_id, prefix_bytes) in cases.items():
            with self.subTest(source=source):
                assert _texts(self.load(source, session_id, None))
                with self.assertRaises(SessionReadBudgetError):
                    self.load(source, session_id, prefix_bytes)


if __name__ == "__main__":
    unittest.main()
