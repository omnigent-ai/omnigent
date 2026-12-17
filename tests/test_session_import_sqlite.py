"""Importing on a host whose Python lacks SQLite still works where it can.

The host imports ``sqlite3`` lazily, so only the Codex thread-store lookup and
OpenCode's schema check go without it, and one harness with a broken listing
does not hide the others.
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

_LEGACY_ERROR = "No module named '_sqlite3'"


class MissingSqliteTest(unittest.TestCase):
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
                assert local._codex_thread_row(Path({home!r}), "thread-1") is None
                assert local._opencode_store_is_v1(Path({home!r}, "state_5.sqlite")) is False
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
        assert listed.skipped_harnesses == (("codex", "ModuleNotFoundError"),)


if __name__ == "__main__":
    unittest.main()
