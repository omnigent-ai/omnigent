"""A terminal launch directory is never expanded as a tmux format."""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.inner.terminal import TerminalInstance

# Look where hosts install tmux as well.
os.environ["PATH"] = os.pathsep.join(
    [os.environ.get("PATH", ""), "/usr/local/bin", "/usr/bin", "/bin"]
)
pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs a real tmux")

DIRECTORY_NAMES = ["#(touch MARK)", "#{pane_id}", "a##[b", "#[fg=red]", "semicolon;"]


def _pane_current_path(instance: TerminalInstance) -> str:
    return subprocess.run(
        [
            "tmux",
            "-S",
            str(instance.socket_path),
            "display-message",
            "-p",
            "-t",
            instance.tmux_target,
            "-F",
            "#{pane_current_path}",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize("name", DIRECTORY_NAMES)
def test_launch_directory_is_not_a_tmux_format(tmp_path: Path, name: str) -> None:
    workspace = tmp_path / "workspace"
    launch_dir = workspace / name
    launch_dir.mkdir(parents=True)
    instance = TerminalInstance(
        name="start-dir-format",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="sleep",
        args=["30"],
    )
    instance.private_dir.mkdir()
    try:
        asyncio.run(instance.launch(cwd=launch_dir))

        assert not (launch_dir / "MARK").exists()
        assert not (workspace / "MARK").exists()
        assert not Path("MARK").exists()
        assert Path(_pane_current_path(instance)).resolve() == launch_dir.resolve()
    finally:
        subprocess.run(["tmux", "-S", str(instance.socket_path), "kill-server"], check=False)
