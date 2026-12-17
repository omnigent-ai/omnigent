"""``omnigent import --harness all`` warns about a harness it couldn't list.

The other harnesses' sessions still import.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
from click.testing import CliRunner

from omnigent.cli import cli
from omnigent.session_import import local as local_module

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


class CliReadFaultTest(HomeTestCase):
    """What ``omnigent import`` says when one harness can't be listed."""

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
            "Warning: couldn't list local qwen sessions (RuntimeError); they were skipped."
            in result.output
        )
        assert "Imported: 1\n" in result.output
