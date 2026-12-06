"""The shell wrapper that gives a native Claude session's Bash commands an empty stdin."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.shell_stdin import claude_empty_stdin_env

_ZSH = shutil.which("zsh")


@pytest.fixture
def zsh_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    if _ZSH is None:
        pytest.skip("zsh is not installed")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    return {"SHELL": _ZSH, "PATH": "/usr/bin:/bin"}


def _run_with_open_stdin(wrapper: str, command: str, env: dict[str, str]) -> str:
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
        return process.stdout.read().decode().strip()
    finally:
        process.kill()
        os.close(write_end)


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
    zsh_env: dict[str, str], command: str
) -> None:
    env = claude_empty_stdin_env(zsh_env)
    assert Path(env["CLAUDE_CODE_SHELL"]).name == "zsh" and env["NULLCMD"] == ":"
    assert _run_with_open_stdin(env["CLAUDE_CODE_SHELL"], command, env) in ("", "after")


def test_the_wrapper_sits_in_owner_only_directories_and_is_rewritten_alike(
    zsh_env: dict[str, str],
) -> None:
    env = claude_empty_stdin_env(zsh_env)
    wrapper = Path(env["CLAUDE_CODE_SHELL"])
    for owned in (wrapper.parent, wrapper.parent.parent):
        assert stat.S_IMODE(owned.stat().st_mode) == 0o700
    assert claude_empty_stdin_env(zsh_env) == env
    assert _run_with_open_stdin(str(wrapper), "cat; echo after", env) == "after"


def test_the_wrapper_runs_the_shell_claude_would_pick(
    zsh_env: dict[str, str], tmp_path: Path
) -> None:
    inherited = tmp_path / "other" / "claude-empty-stdin-shell" / "0123" / "zsh"
    inherited.parent.mkdir(parents=True)
    inherited.write_text("#!/bin/sh\nexit 9\n")
    inherited.chmod(0o755)
    env = claude_empty_stdin_env({**zsh_env, "CLAUDE_CODE_SHELL": str(inherited)})
    assert f"exec {_ZSH} " in Path(env["CLAUDE_CODE_SHELL"]).read_text()
    # Neither a bash nor a zsh: Claude Code would refuse it, so only NULLCMD is set.
    assert claude_empty_stdin_env({"SHELL": "/bin/fish", "PATH": str(tmp_path)}) == {
        "NULLCMD": ":"
    }


def test_what_a_command_starts_gets_the_real_shell_not_the_wrapper(
    zsh_env: dict[str, str],
) -> None:
    env = claude_empty_stdin_env(zsh_env)
    wrapper = env["CLAUDE_CODE_SHELL"]
    # Claude Code runs its commands with SHELL set to the wrapper; tmux and the like
    # then run `$SHELL -c` for their own commands, which must keep their terminal.
    seen = _run_with_open_stdin(wrapper, 'echo "$SHELL"', {**env, "SHELL": wrapper})
    assert seen == _ZSH
