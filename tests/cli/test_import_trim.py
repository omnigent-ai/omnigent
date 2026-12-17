"""``omnigent import`` posts a trimmed history and says how much was left out.

The CLI sends the first items with a notice item at the end, and reports the cut.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import uuid
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.server.routes import imports as imports_module
from omnigent.session_import import local as local_module
from omnigent.session_import.local import IMPORT_TRIMMED_NOTICE_CODE

_CLAUDE_ID = "a1b2c3d4-1234-5678-9abc-def012345670"


_BASE = "http://localhost:6767"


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


class CliTrimTest(LoaderTrimTestCase):
    def _import(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]], Any]:
        posts: list[dict[str, Any]] = []
        calls: list[dict[str, Any]] = []

        def _post(url: str, *, json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            posts.append(json)
            calls.append(kwargs)
            body = {
                "session_id": "conv_new",
                "status": "imported",
                "item_count": len(json["items"]),
            }
            return httpx.Response(201, json=body, request=httpx.Request("POST", url))

        self.enterContext(mock.patch("omnigent.cli._resolve_attach_server", return_value=_BASE))
        self.enterContext(mock.patch("httpx.post", side_effect=_post))
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--session", _CLAUDE_ID],
            env={"HOME": str(self.home), "OMNIGENT_CONFIG_HOME": str(self.home / ".omnigent")},
        )
        assert result.exit_code == 0, result.output
        return posts, calls, result

    def test_cli_imports_the_trimmed_history_and_says_so(self) -> None:
        write_claude_transcript(self.home, _CLAUDE_ID, turns=10)
        (payload,), _calls, result = self._import()
        assert len(payload["items"]) == 10
        assert payload["items"][-1]["type"] == "error"
        assert payload["items"][-1]["data"]["code"] == IMPORT_TRIMMED_NOTICE_CODE
        # The first prompt is kept, so the server derives the title as usual.
        assert payload["title"] is None
        # Every item survives the server's own validation.
        imports_module.ImportSessionRequest.model_validate(payload)
        assert (
            "Imported 10 item(s) (later 31 left out: too long to import in full) into"
            in result.output
        )

    def test_untrimmed_cli_payload_keeps_its_title_unset(self) -> None:
        write_claude_transcript(self.home, _CLAUDE_ID, turns=2)
        (payload,), _calls, result = self._import()
        assert payload["title"] is None
        assert "Imported 8 item(s) into" in result.output
        assert "left out" not in result.output

    def test_budgeted_read_says_later_history(self) -> None:
        path = write_claude_transcript(self.home, _CLAUDE_ID, turns=40)
        self.enterContext(
            mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", path.stat().st_size // 4)
        )
        self.enterContext(mock.patch.object(local_module, "IMPORT_MAX_ITEMS", 1000))
        (payload,), _calls, result = self._import()
        assert payload["items"][-1]["data"]["message"].endswith("later history was left out.")
        imports_module.ImportSessionRequest.model_validate(payload)
        count = len(payload["items"])
        assert (
            f"Imported {count} item(s) (later history left out: too long to import in full) into"
            in result.output
        )

    def test_a_budget_used_up_before_any_history_fails_without_a_retry_hint(self) -> None:
        # Metadata fills the budget, so the prompt after it is never read; a retry reads
        # the same bytes.
        metadata = [{"type": "system", "subtype": "info", "content": "x" * 40}] * 20
        lines = [json.dumps(_claude_record(r, _CLAUDE_ID, n)) for n, r in enumerate(metadata)]
        path = self.home / ".claude" / "projects" / "-repo" / f"{_CLAUDE_ID}.jsonl"
        path.parent.mkdir(parents=True)
        prompt = {"type": "user", "message": {"role": "user", "content": "real prompt"}}
        path.write_text("\n".join([*lines, json.dumps(prompt)]) + "\n", encoding="utf-8")
        budget = sum(len(line) + 1 for line in lines)
        self.enterContext(mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget))
        self.enterContext(mock.patch("omnigent.cli._resolve_attach_server", return_value=_BASE))
        post = self.enterContext(mock.patch("httpx.post"))
        # Only a batch import offers a retry.
        result = CliRunner().invoke(
            cli,
            ["import", "--harness", "claude", "--last", "1"],
            env={"HOME": str(self.home), "OMNIGENT_CONFIG_HOME": str(self.home / ".omnigent")},
        )
        assert result.exit_code == 1, result.output
        assert (
            f"Failed {_CLAUDE_ID}: Couldn't read Claude Code session {_CLAUDE_ID}: its transcript "
            "couldn't be read from disk (SessionReadBudgetError)." in result.output
        )
        assert "Run the same command again" not in result.output
        post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
