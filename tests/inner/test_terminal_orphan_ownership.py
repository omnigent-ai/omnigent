"""An orphan sweep may act only on owner identities it can resolve."""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

import omnigent.inner.terminal as terminal_mod
from omnigent.native import owner_claim


@pytest.mark.parametrize("failure", ["spawn", "timeout", "nonzero"])
def test_failed_reap_preserves_control_socket_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    directory = tmp_path / "omnigent-terminal-retry"
    directory.mkdir()
    socket = directory / "tmux.sock"
    socket.touch()
    owner_claim.write_owner_claim(directory)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)

    def fail(*args: object, **kwargs: object) -> SimpleNamespace:
        if failure == "spawn":
            raise OSError(errno.EAGAIN, "cannot fork")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("tmux", 10)
        return SimpleNamespace(returncode=1, stderr=b"permission denied")

    monkeypatch.setattr(terminal_mod.subprocess, "run", fail)
    assert terminal_mod.reap_orphaned_terminals() == 0
    assert socket.exists()
    monkeypatch.setattr(
        terminal_mod.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    assert terminal_mod.reap_orphaned_terminals() == 1
    assert not directory.exists()


def test_reap_removes_stale_socket_when_tmux_reports_server_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "omnigent-terminal-stale"
    directory.mkdir()
    socket = directory / "tmux.sock"
    socket.touch()
    owner_claim.write_owner_claim(directory)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)

    monkeypatch.setattr(
        terminal_mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr=f"no server running on {socket}".encode()
        ),
    )

    assert terminal_mod.reap_orphaned_terminals() == 1
    assert not directory.exists()


@pytest.mark.parametrize(
    "record",
    [
        b"123456789",
        b"123456789\npid_ns=foreign\nboot=local-boot\n",
        b"123456789\npid_ns=local-ns\nboot=other-boot\n",
        b"\xff",
    ],
)
def test_sweep_preserves_unresolvable_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: bytes
) -> None:
    directory = tmp_path / "omnigent-terminal-owned"
    directory.mkdir()
    (directory / "owner.pid").write_bytes(record)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)
    monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: "local-ns")
    monkeypatch.setattr(owner_claim, "current_boot_id", lambda: "local-boot")

    assert terminal_mod.reap_orphaned_terminals() == 0
    assert directory.exists()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
@pytest.mark.parametrize(
    "ownership",
    [
        "legacy",
        "foreign",
        "dead_local",
        pytest.param(
            "dead_long_home",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux socket aliases"),
        ),
    ],
)
def test_sweep_only_kills_real_tmux_with_proven_dead_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ownership: str
) -> None:
    """A live server survives even when its owner's PID is not locally visible."""
    directory = tmp_path / "omnigent-terminal-live"
    directory.mkdir()
    record = "123456789\n"
    if ownership != "legacy":
        namespace = "local-ns" if ownership == "dead_local" else "foreign"
        record += f"pid_ns={namespace}\nboot=local-boot\n"
    (directory / "owner.pid").write_text(record)
    socket = directory / "tmux.sock"
    if ownership == "dead_long_home":
        home = tmp_path / ("account-" + "a" * 80)
        home.mkdir(mode=0o700)
        monkeypatch.setattr("pwd.getpwuid", lambda _uid: SimpleNamespace(pw_dir=str(home)))
        socket = terminal_mod._terminal_socket_path(directory, reserve=True)
    base = ["tmux", "-S", str(socket), "-f", os.devnull]
    server: psutil.Process | None = None
    try:
        if ownership == "dead_long_home":
            # The creator exits with its directory FD; the reaper needs its own alias.
            subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import os, pwd, subprocess, sys; "
                    "from pathlib import Path; from types import SimpleNamespace; "
                    "from omnigent.inner.terminal import _terminal_socket_path; "
                    "from omnigent.native.owner_claim import write_owner_claim; "
                    "pwd.getpwuid = lambda uid: SimpleNamespace(pw_dir=sys.argv[1]); "
                    "directory = Path(sys.argv[2]); write_owner_claim(directory); "
                    "socket = _terminal_socket_path(directory, reserve=True); "
                    "subprocess.run(['tmux', '-S', str(socket), '-f', os.devnull, "
                    "'new-session', '-d', '-s', 'main', 'sleep 60'], check=True, timeout=10)",
                    str(home),
                    str(directory),
                ],
                check=True,
                capture_output=True,
                timeout=15,
            )
        else:
            subprocess.run(
                [*base, "new-session", "-d", "-s", "main", "sleep 60"],
                check=True,
                capture_output=True,
                timeout=10,
            )
            monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: "local-ns")
            monkeypatch.setattr(owner_claim, "current_boot_id", lambda: "local-boot")
        pid = subprocess.run(
            [*base, "display-message", "-p", "#{pid}"],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        server = psutil.Process(int(pid.stdout.strip()))
        if ownership == "dead_long_home":
            assert socket.is_socket()
            assert len(os.fsencode(socket.resolve())) > 107
        monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
        monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)
        should_reap = ownership in {"dead_local", "dead_long_home"}
        assert terminal_mod.reap_orphaned_terminals() == int(should_reap)
        assert socket.exists() is not should_reap
        assert directory.exists() is not should_reap
        if should_reap:
            # Socket deletion alone does not prove the detached server exited.
            server.wait(timeout=5)
        else:
            assert server.is_running()
        result = subprocess.run(
            [*base, "has-session", "-t", "main"],
            check=False,
            capture_output=True,
            timeout=10,
        )
        assert (result.returncode == 0) is not should_reap
    finally:
        subprocess.run([*base, "kill-server"], check=False, capture_output=True, timeout=10)
        if server is not None:
            with contextlib.suppress(psutil.NoSuchProcess):
                server.kill()
                server.wait(timeout=5)
