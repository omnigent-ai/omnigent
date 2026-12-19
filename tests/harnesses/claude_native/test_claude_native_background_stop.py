"""Stopping the background shells Claude leaves under its pane, with real processes."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.claude_native import bridge

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")

MARK = "/x/.claude/shell-snapshots/snap"


def _pane_script(tmp_path: Path, shells: list[str]) -> str:
    """A fake pane: a 'claude' in its own group, which starts Bash-tool-like shells."""
    ready = tmp_path / "ready"
    return textwrap.dedent(
        f"""
        import subprocess, sys, time
        from pathlib import Path
        claude = subprocess.Popen([sys.executable, "-c", {
            textwrap.dedent(f'''
            import subprocess, time
            from pathlib import Path
            for shell in {shells!r}:
                subprocess.Popen(["sh", "-c", shell], start_new_session=True)
            subprocess.Popen(["sleep", "601"])
            subprocess.Popen(["sleep", "602"], start_new_session=True)
            Path({str(ready)!r}).write_text("ok")
            time.sleep(600)
            ''')!r
        }], start_new_session=True)
        time.sleep(600)
        """
    )


@pytest.fixture
def pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> Iterator[int]:
    shells = request.param
    # Its own group, as a tmux pane is, so cleanup never signals pytest.
    process = subprocess.Popen(
        [sys.executable, "-c", _pane_script(tmp_path, shells)], start_new_session=True
    )
    deadline = time.monotonic() + 10
    while not (tmp_path / "ready").exists():
        assert time.monotonic() < deadline, "fake pane never started"
        time.sleep(0.02)
    time.sleep(0.3)
    monkeypatch.setattr(
        bridge, "read_tmux_target", lambda _d: {"socket_path": "s", "tmux_target": "t"}
    )
    monkeypatch.setattr(bridge, "_pane_pid", lambda _s, _t: process.pid)
    try:
        yield process.pid
    finally:
        tree = [*psutil.Process(process.pid).children(recursive=True), psutil.Process(process.pid)]
        for member in tree:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(os.getpgid(member.pid), signal.SIGKILL)
        process.wait(timeout=5)


def _commands(pid: int) -> list[str]:
    out = []
    for member in psutil.Process(pid).children(recursive=True):
        try:
            if member.status() != psutil.STATUS_ZOMBIE:
                out.append(" ".join(member.cmdline()))
        except psutil.Error:
            pass
    return out


@pytest.mark.parametrize("pane", [[f": {MARK}; sleep 6001; true"]], indirect=True)
def test_stops_a_background_shell_and_leaves_claude_and_its_servers(pane: int) -> None:
    report = bridge.stop_background_shells(Path("unused"), grace_s=2)
    assert report == bridge.BackgroundStopReport(stopped=["sleep 6001"], remaining=[])
    running = _commands(pane)
    assert "sleep 6001" not in running
    # Claude itself (whose command line here even holds the marker), a child in its
    # group and one in its own group are untouched.
    assert any("time.sleep(600)" in command for command in running)
    assert "sleep 601" in running
    assert "sleep 602" in running


@pytest.mark.parametrize(
    "pane",
    [
        [
            f": {MARK}; trap '' TERM; {sys.executable} -c 'import signal,time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)'; true"
        ]
    ],
    indirect=True,
)
def test_a_shell_that_ignores_sigterm_is_killed(pane: int) -> None:
    started = time.monotonic()
    report = bridge.stop_background_shells(Path("unused"), grace_s=0.3)
    assert report.remaining == []
    assert len(report.stopped) == 1
    assert time.monotonic() - started < 3
    assert not any(
        command.startswith(f"{sys.executable} -c import signal") for command in _commands(pane)
    )


@pytest.mark.parametrize(
    "pane", [[f": {MARK}; sleep 6002; true", f": {MARK}; sleep 6003; true"]], indirect=True
)
def test_stops_every_background_shell(pane: int) -> None:
    report = bridge.stop_background_shells(Path("unused"), grace_s=2)
    assert sorted(report.stopped) == ["sleep 6002", "sleep 6003"]


SETSID = f"{sys.executable} -c 'import os,time; os.setsid(); time.sleep(6006)'"


@pytest.mark.parametrize("pane", [[f": {MARK}; {SETSID} & sleep 6005; true"]], indirect=True)
def test_stops_what_a_shell_started_in_a_group_of_its_own(pane: int) -> None:
    deadline = time.monotonic() + 10
    while True:
        own_group = [
            p
            for p in psutil.Process(pane).children(recursive=True)
            if p.cmdline()[-1:] == ["import os,time; os.setsid(); time.sleep(6006)"]
            and os.getpgid(p.pid) == p.pid
        ]
        if own_group:
            break
        assert time.monotonic() < deadline, "the setsid child never started"
        time.sleep(0.02)
    started = " ".join(own_group[0].cmdline())
    report = bridge.stop_background_shells(Path("unused"), grace_s=2)
    assert report.remaining == []
    assert sorted(report.stopped) == sorted(["sleep 6005", started])
    assert not any(
        command.endswith("os.setsid(); time.sleep(6006)") for command in _commands(pane)
    )


@pytest.mark.parametrize("pane", [[]], indirect=True)
def test_nothing_to_stop(pane: int) -> None:
    assert bridge.stop_background_shells(Path("unused")) == bridge.BackgroundStopReport([], [])


def test_no_pane(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bridge, "read_tmux_target", lambda _d: None)
    assert bridge.stop_background_shells(Path("unused")) == bridge.BackgroundStopReport([], [])
    monkeypatch.setattr(
        bridge, "read_tmux_target", lambda _d: {"socket_path": "s", "tmux_target": "t"}
    )
    monkeypatch.setattr(bridge, "_pane_pid", lambda _s, _t: None)
    assert bridge.stop_background_shells(Path("unused")) == bridge.BackgroundStopReport([], [])
