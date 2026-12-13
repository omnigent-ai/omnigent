"""``omnigent import`` names a local read fault in one classified message.

The batch keeps its summary, and no traceback or raw exception text is printed.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.session_import import local as local_module
from omnigent.session_import.local import OMNIGENT_SESSION_ID_HINT

_BASE = "http://localhost:6767"


_CODEX_IDS = [f"0199a5c0-0000-7abc-8def-00000000000{n}" for n in range(1, 7)]


def _rec(kind: str, payload: dict[str, Any]) -> bytes:
    return json.dumps(
        {"timestamp": "2026-10-03T00:00:00.000Z", "type": kind, "payload": payload}
    ).encode()


def _codex_lines(session_id: str, prompts: int = 1) -> list[bytes]:
    lines = [_rec("session_meta", {"id": session_id, "cwd": "/repo", "source": "cli"})]
    for n in range(prompts):
        lines.append(
            _rec(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": f"p{n}"}],
                },
            )
        )
        lines.append(
            _rec(
                "response_item",
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": f"a{n}"}],
                },
            )
        )
    return lines


class HomeTestCase(unittest.TestCase):
    """A throwaway HOME for every harness's transcripts."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = {
            "HOME": str(self.home),
            "CLAUDE_CONFIG_DIR": "",
            "CODEX_HOME": str(self.home / ".codex"),
            "QWEN_HOME": str(self.home / ".qwen"),
            "PI_CODING_AGENT_DIR": str(self.home / ".pi" / "agent"),
            "KIMI_CODE_HOME": str(self.home / ".kimi-code"),
        }
        self.enterContext(mock.patch.dict(os.environ, env))
        os.environ.pop("CLAUDE_CONFIG_DIR")
        self.enterContext(mock.patch.object(Path, "home", classmethod(lambda _cls: self.home)))
        self.enterContext(
            mock.patch.object(local_module, "bridge_root", return_value=self.home / "codex-native")
        )

    def codex(self, session_id: str, lines: list[bytes], *, mtime: float = 1_000) -> Path:
        path = (
            self.home
            / ".codex"
            / "sessions"
            / "2026"
            / "10"
            / "03"
            / f"rollout-2026-10-03T00-00-00-{session_id}.jsonl"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\n".join(lines) + b"\n")
        os.utime(path, (mtime, mtime))
        return path

    def jsonl(
        self, path: Path, records: list[dict[str, Any]], *, raw: Sequence[bytes] = ()
    ) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        body = b"".join(json.dumps(r).encode() + b"\n" for r in records)
        path.write_bytes(body + b"".join(line + b"\n" for line in raw))
        return path

    def qwen(self, session_id: str, turns: int, *, raw: Sequence[bytes] = ()) -> Path:
        records: list[dict[str, Any]] = []
        parent = None
        for n in range(turns):
            for role, kind in (("user", "user"), ("model", "assistant")):
                uid = f"{kind}-{n}"
                records.append(
                    {
                        "type": kind,
                        "uuid": uid,
                        "parentUuid": parent,
                        "cwd": "/w",
                        "message": {"role": role, "parts": [{"text": f"{kind} {n}"}]},
                    }
                )
                parent = uid
        return self.jsonl(
            self.home / ".qwen" / "projects" / "p" / "chats" / f"{session_id}.jsonl",
            records,
            raw=raw,
        )

    def pi(self, session_id: str, turns: int, *, extra: Sequence[dict[str, Any]] = ()) -> Path:
        records: list[dict[str, Any]] = [
            {"type": "session", "version": 3, "id": session_id, "cwd": "/w"}
        ]
        parent = None
        for n in range(turns):
            eid = f"e{n}"
            records.append(
                {
                    "type": "message",
                    "id": eid,
                    "parentId": parent,
                    "message": {"role": "user", "content": [{"type": "text", "text": f"pi {n}"}]},
                }
            )
            parent = eid
        for record in extra:
            records.append({**record, "parentId": parent})
            parent = record["id"]
        return self.jsonl(
            self.home / ".pi" / "agent" / "sessions" / "p" / f"{session_id}.jsonl", records
        )

    def kiro(self, session_id: str, turns: int) -> Path:
        root = self.home / ".kiro" / "sessions" / "cli"
        root.mkdir(parents=True, exist_ok=True)
        (root / f"{session_id}.json").write_text(json.dumps({"cwd": "/w"}))
        records = [
            {
                "kind": "Prompt",
                "data": {
                    "message_id": f"m{n}",
                    "content": [{"kind": "text", "data": f"kiro {n}"}],
                },
            }
            for n in range(turns)
        ]
        return self.jsonl(root / f"{session_id}.jsonl", records)

    def kimi(self, session_id: str, turns: int) -> Path:
        path = (
            self.home
            / ".kimi-code"
            / "sessions"
            / "ws"
            / session_id
            / "agents"
            / "main"
            / "wire.jsonl"
        )
        records = [
            {"type": "turn.prompt", "input": [{"type": "text", "text": f"kimi {n}"}]}
            for n in range(turns)
        ]
        return self.jsonl(path, records)


class CliReadFaultTest(HomeTestCase):
    """A4 + P7: classified CLI messages, no crash reports or raw exception text."""

    def _run(self, args: list[str]) -> Any:
        def _post(url: str, *, json: dict[str, Any], **_kwargs: Any) -> httpx.Response:
            body = {"session_id": "conv_1", "status": "imported", "item_count": len(json["items"])}
            return httpx.Response(201, json=body, request=httpx.Request("POST", url))

        self.enterContext(mock.patch("omnigent.cli._resolve_attach_server", return_value=_BASE))
        self.enterContext(mock.patch("httpx.post", side_effect=_post))
        return CliRunner().invoke(
            cli,
            ["import", *args],
            env={"HOME": str(self.home), "OMNIGENT_CONFIG_HOME": str(self.home / ".omnigent")},
        )

    def _assert_clean_exit(self, result: Any) -> None:
        assert result.exit_code == 1, result.output
        # A ClickException exit, not an escaped exception.
        assert isinstance(result.exception, SystemExit), result.exception
        assert "Traceback" not in result.output

    def test_single_session_load_fault_is_a_classified_error(self) -> None:
        sid = _CODEX_IDS[0]
        with mock.patch.object(
            local_module, "load_codex_session", side_effect=RuntimeError("/secret/path boom")
        ):
            result = self._run(["--harness", "codex", "--session", sid])
        self._assert_clean_exit(result)
        assert (
            f"Couldn't read Codex session {sid}: its transcript couldn't be parsed (RuntimeError)."
            in result.output
        )
        assert "/secret/path" not in result.output

    def test_single_session_decode_fault_names_utf8(self) -> None:
        sid = _CODEX_IDS[0]
        fault = UnicodeDecodeError("utf-8", b"\xe9", 0, 1, "invalid continuation byte")
        with mock.patch.object(local_module, "load_codex_session", side_effect=fault):
            result = self._run(["--harness", "codex", "--session", sid])
        self._assert_clean_exit(result)
        assert (
            f"Couldn't read Codex session {sid}: its transcript isn't valid UTF-8."
            in result.output
        )

    def test_batch_keeps_its_summary_when_one_session_faults(self) -> None:
        good, bad = _CODEX_IDS[0], _CODEX_IDS[1]
        self.codex(good, _codex_lines(good), mtime=1)
        self.codex(bad, _codex_lines(bad), mtime=2)
        real = local_module.load_codex_session

        def _load(session_id: str, **kwargs: Any) -> Any:
            if session_id == bad:
                raise KeyError("payload")
            return real(session_id, **kwargs)

        with mock.patch.object(local_module, "load_codex_session", side_effect=_load):
            result = self._run(["--harness", "codex", "--last", "5"])
        self._assert_clean_exit(result)
        assert (
            f"Failed {bad}: Couldn't read Codex session {bad}: "
            f"its transcript couldn't be parsed (KeyError)." in result.output
        )
        assert "Imported: 1\n" in result.output
        assert "Failed: 1\n" in result.output

    def test_listing_fault_is_a_classified_error(self) -> None:
        with mock.patch.object(
            local_module, "_recent_local_sessions_with_recency", side_effect=RuntimeError("x")
        ):
            result = self._run(["--harness", "codex", "--last", "5"])
        self._assert_clean_exit(result)
        assert "Couldn't list local Codex sessions (RuntimeError)." in result.output

    def test_all_harnesses_warns_about_a_skipped_harness(self) -> None:
        sid = _CODEX_IDS[0]
        self.codex(sid, _codex_lines(sid))
        real = local_module._recent_local_sessions_with_recency

        def _listing(source: str, *, limit: int) -> list[tuple[str, float]]:
            if source == "qwen":
                raise RuntimeError("broken")
            return real(source, limit=limit)  # type: ignore[arg-type]

        with mock.patch.object(local_module, "_recent_local_sessions_with_recency", _listing):
            result = self._run(["--harness", "all", "--last", "5"])
        assert result.exit_code == 0, result.output
        assert (
            "Warning: couldn't list local Qwen Code sessions (RuntimeError); they were skipped."
            in result.output
        )
        assert "Imported: 1\n" in result.output

    def test_omnigent_session_id_gets_a_hint(self) -> None:
        for omnigent_id in ("0123456789abcdef0123456789abcdef", "105014255685"):
            with self.subTest(omnigent_id=omnigent_id):
                result = self._run(["--harness", "codex", "--session", omnigent_id])
                self._assert_clean_exit(result)
                assert (
                    f"Codex session {omnigent_id!r} was not found. {OMNIGENT_SESSION_ID_HINT}"
                    in result.output
                )
        assert OMNIGENT_SESSION_ID_HINT == (
            "That looks like an Omnigent session id; import takes the harness's own session id."
        )

    def test_harness_session_id_gets_no_hint(self) -> None:
        result = self._run(["--harness", "codex", "--session", _CODEX_IDS[0]])
        self._assert_clean_exit(result)
        assert "was not found" in result.output
        assert "Omnigent session id" not in result.output
