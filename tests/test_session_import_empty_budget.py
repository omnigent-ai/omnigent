"""Empty-history detection holds for a budgeted read and for a compaction summary."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.entities import MessageData
from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.session_import import local as local_module
from omnigent.session_import.local import load_local_session
from omnigent.session_import.models import SessionImportEmptyError

_NORMAL = "0199a5c0-0000-7abc-8def-000000000001"


_EMPTY = "0199a5c0-0000-7abc-8def-000000000002"


_CONTEXT_ONLY = "0199a5c0-0000-7abc-8def-000000000003"


_SUBAGENT = "0199a5c0-0000-7abc-8def-000000000004"


_EXEC = "0199a5c0-0000-7abc-8def-000000000005"


def _rec(kind: str, payload: dict[str, Any]) -> str:
    return json.dumps({"timestamp": "2026-10-03T00:00:00.000Z", "type": kind, "payload": payload})


def _msg(role: str, text: str) -> str:
    block = "input_text" if role in ("user", "developer") else "output_text"
    return _rec(
        "response_item",
        {"type": "message", "role": role, "content": [{"type": block, "text": text}]},
    )


def _meta(session_id: str, source: object = "cli") -> str:
    return _rec(
        "session_meta",
        {"id": session_id, "cwd": "/repo", "originator": "codex_cli_rs", "source": source},
    )


def write_rollout(home: Path, session_id: str, lines: list[str], *, mtime: float) -> Path:
    path = (
        home
        / ".codex"
        / "sessions"
        / "2026"
        / "10"
        / "03"
        / f"rollout-2026-10-03T00-00-00-{session_id}.jsonl"
    )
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
            "user", "# AGENTS.md instructions for /repo\n\n<INSTRUCTIONS>be brief</INSTRUCTIONS>"
        ),
        _msg("user", "<environment_context>\n  <cwd>/repo</cwd>\n</environment_context>"),
        _rec("turn_context", {"turn_id": "t0", "cwd": "/repo"}),
        _rec("event_msg", {"type": "turn_aborted", "reason": "interrupted"}),
    ]


class HomeTestCase(unittest.TestCase):
    """A throwaway HOME for real Claude/Codex transcripts."""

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
        # Native bridge discovery uses a root cached before HOME is replaced.
        self.enterContext(
            mock.patch.object(codex_bridge, "_BRIDGE_ROOT", self.home / "codex-native")
        )

    def write_codex_fixture(self) -> None:
        """One real session, two empty ones, and two runs the picker never lists."""
        write_rollout(self.home, _EMPTY, meta_only_lines(_EMPTY), mtime=1_000)
        write_rollout(self.home, _NORMAL, normal_lines(_NORMAL), mtime=2_000)
        write_rollout(self.home, _CONTEXT_ONLY, context_only_lines(_CONTEXT_ONLY), mtime=3_000)
        subagent = {"subagent": {"thread_spawn": {"parent_thread_id": _NORMAL, "depth": 1}}}
        write_rollout(
            self.home,
            _SUBAGENT,
            [_meta(_SUBAGENT, subagent), _msg("user", "child task")],
            mtime=4_000,
        )
        write_rollout(
            self.home, _EXEC, [_meta(_EXEC, "exec"), _msg("user", "automation")], mtime=5_000
        )


class LoaderEmptyTest(HomeTestCase):
    def test_codex_budgeted_read_of_only_context_is_empty(self) -> None:
        path = write_rollout(
            self.home, _CONTEXT_ONLY, context_only_lines(_CONTEXT_ONLY), mtime=1_000
        )
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", path.stat().st_size - 1):
            with self.assertRaises(SessionImportEmptyError):
                load_local_session("codex", _CONTEXT_ONLY)

    def test_codex_budget_ending_before_a_real_prompt_is_not_empty(self) -> None:
        # The budget ends right after the hidden context, so the prompt is unread.
        hidden = [
            _meta(_CONTEXT_ONLY),
            _msg("user", "# AGENTS.md instructions for /repo\n\n" + "be brief. " * 500),
        ]
        write_rollout(
            self.home,
            _CONTEXT_ONLY,
            [*hidden, _msg("user", "real prompt"), _msg("assistant", "real answer")],
            mtime=1_000,
        )
        prefix_bytes = sum(len(line.encode()) + 1 for line in hidden)
        with mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", prefix_bytes):
            session = load_local_session("codex", _CONTEXT_ONLY)
        assert session.later_history_omitted is True
        texts = [
            block["text"]
            for item in session.items
            if isinstance(item.data, MessageData)
            for block in item.data.content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        assert "real prompt" not in texts

    def test_codex_compaction_baseline_counts_as_history(self) -> None:
        # A hidden compaction summary is the session's history, not injected context.
        summary = {
            "type": "message",
            "role": "user",
            "content": [
                {"type": "input_text", "text": "The following is the Codex agent history so far"}
            ],
        }
        lines = [
            *context_only_lines(_CONTEXT_ONLY),
            _rec("compacted", {"replacement_history": [summary]}),
        ]
        write_rollout(self.home, _CONTEXT_ONLY, lines, mtime=1_000)
        session = load_local_session("codex", _CONTEXT_ONLY)
        assert [item.response_id for item in session.items][-1] == "codex:compaction"
