"""Canary: a CLI-launched runner process keeps its tunnel secret out of its environment."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from omnigent.cli import _start_cli_runner_process, _stop_cli_runner_process
from omnigent.runner.identity import RUNNER_DUMPABLE_OPT_OUT_ENV_VAR
from tests._helpers.live_server import find_free_port

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="reads /proc/<pid>/environ"
)


@pytest.fixture
def isolated_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point HOME and the omnigent data dir at a temp directory.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Pytest temp dir.
    :returns: The isolated home directory.
    """
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(home / ".omnigent"))
    return home


def _wait_until(condition: Callable[[], bool], what: str, timeout_s: float = 10.0) -> None:
    """Poll *condition* until it holds.

    :param condition: Check to repeat, e.g. "the runner logged its startup".
    :param what: Description used in the failure message.
    :param timeout_s: Max seconds to wait.
    :raises AssertionError: If the condition does not hold in time.
    """
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.05)


def _environment_is_unreadable(pid: int) -> bool:
    """Whether another same-user process is refused the runner's environment.

    :param pid: Runner pid.
    :returns: ``True`` when reading ``/proc/<pid>/environ`` is denied.
    """
    try:
        Path(f"/proc/{pid}/environ").read_bytes()
    except PermissionError:
        return True
    return False


def _log_mentions(log_path: Path | None, text: str) -> bool:
    """Whether the runner's captured log contains *text*.

    :param log_path: The captured runner log.
    :param text: Substring to look for.
    :returns: ``True`` when the log exists and contains *text*.
    """
    return (
        log_path is not None and log_path.exists() and text in log_path.read_text(errors="replace")
    )


def test_launched_runner_environment_is_unreadable_to_a_sibling(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The default launch clears the dumpable flag, so /proc refuses a same-user reader.

    :param isolated_home: Temp HOME fixture.
    :param tmp_path: Pytest temp dir.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.delenv(RUNNER_DUMPABLE_OPT_OUT_ENV_VAR, raising=False)
    port = find_free_port()  # nothing listens here, so the runner keeps retrying
    runner = _start_cli_runner_process(
        server_url=f"http://127.0.0.1:{port}",
        workspace_cwd=tmp_path,
        capture_logs=True,
        log_dir=tmp_path / "logs",
    )
    try:
        # Startup clears the flag a moment after exec, so wait for the refusal.
        _wait_until(
            lambda: _environment_is_unreadable(runner.proc.pid),
            "the runner to clear its dumpable flag",
        )
    finally:
        _stop_cli_runner_process(runner.proc)


def test_launched_runner_opt_out_is_readable_and_logged_without_the_secret(
    isolated_home: Path, tmp_path: Path
) -> None:
    """The debugging opt-out leaves the environment readable and logged, with no secret in it.

    :param isolated_home: Temp HOME fixture.
    :param tmp_path: Pytest temp dir.
    """
    port = find_free_port()
    runner = _start_cli_runner_process(
        server_url=f"http://127.0.0.1:{port}",
        workspace_cwd=tmp_path,
        capture_logs=True,
        log_dir=tmp_path / "logs",
        extra_env={RUNNER_DUMPABLE_OPT_OUT_ENV_VAR: "1"},
    )
    try:
        _wait_until(
            lambda: _log_mentions(runner.log_path, "left dumpable"),
            "the runner to log its opt-out",
        )
        environ = Path(f"/proc/{runner.proc.pid}/environ").read_bytes()
        assert runner.tunnel_token.encode() not in environ
        assert b"OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN=" not in environ
    finally:
        _stop_cli_runner_process(runner.proc)
