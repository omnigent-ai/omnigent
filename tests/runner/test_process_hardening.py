"""Tests for clearing the runner's dumpable flag on Linux."""

from __future__ import annotations

import logging
import os
import subprocess
import sys

import pytest

from omnigent.runner import process_hardening
from omnigent.runner.identity import RUNNER_DUMPABLE_OPT_OUT_ENV_VAR
from omnigent.runner.process_hardening import harden_runner_process

_CHILD_SOURCE = """
import sys
from omnigent.runner.process_hardening import harden_runner_process
harden_runner_process()
print("ready", flush=True)
sys.stdin.read()
"""


def _start_hardened_child(extra_env: dict[str, str]) -> subprocess.Popen[str]:
    """Start a child that runs the hardening call and then waits on stdin.

    :param extra_env: Variables to add to the child's environment.
    :returns: The running child, after it reports ready.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": os.pathsep.join(sys.path),
        "CANARY_TOKEN": "process-hardening-canary",
        **extra_env,
    }
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", _CHILD_SOURCE],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None
    assert child.stdout.readline().strip() == "ready"
    return child


def _read_environ_of(pid: int) -> bytes:
    """Read another process's environment as a same-user sibling would.

    :param pid: The process to inspect.
    :returns: The raw NUL-separated environment block.
    """
    with open(f"/proc/{pid}/environ", "rb") as stream:
        return stream.read()


def test_opt_out_leaves_the_flag_set_and_logs_it(caplog: pytest.LogCaptureFixture) -> None:
    """The debugging opt-out skips the syscall and says so in the log.

    :param caplog: Pytest log capture fixture.
    """
    caplog.set_level(logging.WARNING, logger=process_hardening.__name__)

    applied = harden_runner_process({RUNNER_DUMPABLE_OPT_OUT_ENV_VAR: "1"})

    assert applied is False
    assert any("left dumpable" in record.getMessage() for record in caplog.records)


def test_non_linux_platforms_do_not_apply_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only Linux has PR_SET_DUMPABLE; elsewhere the call is a logged no-op.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(sys, "platform", "darwin")

    assert harden_runner_process({}) is False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_DUMPABLE is Linux-only")
def test_hardened_runner_environment_is_unreadable_to_a_same_user_sibling() -> None:
    """With the flag cleared, another process of the same user cannot read the environment."""
    child = _start_hardened_child({})
    try:
        with pytest.raises(PermissionError):
            _read_environ_of(child.pid)
    finally:
        child.stdin.close()  # type: ignore[union-attr]
        child.wait(timeout=10)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_DUMPABLE is Linux-only")
def test_opt_out_keeps_the_environment_readable_for_debugging() -> None:
    """The opt-out restores the default, so a debugger can still read the runner."""
    child = _start_hardened_child({RUNNER_DUMPABLE_OPT_OUT_ENV_VAR: "1"})
    try:
        assert b"CANARY_TOKEN=process-hardening-canary" in _read_environ_of(child.pid)
    finally:
        child.stdin.close()  # type: ignore[union-attr]
        child.wait(timeout=10)
