"""Canary: a host-spawned runner (zygote off) keeps its binding token out of its env."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.host import connect
from omnigent.runner.handoff import RunnerHandoff
from omnigent.runner.identity import RUNNER_HANDOFF_FD_ENV_VAR, RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR
from tests._helpers.live_server import find_free_port

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads /proc/<pid>/environ"),
]

_TOKEN = "host-direct-spawn-canary-token"


def _environ_refused(pid: int) -> bool:
    """Whether another same-user process is refused the runner's environment.

    :param pid: Runner pid.
    :returns: ``True`` once ``/proc/<pid>/environ`` denies the read.
    """
    try:
        Path(f"/proc/{pid}/environ").read_bytes()
    except PermissionError:
        return True
    return False


def test_a_directly_spawned_runner_has_no_token_in_its_env_and_is_not_dumpable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The host's direct spawn passes the secret by pipe, and the runner clears dumpable.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Pytest temp dir for HOME, the log and the workspace.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(home / ".omnigent"))
    monkeypatch.delenv("OMNIGENT_RUNNER_ALLOW_DUMPABLE", raising=False)

    spawned: dict[str, Any] = {}
    real_popen = subprocess.Popen

    def recording_popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        spawned["env"] = dict(kwargs["env"])
        spawned["pass_fds"] = kwargs.get("pass_fds", ())
        return real_popen(argv, **kwargs)

    monkeypatch.setattr(connect.subprocess, "Popen", recording_popen)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(home),
        "RUNNER_SERVER_URL": f"http://127.0.0.1:{find_free_port()}",
        "OMNIGENT_RUNNER_ID": "runner_host_canary",
        "OMNIGENT_RUNNER_PARENT_PID": str(os.getpid()),
        "OMNIGENT_RUNNER_WORKSPACE": str(workspace),
    }
    host_stub = SimpleNamespace(_ensure_zygote_started=lambda: None)

    proc, _log_path = connect.HostProcess._spawn_runner_proc(
        host_stub,  # type: ignore[arg-type]
        env,
        "host-canary",
        workspace,
        RunnerHandoff(binding_token=_TOKEN),
    )
    try:
        deadline = time.monotonic() + 10
        while not _environ_refused(proc.pid):
            assert time.monotonic() < deadline, "runner stayed dumpable past its startup"
            time.sleep(0.05)
    finally:
        proc.terminate()
        proc.wait(timeout=10)

    assert _TOKEN not in spawned["env"].values(), "the token must not be in the spawn env"
    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in spawned["env"]
    assert int(spawned["env"][RUNNER_HANDOFF_FD_ENV_VAR]) in spawned["pass_fds"]
