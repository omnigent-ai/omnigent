"""Empty-history detection holds for a Codex compaction summary."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from omnigent.harnesses.codex_native import bridge as codex_bridge
from omnigent.session_import.local import load_local_session

_CONTEXT_ONLY = "0199a5c0-0000-7abc-8def-000000000003"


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


class LoaderEmptyTest(HomeTestCase):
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
