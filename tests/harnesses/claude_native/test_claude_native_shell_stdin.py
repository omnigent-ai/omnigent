"""The shell wrapper that gives a native Claude session's Bash commands an empty stdin."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.shell_stdin import claude_empty_stdin_env

_ZSH = shutil.which("zsh")


@pytest.mark.parametrize(
    "command",
    [
        "cat",
        # The shape Claude Code leaves without ``< /dev/null``: a heredoc, then a read.
        "cat <<'X' >/dev/null\nbody\nX\ncat; echo after",
        # zsh runs a bare redirection as ``$NULLCMD``.
        "$UNSET_COMMAND 2>/dev/null; echo after",
    ],
)
def test_a_command_reading_stdin_returns_at_once_through_the_wrapper(
    tmp_path: Path, command: str
) -> None:
    if _ZSH is None:
        pytest.skip("zsh is not installed")
    env = claude_empty_stdin_env(tmp_path, {"SHELL": _ZSH, "PATH": "/usr/bin:/bin"})
    wrapper = env["CLAUDE_CODE_SHELL"]
    assert Path(wrapper).name == "zsh" and env["NULLCMD"] == ":"
    # Claude Code's own stdin is a socket that never closes; so is a pipe whose writer stays open.
    read_end, write_end = os.pipe()
    process = subprocess.Popen(
        [wrapper, "-c", command],
        stdin=read_end,
        stdout=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin", **env},
    )
    os.close(read_end)
    try:
        assert process.wait(timeout=10) == 0
        assert process.stdout is not None
        assert process.stdout.read().decode().strip() in ("", "after")
    finally:
        process.kill()
        os.close(write_end)


def test_the_wrapper_runs_the_shell_claude_would_pick(tmp_path: Path) -> None:
    if _ZSH is None:
        pytest.skip("zsh is not installed")
    inherited = tmp_path / "other" / "empty-stdin-shell" / "zsh"
    inherited.parent.mkdir(parents=True)
    inherited.write_text("#!/bin/sh\nexit 9\n")
    inherited.chmod(0o755)
    env = claude_empty_stdin_env(
        tmp_path / "bridge", {"CLAUDE_CODE_SHELL": str(inherited), "SHELL": _ZSH}
    )
    assert f"exec {_ZSH} " in Path(env["CLAUDE_CODE_SHELL"]).read_text()
    # Neither a bash nor a zsh: Claude Code would refuse it, so only NULLCMD is set.
    assert claude_empty_stdin_env(tmp_path, {"SHELL": "/bin/fish", "PATH": str(tmp_path)}) == {
        "NULLCMD": ":"
    }
