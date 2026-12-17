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

    def claude(self, records: list[dict[str, Any]]) -> Path:
        return jsonl(self.home, Path(".claude/projects/-w") / f"{_CLAUDE_ID}.jsonl", records)

    @staticmethod
    def load(source: str, session_id: str, budget: int | None) -> LocalSessionImport:
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget):
            return load_local_session(source, session_id)  # type: ignore[arg-type]


class ReadBudgetTest(HomeTestCase):
    """Kiro and Kimi stop at the read budget with the notice."""

    def _assert_budgeted(self, source: str, session_id: str, path: Path, prefix: str) -> None:
        session = self.load(source, session_id, path.stat().st_size // 4)
        assert session.later_history_omitted is True
        notice = session.items[-1].data
        assert isinstance(notice, ErrorData)
        assert notice.message.endswith("later history was left out.")
        texts = _texts(session)
        assert texts[0] == f"{prefix} 0"
        # Roughly a quarter of the file, never all of it.
        assert 0 < len(texts) < 100
        assert len(_texts(self.load(source, session_id, None))) >= 100

    def test_kiro(self) -> None:
        self._assert_budgeted("kiro", "k1", kiro(self.home, "k1", 200), "kiro")

    def test_kimi(self) -> None:
        self._assert_budgeted("kimi", "session_1", kimi(self.home, "session_1", 200), "kimi")

    def test_budget_stop_keeps_room_for_the_notice_under_the_item_cap(self) -> None:
        path = kiro(self.home, "k1", 50)
        with mock.patch.object(local_module, "IMPORT_MAX_ITEMS", 5):
            session = self.load("kiro", "k1", path.stat().st_size // 2)
        assert len(session.items) == 5
        notice = session.items[-1].data
        assert isinstance(notice, ErrorData)
        assert notice.message.endswith("later history was left out.")


class WithinBudgetTest(HomeTestCase):
    def test_a_transcript_as_large_as_the_budget_reads_whole(self) -> None:
        # One byte less and the read stops before the last line.
        cases = {
            "claude": (
                _CLAUDE_ID,
                self.claude([_claude_prompt("c0"), _claude_answer("c1"), _claude_prompt("c2")]),
            ),
            "codex": (_CODEX_ID, codex(self.home, _CODEX_ID, _codex_lines(_CODEX_ID, 2))),
            "kiro": ("k1", kiro(self.home, "k1", 3)),
            "kimi": ("session_1", kimi(self.home, "session_1", 3)),
        }
        for source, (session_id, path) in cases.items():
            with self.subTest(source=source):
                size = path.stat().st_size
                whole = self.load(source, session_id, None)
                assert self.load(source, session_id, size) == whole
                short = self.load(source, session_id, size - 1)
                assert short.later_history_omitted is True
                assert _texts(short) == _texts(whole)[:-1]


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
