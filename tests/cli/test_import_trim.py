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
from tests.test_session_import_trim import write_codex_rollout_ending_at_the_cap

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
        posts: list[dict[str, Any]] = []

        def _post(url: str, *, json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            posts.append(json)
            body = {
                "session_id": "conv_new",
                "status": "imported",
                "item_count": len(json["items"]),
            }
            return httpx.Response(201, json=body, request=httpx.Request("POST", url))

        self.enterContext(mock.patch("httpx.post", side_effect=_post))
        result = _import_from(self.home, "--harness", "claude", "--session", _CLAUDE_ID)
        assert result.exit_code == 0, result.output
        (payload,) = posts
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
        post = self.enterContext(mock.patch("httpx.post"))
        # Only a batch import offers a retry.
        result = _import_from(self.home, "--harness", "claude", "--last", "1")
        assert result.exit_code == 1, result.output
        assert (
            f"Failed {_CLAUDE_ID}: Couldn't read Claude Code session {_CLAUDE_ID}: its history "
            "starts past how much of a transcript this import reads." in result.output
        )
        assert "Run the same command again" not in result.output
        post.assert_not_called()

    def test_a_read_from_the_end_says_earlier_history_was_left_out(self) -> None:
        # A Pi transcript past the budget is read from its end, where its branch ends.
        write_pi_transcript(self.home, _PI_ID, [("prompt", f"p{n}") for n in range(30)])
        path = self.home / ".pi" / "agent" / "sessions" / "project" / f"{_PI_ID}.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        budget = sum(len(line) for line in lines[-5:])
        self.enterContext(mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget))
        posts: list[dict[str, Any]] = []

        def _post(url: str, *, json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            posts.append(json)
            body = {
                "session_id": "conv_new",
                "status": "imported",
                "item_count": len(json["items"]),
            }
            return httpx.Response(201, json=body, request=httpx.Request("POST", url))

        self.enterContext(mock.patch("httpx.post", side_effect=_post))
        result = _import_from(self.home, "--harness", "pi", "--session", _PI_ID)
        assert result.exit_code == 0, result.output
        (payload,) = posts
        assert payload["items"][0]["data"]["title"] == "Earlier history not imported"
        assert [item["data"]["content"][0]["text"] for item in payload["items"][1:]] == [
            f"p{n}" for n in range(25, 30)
        ]
        assert (
            "Imported 6 item(s) (earlier history left out: too long to import in full) into"
            in result.output
        )


def _import_from(home: Path, *args: str) -> Any:
    """Run ``omnigent import`` against ``_BASE`` with every harness's sessions under ``home``."""
    return CliRunner().invoke(
        cli,
        ["import", "--server", _BASE, *args],
        env={
            "HOME": str(home),
            "OMNIGENT_CONFIG_HOME": str(home / ".omnigent"),
            "PI_CODING_AGENT_DIR": str(home / ".pi" / "agent"),
        },
    )


def write_pi_transcript(home: Path, session_id: str, entries: list[tuple[str, str]]) -> None:
    """A Pi session whose branch holds ``entries``: prompts and compactions, as ``(kind, text)``.

    A compaction keeps the transcript from its first entry, so its item carries every
    prompt before it, as Pi's own resume does.
    """
    records: list[dict[str, Any]] = [
        {"type": "session", "version": 3, "id": session_id, "cwd": "/repo"}
    ]
    parent: str | None = None
    for n, (kind, text) in enumerate(entries):
        entry_id = f"e{n}"
        if kind == "compaction":
            record: dict[str, Any] = {
                "type": "compaction",
                "id": entry_id,
                "parentId": parent,
                "summary": text,
                "firstKeptEntryId": "e0",
            }
        else:
            record = {
                "type": "message",
                "id": entry_id,
                "parentId": parent,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            }
        records.append(record)
        parent = entry_id
    path = home / ".pi" / "agent" / "sessions" / "project" / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(record) for record in records) + "\n", encoding="utf-8")


_PI_ID = "pi-resend-session"
_CODEX_ID = "0199a5c0-1234-7abc-8def-0123456789ab"


