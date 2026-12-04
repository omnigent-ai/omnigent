"""The Databricks app's stderr carries INFO and above, whatever omnigent's loggers are set to."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "deploy" / "databricks" / "src"

# Configure as app.py does, let uvicorn apply its own log config, then set the omnigent
# loggers as the server's lifespan does for OMNIGENT_LOG_LEVEL=DEBUG.
_SCRIPT = f"""
import importlib.util, logging, sys
spec = importlib.util.spec_from_file_location("app_logging", {str(_SRC / "app_logging.py")!r})
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.configure_stderr_logging()
import uvicorn

async def app(scope, receive, send):
    pass

uvicorn.Config(app)
logging.getLogger("omnigent").setLevel(logging.DEBUG)
from omnigent.runner.transports.ws_tunnel.diagnostics import log_keepalive_rtt
import time
tunnel = logging.getLogger("omnigent.server.routes.runner_tunnel")
now = int(time.time() * 1000)
log_keepalive_rtt(tunnel, "runner", "fast", now)
log_keepalive_rtt(tunnel, "runner", "slow", now - 5000)
logging.getLogger("omnigent.server.routes.sessions").debug("debug-line policy detail")
logging.getLogger("omnigent.server.app").info("info-line slow request")
logging.getLogger("omnigent.server.app").warning("warning-line")
"""


def _stderr(**env: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **env},
        check=True,
    )
    return result.stderr


def test_debug_lines_stay_off_stderr_while_info_and_slow_keepalives_stay() -> None:
    stderr = _stderr(OMNIGENT_LOG_LEVEL="DEBUG")
    assert "info-line slow request" in stderr
    assert "warning-line" in stderr
    assert "runner slow tunnel keepalive: pong rtt=" in stderr
    assert "runner fast tunnel keepalive" not in stderr
    assert "debug-line policy detail" not in stderr


def test_debug_can_be_let_through_on_purpose() -> None:
    stderr = _stderr(OMNIGENT_APP_STDERR_LEVEL="debug")
    assert "runner fast tunnel keepalive: pong rtt=" in stderr
    assert "debug-line policy detail" in stderr


@pytest.mark.parametrize("value", ["verbose", ""])
def test_an_unknown_stderr_level_keeps_info(value: str) -> None:
    stderr = _stderr(OMNIGENT_APP_STDERR_LEVEL=value)
    assert "debug-line policy detail" not in stderr
    assert "info-line slow request" in stderr
