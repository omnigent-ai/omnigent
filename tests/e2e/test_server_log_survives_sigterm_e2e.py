"""E2E: ``omnigent server`` stopped by SIGTERM still logs its final shutdown lines.

Server log files are written on a background thread. uvicorn re-raises a
captured SIGTERM once it has shut down, which ends the process without
``atexit``, so the server must write the queued records before that.

Run: uv run --no-sync pytest tests/e2e/test_server_log_survives_sigterm_e2e.py -v -s
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from tests._helpers.live_server import isolated_local_server

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="sends SIGTERM")

# ``python -m omnigent``: the real entry point, including its logging setup.
_PYTHON_M_OMNIGENT = (
    'import runpy\n\nrunpy.run_module("omnigent", run_name="__main__", alter_sys=True)\n'
)


def test_sigterm_keeps_the_final_shutdown_lines_in_the_server_log(tmp_path: Path) -> None:
    log_path = tmp_path / "process.log"
    # Leaving the context sends SIGTERM and waits for the server to exit.
    with isolated_local_server(
        tmp_path / "server",
        bootstrap=_PYTHON_M_OMNIGENT,
        env={"OMNIGENT_PROCESS_LOG_FILE": str(log_path)},
    ):
        pass

    text = log_path.read_text(encoding="utf-8")
    shutdown_complete = text.find("Application shutdown complete.")
    finished = text.find("Finished server process")
    assert shutdown_complete != -1, text[-4000:]
    assert finished > shutdown_complete, text[-4000:]