class CliResendTest(LoaderTrimTestCase):
    """A request the server refuses as too large is re-sent from the last compaction.

    The first request is refused here whatever it holds, as a proxy's size cap would
    refuse it. The cap is 10 items, so a compaction the cap cut off is the case the
    resend must find in the full history.
    """

    def _import_refusing_the_first_request(
        self, harness: str = "pi", session_id: str = _PI_ID
    ) -> tuple[list[dict[str, Any]], Any]:
        posts: list[dict[str, Any]] = []

        def _post(url: str, *, json: dict[str, Any], **kwargs: Any) -> httpx.Response:
            posts.append(json)
            request = httpx.Request("POST", url)
            if len(posts) == 1:
                return httpx.Response(413, text="request too large", request=request)
            body = {
                "session_id": "conv_new",
                "status": "imported",
                "item_count": len(json["items"]),
            }
            return httpx.Response(201, json=body, request=request)

        self.enterContext(mock.patch("httpx.post", side_effect=_post))
        result = _import_from(self.home, "--harness", harness, "--session", session_id)
        assert result.exit_code == 0, result.output
        return posts, result

    def test_resend_from_a_compaction_the_cap_cut_off_sends_it(self) -> None:
        # An older compaction is item 3, inside the first request; the latest is item 9,
        # cut off, then three prompts. The resend starts at the latest one.
        entries = [("prompt", f"p{n}") for n in range(3)]
        entries += [("compaction", "older work")]
        entries += [("prompt", f"p{n}") for n in range(3, 8)]
        entries += [("compaction", "earlier work"), ("prompt", "p9"), ("prompt", "p10")]
        entries += [("prompt", "p11")]
        write_pi_transcript(self.home, _PI_ID, entries)
        posts, result = self._import_refusing_the_first_request()
        assert len(posts) == 2
        assert "compaction" in [item["type"] for item in posts[0]["items"]]
        resent = posts[1]["items"]
        assert [item["type"] for item in resent] == ["compaction", "message", "message", "message"]
        assert resent[0]["data"]["summary"] == "earlier work"
        assert "Imported 4 item(s) into" in result.output
        assert "left out" not in result.output
        assert "history from the last compaction onward" in result.output

    def test_resend_counts_what_it_left_out_of_the_suffix(self) -> None:
        # The compaction is item 10, so the suffix (26 items) is over the cap by 16 items.
        entries = [("prompt", f"p{n}") for n in range(10)]
        entries += [("compaction", "earlier work")]
        entries += [("prompt", f"q{n}") for n in range(25)]
        write_pi_transcript(self.home, _PI_ID, entries)
        posts, result = self._import_refusing_the_first_request()
        resent = posts[1]["items"]
        assert len(resent) == 10
        assert resent[0]["type"] == "compaction"
        assert resent[-1]["type"] == "error"
        assert "the 17 later items were left out" in resent[-1]["data"]["message"]
        assert (
            "Imported 10 item(s) (later 17 left out: too long to import in full) into"
            in result.output
        )

    def test_a_compaction_still_inside_the_cap_resends_as_before(self) -> None:
        # The compaction is item 8, inside the cap, so the resend is the capped history's
        # suffix from it, as it always was.
        entries = [("prompt", f"p{n}") for n in range(8)]
        entries += [("compaction", "earlier work")]
        entries += [("prompt", f"q{n}") for n in range(5)]
        write_pi_transcript(self.home, _PI_ID, entries)
        posts, result = self._import_refusing_the_first_request()
        resent = posts[1]["items"]
        assert [item["type"] for item in resent] == ["compaction", "error"]
        assert (
            "Imported 2 item(s) (later 5 left out: too long to import in full) into"
            in result.output
        )

    def test_budget_notice_preserves_latest_compaction_for_resend(self) -> None:
        # The budgeted read holds exactly the cap and ends on its latest compaction, which
        # the budget notice displaces from the first request; the resend still starts there.
        budget = write_codex_rollout_ending_at_the_cap(self.home, _CODEX_ID, cap=self.cap)
        self.enterContext(mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget))
        posts, result = self._import_refusing_the_first_request("codex", _CODEX_ID)
        first, resent = posts[0]["items"], posts[1]["items"]
        assert len(first) == self.cap and first[-1]["type"] == "error"
        assert [item["type"] for item in resent] == ["compaction", "error"]
        assert resent[-1]["data"]["message"].endswith("later history was left out.")
        assert (
            "Imported 2 item(s) (later history left out: too long to import in full) into"
            in result.output
        )

    def test_a_resend_of_a_read_from_the_end_reports_what_it_left_out(self) -> None:
        # The window holds 20 items, over the cap of 10, so the first request keeps its
        # last 9. Refused, it is re-sent from the window's compaction, which that cut left
        # out: the resend leaves 6 later items out, and the CLI says so.
        entries = [("prompt", f"p{n}") for n in range(30)]
        entries += [("compaction", "window summary")]
        entries += [("prompt", f"q{n}") for n in range(14)]
        write_pi_transcript(self.home, _PI_ID, entries)
        path = self.home / ".pi" / "agent" / "sessions" / "project" / f"{_PI_ID}.jsonl"
        budget = sum(len(line) for line in path.read_bytes().splitlines(keepends=True)[-20:])
        self.enterContext(mock.patch.object(local_module, "IMPORT_READ_BUDGET_BYTES", budget))
        posts, result = self._import_refusing_the_first_request()
        assert posts[0]["items"][0]["data"]["title"] == "Earlier history not imported"
        resent = posts[1]["items"]
        assert resent[0]["type"] == "compaction" and len(resent) == self.cap
        assert resent[-1]["data"]["message"].endswith("the 6 later items were left out.")
        assert (
            "Imported 10 item(s) (later 6 left out: too long to import in full) into"
            in result.output
        )
        assert "earlier history" not in result.output


if __name__ == "__main__":
    unittest.main()
