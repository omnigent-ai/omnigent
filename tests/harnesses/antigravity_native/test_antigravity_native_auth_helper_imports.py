"""Import guard for the Antigravity Databricks auth helper entrypoint."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests._helpers.live_server import isolated_process_env

# ``main`` imports the executor before it parses arguments, so these arguments only
# end the run early; the guard measures what the executor import pulls in.
_RUN_AUTH_HELPER_ENTRYPOINT = """\
import runpy
import sys

sys.argv = ["databricks_auth", "--profile", "guard", "--host", "https://workspace.example"]
try:
    runpy.run_module(
        "omnigent.harnesses.antigravity_native.databricks_auth", run_name="__main__"
    )
except SystemExit:
    pass
print("model_catalog_loaded", "omnigent.models.model_catalog" in sys.modules)
"""


def test_auth_helper_does_not_import_model_catalog(tmp_path: Path) -> None:
    """
    The auth helper's real entrypoint leaves the model catalog unloaded.

    The helper runs as a disposable process on every token refresh and needs only
    the executor's credential helpers. The catalog's spec parser and provider config
    are the costly part of importing the executor.
    """
    result = subprocess.run(
        [sys.executable, "-c", _RUN_AUTH_HELPER_ENTRYPOINT],
        cwd=Path(__file__).resolve().parents[3],
        env=isolated_process_env(tmp_path, {}, {"PATH": os.defpath}),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "model_catalog_loaded False" in result.stdout, output
