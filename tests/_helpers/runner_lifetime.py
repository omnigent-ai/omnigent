"""Run caller-supplied runner startup in a process held at a stdio barrier."""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO, cast

from omnigent.runner.identity import RUNNER_CONNECT_MARKER_ENV_VAR, RUNNER_ID_ENV_VAR
from tests._helpers.live_server import terminate_process
from tests._helpers.stdio_jsonrpc import read_json_line


@contextmanager
def runner_lifetime_process(
    log_directory: Path,
    runner_id: str,
    *,
    bootstrap: str,
    env: Mapping[str, str | None] | None = None,
) -> Iterator[subprocess.Popen[str]]:
    """Wait for startup, then retain the child until caller input or teardown."""
    log_directory.mkdir(parents=True, exist_ok=True)
    environment = {
        **os.environ,
        RUNNER_ID_ENV_VAR: runner_id,
        RUNNER_CONNECT_MARKER_ENV_VAR: str(log_directory / f"runner-{runner_id}.connected"),
    }
    for name, value in (env or {}).items():
        if value is None:
            environment.pop(name, None)
        else:
            environment[name] = value
    script = bootstrap + "\nimport sys\nprint('{\"ready\": true}', flush=True)\nsys.stdin.read()\n"
    with subprocess.Popen(
        [sys.executable, "-c", script],
        env=environment,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout is not None
            read_json_line(cast(TextIO, process.stdout), timeout_s=30)
            yield process
        finally:
            terminate_process(process)
