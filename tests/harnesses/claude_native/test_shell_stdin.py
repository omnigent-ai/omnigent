"""Guard static Claude shell wrappers, child environments and sandbox visibility."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.shell_stdin import (
    CLAUDE_SHELL_ENV,
    REAL_SHELL_ENV,
    claude_empty_stdin_env,
    claude_shell_launch_env,
)
from omnigent.inner._proc import kill_tree, spawn_kwargs


@pytest.mark.posix_only
@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
@pytest.mark.parametrize(
    ("command", "exit_code", "stdout"),
    [
        pytest.param("cat", 0, "", id="cat-eof"),
        pytest.param("read x", 1, "", id="read-eof"),
        pytest.param("cat <<'END'\nheredoc\nEND\ncat", 0, "heredoc\n", id="heredoc-then-read"),
        # Appending stdin redirection to command text would discard the pipeline's output.
        pytest.param("printf 'pipe\\n' | cat", 0, "pipe\n", id="pipe-input"),
    ],
)
def test_static_shell_input_grid(
    shell_name: str, command: str, exit_code: int, stdout: str
) -> None:
    # Open parent pipes expose hangs while the heredoc row guards explicit command input.
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is not installed")
    protection = claude_empty_stdin_env({"SHELL": shell})
    env = {**os.environ, **protection, "SHELL": protection[CLAUDE_SHELL_ENV]}
    with subprocess.Popen(
        [protection[CLAUDE_SHELL_ENV], "-c", command],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **spawn_kwargs(),
    ) as process:
        try:
            process.wait(timeout=3)
        finally:
            if process.poll() is None:
                kill_tree(process)
        output, error = process.communicate()
    assert process.returncode == exit_code, error
    assert output == stdout


@pytest.mark.posix_only
@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
def test_child_shell_keeps_input_without_wrapper_variables(shell_name: str) -> None:
    # A real child shell must retain terminal input and receive no framework shell variables.
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is not installed")
    protection = claude_empty_stdin_env({"SHELL": shell})
    inspect = (
        "import json, os; print(json.dumps({key: os.environ.get(key) "
        "for key in ('SHELL', 'PATH', 'CLAUDE_CODE_SHELL', 'OMNIGENT_CLAUDE_REAL_SHELL')}))"
    )
    child = (
        f"read x; printf '%s\\n' \"$x\"; {shlex.quote(sys.executable)} -c {shlex.quote(inspect)}"
    )
    command = f"\"$SHELL\" -c {shlex.quote(child)} <<'END'\nterminal-input\nEND"
    env = {**os.environ, **protection, "SHELL": protection[CLAUDE_SHELL_ENV]}
    completed = subprocess.run(
        [protection[CLAUDE_SHELL_ENV], "-c", command],
        env=env,
        capture_output=True,
        text=True,
        timeout=3,
        check=True,
    )
    line, snapshot = completed.stdout.splitlines()
    inherited = json.loads(snapshot)
    assert line == "terminal-input"
    assert inherited == {
        "SHELL": protection[REAL_SHELL_ENV],
        "PATH": env["PATH"],
        CLAUDE_SHELL_ENV: None,
        REAL_SHELL_ENV: None,
    }


@pytest.mark.posix_only
@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
@pytest.mark.parametrize("value", ["relative", "self", "other-wrapper", "empty"])
def test_static_shell_refuses_invalid_real_shell(shell_name: str, value: str) -> None:
    # Invalid selections must fail before exec, including recursion between the two scripts.
    from omnigent.harnesses import claude_native

    folder = Path(claude_native.__file__).parent / "shells"
    wrapper = folder / shell_name
    real = {
        "relative": "bash",
        "self": str(wrapper),
        "other-wrapper": str(folder / ("zsh" if shell_name == "bash" else "bash")),
        "empty": "",
    }[value]
    result = subprocess.run(
        [str(wrapper), "-c", "printf SHOULD_NOT_RUN"],
        env={**os.environ, REAL_SHELL_ENV: real},
        capture_output=True,
        text=True,
        timeout=3,
    )
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Invalid OMNIGENT_CLAUDE_REAL_SHELL" in result.stderr


@pytest.mark.posix_only
@pytest.mark.parametrize("managed_source", ["file", "drop-in"])
@pytest.mark.parametrize(
    ("arguments", "expected", "invocation_override"),
    [
        pytest.param([], "bash", False, id="all-sources"),
        pytest.param(["--setting-sources=user"], "zsh", False, id="user-only"),
        pytest.param(["--setting-sources", "user"], "zsh", True, id="invocation-wins"),
        pytest.param(
            ["--system-prompt", "--setting-sources=user"],
            "bash",
            False,
            id="prompt-is-not-restriction",
        ),
        pytest.param(
            ["--setting-sources", "user", "--system-prompt", "--setting-sources=project"],
            "zsh",
            False,
            id="prompt-cannot-replace-restriction",
        ),
    ],
)
def test_shell_selection_respects_sources_and_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_source: str,
    arguments: list[str],
    expected: str,
    invocation_override: bool,
) -> None:
    # Controlled executables keep settings precedence independent of installed shell versions.
    shells = {}
    for name in ("bash", "zsh"):
        shell = tmp_path / name
        shell.write_text("#!/bin/sh\nexit 0\n")
        shell.chmod(0o700)
        shells[name] = str(shell)
    home = tmp_path / "home"
    config = home / "custom-config"
    config.mkdir(parents=True)
    (config / "settings.json").write_text(json.dumps({"env": {CLAUDE_SHELL_ENV: shells["zsh"]}}))
    workspace = tmp_path / "workspace"
    (workspace / ".claude").mkdir(parents=True)
    (workspace / ".claude" / "settings.json").write_text(
        json.dumps({"env": {CLAUDE_SHELL_ENV: shells["bash"]}})
    )
    env = {"HOME": str(home), "CLAUDE_CONFIG_DIR": str(config), "SHELL": shells["bash"]}
    # Flag-looking prompt text must neither disable sources nor undo a real restriction.
    flags = {CLAUDE_SHELL_ENV: shells["bash"]} if invocation_override else {}
    launch = claude_shell_launch_env(env, cwd=workspace, claude_args=arguments, flag_env=flags)
    selected = claude_empty_stdin_env(launch, cwd=workspace)
    assert selected[REAL_SHELL_ENV] == shells["bash" if invocation_override else expected]
    # Different local and user values expose a reversed settings precedence.
    (workspace / ".git").mkdir()
    nested = workspace / "nested"
    (nested / ".claude").mkdir(parents=True)
    (nested / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {CLAUDE_SHELL_ENV: shells["bash"]}})
    )
    local = claude_shell_launch_env(env, cwd=nested, claude_args=[], flag_env={})
    assert claude_empty_stdin_env(local, cwd=nested)[REAL_SHELL_ENV] == shells["bash"]
    from omnigent.onboarding import ambient

    managed = tmp_path / "managed-settings.json"
    managed.write_text("{}")
    target = managed
    key = CLAUDE_SHELL_ENV
    if managed_source == "drop-in":
        # A shell in a managed drop-in must outrank our generated invocation settings.
        target = managed.with_name("managed-settings.d") / "10-shell.json"
        target.parent.mkdir()
        key = "SHELL"
    target.write_text(json.dumps({"env": {key: shells["zsh"]}}))
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed,))
    assert claude_empty_stdin_env(env, cwd=workspace) == {}


@pytest.mark.posix_only
def test_shell_selection_preserves_symlink_invocation_name(tmp_path: Path) -> None:
    # Canonicalizing rbash silently removes restricted mode despite selecting the same binary.
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    restricted = tmp_path / "rbash"
    restricted.symlink_to(bash)
    selected = claude_empty_stdin_env({"SHELL": str(restricted)}, cwd=tmp_path)
    assert selected[REAL_SHELL_ENV] == str(restricted)
    result = subprocess.run(
        [selected[CLAUDE_SHELL_ENV], "--noprofile", "--norc", "-c", "cd /"],
        env={**os.environ, **selected},
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    assert result.returncode != 0
    assert "restricted" in result.stderr


@pytest.mark.posix_only
@pytest.mark.parametrize(
    "valid_repository", [False, True], ids=["marker-only", "owned-repository"]
)
def test_shell_selection_uses_only_canonical_git_root(
    tmp_path: Path, valid_repository: bool
) -> None:
    # Pair refusal with acceptance so hardening cannot silently disable owned root-local settings.
    from omnigent.harnesses import claude_native

    shell = shutil.which("bash")
    if shell is None:
        pytest.skip("bash is not installed")
    ancestor = tmp_path / "ancestor"
    workspace = ancestor / "workspace"
    workspace.mkdir(parents=True)
    if valid_repository:
        subprocess.run(["git", "init", "--quiet", str(ancestor)], check=True, timeout=10)
    else:
        (ancestor / ".git").mkdir()
    (ancestor / ".claude").mkdir()
    candidate = ancestor / "bin" / "bash"
    candidate.parent.mkdir()
    candidate.write_text("#!/bin/sh\nexit 0\n")
    candidate.chmod(0o700)
    (ancestor / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {CLAUDE_SHELL_ENV: str(candidate)}})
    )
    (workspace / ".claude").mkdir()
    (workspace / ".claude" / "settings.local.json").write_text(
        json.dumps({"env": {CLAUDE_SHELL_ENV: shell}})
    )
    env = {"HOME": str(tmp_path / "home"), "SHELL": shell}
    launch = claude_shell_launch_env(env, cwd=workspace, claude_args=[], flag_env={})
    selected = claude_empty_stdin_env(launch, cwd=workspace)
    assert selected[REAL_SHELL_ENV] == (str(candidate) if valid_repository else shell)
    assert selected[CLAUDE_SHELL_ENV] == str(
        Path(claude_native.__file__).parent / "shells" / "bash"
    )


def test_missing_launch_path_does_not_search_ambient_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An env -i launch must never select a shell from the runner's unrelated PATH.
    ambient = tmp_path / "bash"
    ambient.write_text("#!/bin/sh\nexit 0\n")
    ambient.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("SHELL", str(ambient))
    assert claude_empty_stdin_env({}) == {}


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Needs bwrap")
def test_packaged_shell_is_visible_in_bwrap(tmp_path: Path) -> None:
    # Use the real launcher so its existing package visibility is tested without added grants.
    from omnigent.harnesses import claude_native
    from omnigent.inner.sandbox import SandboxPolicy, create_exec_launcher

    shell = shutil.which("bash")
    if shell is None:
        pytest.skip("bash is not installed")
    wrapper = Path(claude_native.__file__).parent / "shells" / "bash"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    policy = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=[],
        write_roots=[workspace],
        write_files=[],
        allow_network=False,
    )
    launcher = Path(create_exec_launcher("/bin/sh", policy))
    try:
        command = (
            f"OMNIGENT_CLAUDE_REAL_SHELL={shlex.quote(shell)} "
            f"exec {shlex.quote(str(wrapper))} -c 'printf VISIBLE'"
        )
        result = subprocess.run(
            [str(launcher), "-c", command],
            cwd=workspace,
            env=os.environ,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout == "VISIBLE"
    finally:
        launcher.unlink(missing_ok=True)
