"""The Databricks app's stderr carries INFO and above, whatever omnigent's loggers are set to."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

# The deployed app starts from the internal repo's app.py, which configures logging this
# way; this branch's app.py uses configure_stderr_logging instead. Both then let uvicorn
# apply its own log config, and the server's startup applies the levels.
_INTERNAL_APP_START = "logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True)"
_BRANCH_APP_START = (
    "from omnigent.server.app_logging import configure_stderr_logging\nconfigure_stderr_logging()"
)
_REST = """
import uvicorn

async def app(scope, receive, send):
    pass

uvicorn.Config(app)
from omnigent.server.app_logging import apply_server_log_levels
apply_server_log_levels()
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
_OWN_ENV = ("DATABRICKS_APP_NAME", "OMNIGENT_APP_STDERR_LEVEL", "OMNIGENT_LOG_LEVEL")


def _stderr(start: str, **env: str) -> str:
    base = {key: value for key, value in os.environ.items() if key not in _OWN_ENV}
    result = subprocess.run(
        [sys.executable, "-c", f"import logging, sys\n{start}\n{_REST}"],
        capture_output=True,
        text=True,
        timeout=60,
        env={**base, "OMNIGENT_LOG_LEVEL": "DEBUG", **env},
        check=True,
    )
    return result.stderr


@pytest.mark.parametrize(
    "start", [_INTERNAL_APP_START, _BRANCH_APP_START], ids=["internal", "branch"]
)
def test_a_databricks_app_keeps_debug_off_stderr_and_info_on(start: str) -> None:
    stderr = _stderr(start, DATABRICKS_APP_NAME="example-app")
    assert "info-line slow request" in stderr
    assert "warning-line" in stderr
    assert "runner slow tunnel keepalive: pong rtt=" in stderr
    assert "Databricks app: stderr held at INFO" in stderr
    assert "runner fast tunnel keepalive" not in stderr
    assert "debug-line policy detail" not in stderr


def test_a_local_server_keeps_its_debug_lines() -> None:
    stderr = _stderr(_INTERNAL_APP_START)
    assert "runner fast tunnel keepalive: pong rtt=" in stderr
    assert "debug-line policy detail" in stderr
    assert "Databricks app" not in stderr


def test_an_app_can_let_debug_through_on_purpose() -> None:
    stderr = _stderr(
        _INTERNAL_APP_START, DATABRICKS_APP_NAME="example-app", OMNIGENT_APP_STDERR_LEVEL="debug"
    )
    assert "runner fast tunnel keepalive: pong rtt=" in stderr
    assert "debug-line policy detail" in stderr


@pytest.mark.parametrize("value", ["verbose", ""])
def test_an_unknown_stderr_level_keeps_info(value: str) -> None:
    stderr = _stderr(
        _INTERNAL_APP_START, DATABRICKS_APP_NAME="example-app", OMNIGENT_APP_STDERR_LEVEL=value
    )
    assert "debug-line policy detail" not in stderr
    assert "info-line slow request" in stderr
