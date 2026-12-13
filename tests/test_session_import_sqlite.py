"""Importing on a host whose Python lacks SQLite still works where it can.

The host imports ``sqlite3`` lazily and drops only the Codex title fallback, and one
harness with a broken listing does not hide the others.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from omnigent.session_import import local as local_import
from omnigent.session_import.errors import (
    MISSING_SQLITE_FIX_COMMANDS,
    MISSING_SQLITE_MESSAGE,
    mentions_missing_sqlite,
)

_LEGACY_ERROR = "No module named '_sqlite3'"


class MissingSqliteTest(unittest.TestCase):
    def test_message_is_actionable_and_short(self) -> None:
        assert len(MISSING_SQLITE_MESSAGE) < 450
        assert "_sqlite3" in MISSING_SQLITE_MESSAGE
        assert "update Omnigent on that machine" in MISSING_SQLITE_MESSAGE
        labels = [fix["label"] for fix in MISSING_SQLITE_FIX_COMMANDS]
        assert labels[0].startswith("macOS") and labels[1] == "Linux"
        # Each command is pasteable as-is: no label or prose inside it.
        for fix in MISSING_SQLITE_FIX_COMMANDS:
            assert ":" not in fix["command"] and "(" not in fix["command"]
        assert MISSING_SQLITE_FIX_COMMANDS[0]["command"] == (
            "brew install sqlite && pyenv install --force 3.12"
        )

    def test_detects_both_legacy_spellings(self) -> None:
        assert mentions_missing_sqlite("ModuleNotFoundError: No module named '_sqlite3'")
        assert mentions_missing_sqlite("No module named 'sqlite3'")
        assert not mentions_missing_sqlite("No module named 'yaml'")
        assert not mentions_missing_sqlite(None)

    # ── new host: no SQLite needed ───────────────────────────────────────────
    def test_host_import_modules_load_without_sqlite(self) -> None:
        # A fresh interpreter, because this process already has sqlite3 loaded.
        with tempfile.TemporaryDirectory() as home:
            Path(home, "state_5.sqlite").write_text("not a db")
            script = textwrap.dedent(
                f"""
                import sys
                sys.modules["_sqlite3"] = None
                sys.modules["sqlite3"] = None
                from pathlib import Path
                import omnigent.host.connect  # the host daemon's import path
                from omnigent.session_import import local
                assert local._codex_native_title(Path({home!r}), "thread-1") is None
                print("ok")
                """
            )
            result = subprocess.run(
                [sys.executable, "-c", script],
                capture_output=True,
                text=True,
                timeout=120,
                env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)},
            )
        assert result.returncode == 0, result.stderr[-4000:]
        assert result.stdout.strip().endswith("ok")

    def test_codex_title_falls_back_when_sqlite_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            Path(home, "state_5.sqlite").write_text("")
            with mock.patch.dict(sys.modules, {"sqlite3": None}):
                assert local_import._codex_native_title(Path(home), "thread-1") is None

    def test_one_broken_harness_does_not_hide_the_others(self) -> None:
        def _recent(source: str, *, limit: int) -> list[tuple[str, float]]:
            if source == "codex":
                raise ModuleNotFoundError(_LEGACY_ERROR)
            if source == "claude":
                return [("c1", 2.0), ("c2", 1.0)]
            return []

        with mock.patch.object(local_import, "_recent_local_sessions_with_recency", _recent):
            with self.assertLogs(local_import.__name__, level="WARNING"):
                listed = local_import.list_recent_sessions_across_harnesses(limit=5)
        assert listed == [("claude", "c1"), ("claude", "c2")]


if __name__ == "__main__":
    unittest.main()
