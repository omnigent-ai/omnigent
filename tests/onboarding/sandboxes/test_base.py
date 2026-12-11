"""Provider-agnostic tests for the :class:`SandboxLauncher` base behavior.

The exec-model defaults (``run_background`` / ``start_host``) are shared by
every provider whose sandbox is a bare box the server execs into (Modal,
Daytona, E2B, Boxlite, Islo, …), so they are tested once here against a
minimal recording launcher rather than per provider.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import traceback
from pathlib import Path
from typing import ClassVar

import click
import pytest
import yaml

from omnigent.host import HOST_FATAL_EXIT_CODE
from omnigent.onboarding.sandboxes import base as base_module
from omnigent.onboarding.sandboxes.base import (
    RemoteCommandResult,
    SandboxGoneError,
    SandboxLauncher,
    render_host_config_write_command,
    supervise_host_command,
)
from omnigent.onboarding.sandboxes.types import RepoWorkspace

_HOST_LAUNCH = "FOO=bar omnigent host --server https://srv"


class _RecordingLauncher(SandboxLauncher):
    """Minimal exec-model launcher that records every ``run`` command."""

    provider: ClassVar[str] = "recording"

    def __init__(self, home: str = "/root") -> None:
        self.commands: list[str] = []
        self.backgrounded: list[str] = []
        self._home = home

    def prepare(self) -> None:  # pragma: no cover - unused preflight stub
        pass

    def provision(self, name: str) -> str:  # pragma: no cover - unused stub
        return "sb-1"

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        self.commands.append(command)
        # start_host resolves $HOME first; everything else returns empty.
        stdout = self._home if 'printf %s "$HOME"' in command else ""
        return RemoteCommandResult(returncode=0, stdout=stdout, stderr="")

    def run_background(
        self, sandbox_id: str, command: str, *, log_path: str = "/tmp/omnigent-host.log"
    ) -> RemoteCommandResult:
        # Capture the raw (pre-wrap) command so a test can prove a real shell
        # honors its env prefix, independent of the setsid/nohup wrapper.
        self.backgrounded.append(command)
        return super().run_background(sandbox_id, command, log_path=log_path)


def test_run_background_wraps_command_in_sh_c() -> None:
    """
    ``run_background`` must wrap the command in ``sh -c`` so env-var prefixes
    survive ``nohup``. ``nohup ENV=val cmd`` makes nohup try to exec a program
    literally named ``ENV=val`` ("No such file or directory") — re-parsing under
    ``sh -c`` lets the inner shell apply the assignment before running ``cmd``.
    Regression: managed Daytona/Modal hosts never came online because the
    in-sandbox ``omnigent host`` launch died on its ``OMNIGENT_HOST_TOKEN=…``
    prefix.
    """
    launcher = _RecordingLauncher()

    launcher.run_background("sb-1", _HOST_LAUNCH)

    [cmd] = launcher.commands
    assert cmd == (
        f"setsid nohup sh -c {shlex.quote(supervise_host_command(_HOST_LAUNCH))} "
        ">> /tmp/omnigent-host.log 2>&1 < /dev/null & echo launched"
    )
    # The env prefix stays attached to the launch inside the quoted script, so
    # the inner shell re-applies it on every supervised restart attempt.
    assert _HOST_LAUNCH in cmd


@pytest.mark.parametrize(
    ("exit_codes", "expected_attempts", "expected_rc"),
    [
        ([0], 1, 0),
        ([HOST_FATAL_EXIT_CODE], 1, HOST_FATAL_EXIT_CODE),
        ([143], 1, 143),
        ([1, 9, 0], 3, 0),
        ([1, HOST_FATAL_EXIT_CODE], 2, HOST_FATAL_EXIT_CODE),
    ],
)
def test_supervise_host_command_restarts_only_on_crash(
    tmp_path: Path,
    exit_codes: list[int],
    expected_attempts: int,
    expected_rc: int,
) -> None:
    """
    The supervisor restarts a crashed host and stands down on a deliberate exit.

    A dead host leaves a healthy, still-billing sandbox with nothing running in
    it, and the only recovery is re-provisioning a fresh one — which discards
    the workspace. So a crash (any unexpected code) must restart in place. But a
    clean exit, the fatal credential/version code, and SIGTERM are all
    deliberate: retrying those would spin forever on a failure that can never
    succeed, unwatched, inside a remote sandbox.

    Runs the real generated script through ``sh`` against a fake host that exits
    with a scripted sequence of codes, with ``sleep`` stubbed out so the backoff
    doesn't slow the test.
    """
    proc, launches = _run_supervisor(tmp_path, exit_codes)

    assert proc.returncode == expected_rc
    assert launches == expected_attempts


def test_supervise_host_command_clamps_the_restart_backoff(tmp_path: Path) -> None:
    """
    The restart delay doubles but never exceeds the cap.

    Without the clamp a long-running crash loop would back off unboundedly and
    stop retrying in any useful timeframe; with it, a persistently failing host
    settles into a steady slow retry instead of a hot loop.
    """
    proc, _ = _run_supervisor(tmp_path, [1] * 8 + [0])

    delays = [int(m) for m in re.findall(r"restarting in (\d+)s", proc.stderr)]
    assert delays == [1, 2, 4, 8, 16, 30, 30, 30]
    # The attempt counter makes a wedged box observable in the log.
    assert "attempt 8;" in proc.stderr


def _run_supervisor(
    tmp_path: Path, exit_codes: list[int]
) -> tuple[subprocess.CompletedProcess[str], int]:
    """
    Run the real supervisor script against a fake host with scripted exit codes.

    :param tmp_path: Per-test scratch dir.
    :param exit_codes: Exit code for each successive host launch, in order.
    :returns: ``(completed_process, launch_count)``.
    """
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    # Stub `sleep` so the backoff is exercised without actually waiting.
    sleep_stub = stub_bin / "sleep"
    sleep_stub.write_text("#!/bin/sh\nexit 0\n")
    sleep_stub.chmod(0o755)

    plan = tmp_path / "plan"
    plan.write_text("".join(f"{code}\n" for code in exit_codes))
    attempts = tmp_path / "attempts"
    attempts.write_text("0\n")
    fake_host = tmp_path / "fake-host"
    fake_host.write_text(
        "#!/bin/sh\n"
        f'n=$(cat {attempts}); n=$((n + 1)); echo "$n" > {attempts}\n'
        f'exit "$(sed -n "${{n}}p" {plan})"\n'
    )
    fake_host.chmod(0o755)

    proc = subprocess.run(
        ["sh", "-c", supervise_host_command(str(fake_host))],
        capture_output=True,
        text=True,
        env={**os.environ, "PATH": f"{stub_bin}{os.pathsep}{os.environ['PATH']}"},
    )
    return proc, int(attempts.read_text().strip())


class _ShellLauncher(_RecordingLauncher):
    """Exec-model launcher whose ``run`` executes commands in a real shell."""

    def __init__(self, home: Path) -> None:
        super().__init__(home=str(home))

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        self.commands.append(command)
        completed = subprocess.run(
            ["sh", "-c", command],
            capture_output=True,
            text=True,
            env={"HOME": self._home, "PATH": os.environ["PATH"]},
            check=False,
        )
        return RemoteCommandResult(
            returncode=completed.returncode, stdout=completed.stdout, stderr=completed.stderr
        )


def test_capture_logs_tails_host_stdout_and_newest_process_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``capture_logs`` returns the end of the host stdout log and of the newest
    host and runner process logs, each under a ``## <path>`` header on its own
    line even when the previous log lacks a trailing newline."""
    stdout_log = tmp_path / "omnigent-host.log"
    stdout_log.write_text("host exiting (fatal_connect)\n")
    monkeypatch.setattr(base_module, "HOST_STDOUT_LOG_PATH", str(stdout_log))
    logs = tmp_path / "home" / ".omnigent" / "logs"
    (logs / "host").mkdir(parents=True)
    (logs / "runner").mkdir()
    (logs / "host" / "host-1.log").write_text("connecting")
    older_runner = logs / "runner" / "runner-old.log"
    older_runner.write_text("stale runner\n")
    os.utime(older_runner, (1, 1))
    newest_runner = logs / "runner" / "runner-new.log"
    newest_runner.write_text("".join(f"runner line {n}\n" for n in range(1, 301)))

    captured = _ShellLauncher(tmp_path / "home").capture_logs("sb-1")

    assert captured is not None
    headers = [line for line in captured.splitlines() if line.startswith("## ")]
    assert headers == [
        f"## {stdout_log}",
        f"## {logs / 'host' / 'host-1.log'}",
        f"## {newest_runner}",
    ]
    assert "host exiting (fatal_connect)" in captured
    assert "stale runner" not in captured
    runner_lines = captured.split(f"## {newest_runner}\n", 1)[1].splitlines()
    assert runner_lines[0] == "runner line 201"
    assert runner_lines[-1] == "runner line 300"


def test_capture_logs_keeps_only_the_last_bytes_of_each_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A log under the line limit but over the byte limit keeps its last bytes."""
    stdout_log = tmp_path / "omnigent-host.log"
    stdout_log.write_text("".join(f"{n:03d}" + "x" * 396 + "\n" for n in range(50)))
    monkeypatch.setattr(base_module, "HOST_STDOUT_LOG_PATH", str(stdout_log))

    captured = _ShellLauncher(tmp_path / "home").capture_logs("sb-1")

    assert captured is not None
    body = captured.split(f"## {stdout_log}\n", 1)[1]
    assert len(body.encode()) <= base_module._LOG_TAIL_MAX_BYTES
    assert body.endswith("049" + "x" * 396)
    assert "000" + "x" * 396 not in body


def test_capture_logs_returns_none_when_no_log_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandbox with no host or runner logs yields ``None``, not empty sections."""
    monkeypatch.setattr(base_module, "HOST_STDOUT_LOG_PATH", str(tmp_path / "missing.log"))

    assert _ShellLauncher(tmp_path / "home").capture_logs("sb-1") is None


def test_start_host_env_prefix_is_honored_by_a_real_shell() -> None:
    """
    The env-prefixed command ``start_host`` hands to ``run_background`` must
    apply its ``OMNIGENT_HOST_*`` assignments when re-parsed by a shell — the
    exact thing the ``sh -c`` wrapper restores. Run the raw command through a
    real ``sh -c`` (the inner shell of the wrapper) with ``omnigent host``
    swapped for a probe that echoes the injected vars; the broken bare-``nohup``
    form would never reach this assignment-honoring shell.
    """
    launcher = _RecordingLauncher()

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
    )
    assert workspace == "/root/workspace"

    [raw] = launcher.backgrounded
    # A nested `sh -c` reads the *inherited* env (a bare `$VAR` in the same
    # simple command would expand in the parent shell, before the temporary
    # assignment takes effect — and print empty).
    probe = raw.replace(
        "omnigent host --server https://srv",
        "sh -c 'printf %s:%s:%s "
        '"$OMNIGENT_HOST_TOKEN" "$OMNIGENT_HOST_ID" "$OMNIGENT_HOST_NAME"\'',
    )
    out = subprocess.run(
        ["sh", "-c", probe], capture_output=True, text=True, check=True
    ).stdout.strip()
    assert out == "tok-123:host_abc:managed-abc"


@pytest.mark.parametrize("error_type", [click.ClickException, SandboxGoneError])
def test_start_host_launch_failure_redacts_the_token(
    error_type: type[click.ClickException],
) -> None:
    """
    Providers echo a failed command in their error, the server shows that error
    to the user as the session failure, and the host launch command carries the
    launch token. The type must survive: a wake recreates on SandboxGoneError.
    """

    class _FailingLaunchLauncher(_RecordingLauncher):
        def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
            if "omnigent host --server" in command:
                raise error_type(
                    f"Remote command failed on sandbox '{sandbox_id}' (exit 1): {command}"
                ) from RuntimeError(command)
            return super().run(sandbox_id, command, check=check)

    with pytest.raises(error_type) as caught:
        _FailingLaunchLauncher().start_host(
            "sb-1",
            token="tok-secret-123",
            host_id="host_abc",
            host_name="managed-abc",
            server_url="https://srv",
        )

    assert "OMNIGENT_HOST_TOKEN=[redacted]" in caught.value.message
    rendered = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert "tok-secret-123" not in rendered


def test_start_host_default_materialize_clones_repo() -> None:
    """
    With a ``repo_url``, the default :meth:`materialize_workspace` clones into
    ``<workspace>/<repo_name>`` and ``start_host`` returns that checkout dir —
    the exec-model behavior every default provider (Modal/Daytona/E2B/…)
    inherits, unchanged by the extraction of the clone into its own method.
    """
    launcher = _RecordingLauncher()

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[
            RepoWorkspace(
                url="https://github.com/org/repo", branch="release-1.2", repo_name="repo"
            )
        ],
    )

    assert workspace == "/root/workspace/repo"
    assert (
        "git clone --branch release-1.2 --single-branch -- "
        "https://github.com/org/repo /root/workspace/repo"
    ) in launcher.commands


class _WaitingHostLauncher(_RecordingLauncher):
    """A launcher whose installed host can be started before its workspace is ready."""

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        result = super().run(sandbox_id, command, check=check)
        if "HOST_DIAL_GATE_ABANDONED" in command:
            return RemoteCommandResult(
                returncode=0, stdout=f"{self._home}\nhost-waits-for-workspace", stderr=""
            )
        return result


def test_start_host_starts_a_waiting_host_before_cloning() -> None:
    """The host imports and warms up during the clone, and dials only once it is told to."""
    launcher = _WaitingHostLauncher()
    stages: list[str] = []

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")],
        host_config={},
        on_stage=stages.append,
    )

    assert workspace == "/root/workspace/repo"
    (host_command,) = launcher.backgrounded
    gate = host_command.split("OMNIGENT_HOST_DIAL_GATE=")[1].split(" ")[0]
    order = [
        next(index for index, command in enumerate(launcher.commands) if marker in command)
        for marker in ("omnigent host --server", "git clone", f"touch {gate}")
    ]
    assert order == sorted(order)
    assert launcher.commands[-1] == f"touch {gate}"
    assert stages == ["cloning", "starting"]
    # The config write shares the workspace exec, so opening the gate makes four
    # execs, as many as this launch took when the config write had its own.
    config_write = render_host_config_write_command({})
    assert launcher.commands[0].startswith(f"{config_write} >/dev/null && ")
    assert len(launcher.commands) == 4
    assert len(_commands_when_the_host_cannot_wait()) == 3


def _commands_when_the_host_cannot_wait() -> list[str]:
    """The commands a launcher runs for that launch when the host cannot wait."""
    launcher = _RecordingLauncher()
    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")],
        host_config={},
    )
    return launcher.commands


def test_start_host_tells_a_waiting_host_to_exit_when_a_clone_fails() -> None:
    """A host started ahead of a clone that fails is told to exit, never to dial."""

    class _FailingCloneLauncher(_WaitingHostLauncher):
        def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
            if command.startswith("git clone"):
                self.commands.append(command)
                raise click.ClickException("remote: repository not found")
            return super().run(sandbox_id, command, check=check)

    launcher = _FailingCloneLauncher()

    with pytest.raises(click.ClickException, match="failed to clone repository"):
        launcher.start_host(
            "sb-1",
            token="tok-123",
            host_id="host_abc",
            host_name="managed-abc",
            server_url="https://srv",
            repos=[
                RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")
            ],
            host_config={},
        )

    (host_command,) = launcher.backgrounded
    gate = host_command.split("OMNIGENT_HOST_DIAL_GATE=")[1].split(" ")[0]
    assert launcher.commands[-1] == f"printf %s abandoned > {gate}"
    assert f"touch {gate}" not in launcher.commands


def test_start_host_asks_nothing_of_the_host_without_repos() -> None:
    """With nothing to clone the host starts last as before, with no gate to wait on."""
    launcher = _WaitingHostLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
    )

    assert all("HOST_DIAL_GATE" not in command for command in launcher.commands)
    assert "OMNIGENT_HOST_DIAL_GATE" not in launcher.backgrounded[0]


def test_start_host_writes_the_config_in_the_workspace_exec() -> None:
    """A launch without repos reaches the host launch in one exec, and asks the host nothing."""
    launcher = _WaitingHostLauncher()

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        host_config=_GATEWAY_HOST_CONFIG,
    )

    assert workspace == "/root/workspace"
    config_write = render_host_config_write_command(_GATEWAY_HOST_CONFIG)
    workspace_exec, host_launch = launcher.commands
    assert (
        workspace_exec
        == f"{config_write} >/dev/null && {{ {base_module._PREPARE_WORKSPACE_COMMAND}; }}"
    )
    assert "omnigent host --server" in host_launch
    assert "OMNIGENT_HOST_DIAL_GATE" not in host_launch


def test_start_host_keeps_the_old_order_without_a_config_write_to_share() -> None:
    """Repos but no host config: nothing pays for opening a gate, so none is offered."""
    launcher = _WaitingHostLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")],
    )

    assert "OMNIGENT_HOST_DIAL_GATE" not in launcher.backgrounded[0]
    assert "git clone" in launcher.commands[1]
    assert "omnigent host --server" in launcher.commands[2]


def test_workspace_probe_reports_a_waiting_host_and_keeps_the_prepare_status(
    tmp_path: Path,
) -> None:
    """A real shell prints the mark only when the host module is importable, and still fails
    when the workspace could not be created."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python3 = bin_dir / "python3"

    def _run(
        home: Path | str, *, python_exit: int, config_write: str = "true"
    ) -> subprocess.CompletedProcess[str]:
        python3.write_text(f"#!/bin/sh\nexit {python_exit}\n")
        python3.chmod(0o755)
        commands: list[str] = []

        class _CommandCapture(_RecordingLauncher):
            def run(
                self, sandbox_id: str, command: str, *, check: bool = True
            ) -> RemoteCommandResult:
                commands.append(command)
                return RemoteCommandResult(returncode=0, stdout="/root", stderr="")

        repos = [RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")]
        _CommandCapture()._resolve_workspace_root("sb-1", repos, config_write=config_write)
        return subprocess.run(
            ["sh", "-c", commands[0]],
            capture_output=True,
            text=True,
            env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"},
            check=False,
        )

    home = tmp_path / "home"
    home.mkdir()
    waiting = _run(home, python_exit=0)
    assert (waiting.returncode, waiting.stdout) == (0, f"{home}\nhost-waits-for-workspace")
    older = _run(home, python_exit=1)
    assert (older.returncode, older.stdout) == (0, str(home))
    blocked = tmp_path / "file"
    blocked.write_text("")
    assert _run(blocked, python_exit=0).returncode != 0
    # A failed config write fails the exec, and its output never reads as $HOME.
    assert _run(home, python_exit=0, config_write="false").returncode != 0
    assert _run(home, python_exit=0, config_write="echo noise").stdout.startswith(f"{home}\n")
    # An empty $HOME leaves the first line empty rather than promoting the mark to it.
    assert _run("", python_exit=0).stdout == "\nhost-waits-for-workspace"


def test_an_empty_home_is_rejected_when_the_host_can_wait() -> None:
    """The capability mark is never mistaken for the home directory."""
    launcher = _WaitingHostLauncher(home="")

    with pytest.raises(click.ClickException, match="could not resolve"):
        launcher.start_host(
            "sb-1",
            token="tok-123",
            host_id="host_abc",
            host_name="managed-abc",
            server_url="https://srv",
            repos=[
                RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")
            ],
            host_config={},
        )

    assert launcher.backgrounded == []


def test_start_host_clones_multiple_repos_into_sibling_dirs() -> None:
    """
    Several repos → the exec-model default clones each into
    ``<workspace>/<repo_name>`` and returns the parent workspace (the working
    directory that holds them all), matching the entrypoint (k8s) rule.
    """
    launcher = _RecordingLauncher()

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[
            RepoWorkspace(url="https://github.com/org/api", branch=None, repo_name="api"),
            RepoWorkspace(url="https://github.com/org/web", branch="dev", repo_name="web"),
        ],
    )

    assert workspace == "/root/workspace"
    assert "git clone -- https://github.com/org/api /root/workspace/api" in launcher.commands
    assert (
        "git clone --branch dev --single-branch -- https://github.com/org/web /root/workspace/web"
    ) in launcher.commands


def test_materialize_workspace_override_resolves_local_checkout_without_cloning() -> None:
    """
    A provider whose sandbox already carries the repository overrides
    :meth:`materialize_workspace` to resolve the identity to a local path and
    performs NO clone. ``start_host`` must use the override's returned path and
    still launch the host — proving the seam lets a provider swap repo
    materialization without reimplementing ``start_host``.
    """

    class _LocalCheckoutLauncher(_RecordingLauncher):
        def materialize_workspace(
            self,
            sandbox_id: str,
            *,
            workspace: str,
            repo_url: str,
            repo_branch,
            repo_name,
            on_stage=None,
        ) -> str:
            # Resolve the repo identity to a pre-provisioned local checkout;
            # fetch the branch into it rather than cloning the URL.
            local = f"/checkouts/{repo_name}"
            if repo_branch is not None:
                self.run(sandbox_id, f"git -C {local} checkout {repo_branch}")
            return local

    launcher = _LocalCheckoutLauncher()

    workspace = launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        repos=[RepoWorkspace(url="https://github.com/org/repo", branch="main", repo_name="repo")],
    )

    assert workspace == "/checkouts/repo"
    # No clone happened; the override resolved a local checkout instead.
    assert not any(cmd.startswith("git clone") for cmd in launcher.commands)
    assert "git -C /checkouts/repo checkout main" in launcher.commands
    # The host still launched, in the resolved workspace.
    [raw] = launcher.backgrounded
    assert raw.endswith("omnigent host --server https://srv")


# ── host_config materialization ────────────────────────────

_GATEWAY_HOST_CONFIG: dict[str, object] = {
    "providers": {
        "litellm": {
            "kind": "gateway",
            "default": ["pi"],
            "openai": {
                "base_url": "http://litellm.litellm.svc.cluster.local/v1",
                "api_key_ref": "env:LITELLM_API_KEY",
                "wire_api": "chat",
            },
        }
    }
}


def _run_write_command(
    command: str,
    home: Path,
    *,
    config_home: Path | None = None,
    extra_env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    """Run the rendered write command through a real shell + python3."""
    env = {**os.environ, "HOME": str(home)}
    env.pop("OMNIGENT_CONFIG_HOME", None)
    if config_home is not None:
        env["OMNIGENT_CONFIG_HOME"] = str(config_home)
    if extra_env is not None:
        env.update(extra_env)
    return subprocess.run(
        ["sh", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=check,
    )


def _materialize(
    command: str, home: Path, *, config_home: Path | None = None
) -> dict[str, object]:
    """Run the command and return the config from its resolved directory."""
    _run_write_command(command, home, config_home=config_home)
    config_dir = config_home if config_home is not None else home / ".omnigent"
    with open(config_dir / "config.yaml") as f:
        return yaml.safe_load(f)


def test_render_host_config_write_command_creates_config_from_scratch(tmp_path: Path) -> None:
    """A fresh sandbox (no ~/.omnigent at all) gets the injected config verbatim."""
    written = _materialize(render_host_config_write_command(_GATEWAY_HOST_CONFIG), tmp_path)
    assert written == _GATEWAY_HOST_CONFIG


def test_render_host_config_write_command_honors_omnigent_config_home(
    tmp_path: Path,
) -> None:
    """The writer uses OMNIGENT_CONFIG_HOME as the config directory itself."""
    home = tmp_path / "home"
    home.mkdir()
    config_home = tmp_path / "custom-config"

    written = _materialize(
        render_host_config_write_command(_GATEWAY_HOST_CONFIG),
        home,
        config_home=config_home,
    )

    assert written == _GATEWAY_HOST_CONFIG
    assert (config_home / ".injected_host_config.json").exists()
    assert not (home / ".omnigent").exists()


def test_render_host_config_write_command_merges_providers_and_replaces_other_keys(
    tmp_path: Path,
) -> None:
    """
    The merge mirrors cli.py's ``deep_merge_keys=("providers",)``: sibling
    provider entries survive, an injected entry of the same name wins
    wholesale, other top-level keys replace, untouched keys persist.
    """
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "anthropic": {"kind": "key"},
                    "litellm": {"kind": "gateway", "default": True},
                },
                "server": "https://old.example.com",
                "host": {"name": "keep-me"},
            }
        )
    )

    injected = {**_GATEWAY_HOST_CONFIG, "server": "https://new.example.com"}
    written = _materialize(render_host_config_write_command(injected), tmp_path)

    providers = written["providers"]
    assert providers["anthropic"] == {"kind": "key"}  # sibling survives
    # Same-name entry replaced wholesale (no per-entry merge), injected wins.
    assert providers["litellm"] == _GATEWAY_HOST_CONFIG["providers"]["litellm"]
    assert written["server"] == "https://new.example.com"
    assert written["host"] == {"name": "keep-me"}


def test_render_host_config_write_command_survives_hostile_yaml_content(tmp_path: Path) -> None:
    """
    Quotes, ``$VAR``-looking strings, backticks, newlines, and unicode round-trip
    byte-exact: the payload rides base64 through the shell/python layers, so no
    operator YAML can break out of the quoting.
    """
    hostile: dict[str, object] = {
        "providers": {
            'we\'ird "name"': {
                "kind": "gateway",
                "note": "line1\nline2 `tick` $HOME 'single' — ünïcode ✓",
            }
        }
    }
    written = _materialize(render_host_config_write_command(hostile), tmp_path)
    assert written == hostile


def test_materialized_config_routes_pi_to_the_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The point of the injection: a host booted with the materialized config
    resolves the gateway as pi's provider through the REAL config loader and
    harness-routing chain — before any ambient env credential is consulted.
    """
    _materialize(render_host_config_write_command(_GATEWAY_HOST_CONFIG), tmp_path)

    from omnigent.onboarding.provider_config import default_provider_for_harness, load_config

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / ".omnigent"))
    entry = default_provider_for_harness(load_config(), "pi")

    assert entry is not None
    assert entry.name == "litellm"
    assert entry.kind == "gateway"


def test_start_host_writes_host_config_before_launching_the_host() -> None:
    """The config write runs via ``run`` strictly before the host is backgrounded."""
    launcher = _RecordingLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
        host_config=_GATEWAY_HOST_CONFIG,
    )

    # The write leads the exec that also resolves the workspace.
    config_write = render_host_config_write_command(_GATEWAY_HOST_CONFIG)
    write_index = next(
        i for i, cmd in enumerate(launcher.commands) if cmd.startswith(config_write)
    )
    # run_background funnels through run(), so the wrapped host launch is
    # also in `commands` — the write must precede it.
    host_index = next(
        i for i, cmd in enumerate(launcher.commands) if "omnigent host --server" in cmd
    )
    assert write_index < host_index


def test_start_host_resolves_home_and_creates_workspace_in_one_command(tmp_path: Path) -> None:
    """Each remote command is a provider round trip on the session-start path."""
    launcher = _RecordingLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
    )

    [prepare] = [command for command in launcher.commands if "$HOME" in command]
    home = tmp_path / "home"
    home.mkdir()
    ran = subprocess.run(
        ["sh", "-c", prepare], capture_output=True, text=True, env={"HOME": str(home)}
    )
    assert (ran.returncode, ran.stdout) == (0, str(home))
    assert (home / "workspace").is_dir()
    # An unusable environment creates nothing and reports an empty home.
    empty = subprocess.run(
        ["sh", "-c", prepare], capture_output=True, text=True, env={"HOME": ""}, cwd=tmp_path
    )
    assert (empty.returncode, empty.stdout) == (0, "")
    assert not (tmp_path / "workspace").exists()


def test_start_host_without_host_config_writes_nothing() -> None:
    """No host_config on a fresh-sandbox launcher → no config command at all.

    Non-resumable sandboxes can't carry a stale injection marker, so the
    cleanup run would be dead weight (and a python3+yaml image requirement
    for operators who never use the feature).
    """
    launcher = _RecordingLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
    )

    assert not any(cmd.startswith("python3 -c") for cmd in launcher.commands)


# ── server-managed replacement semantics ────────────────────


def _read_marker(home: Path) -> dict[str, object] | None:
    marker = home / ".omnigent" / ".injected_host_config.json"
    if not marker.exists():
        return None
    return json.loads(marker.read_text())


def test_render_host_config_write_command_replaces_previously_injected_entries(
    tmp_path: Path,
) -> None:
    """
    Renaming a gateway in ``sandbox.host_config`` must not leave the old
    entry behind: two providers claiming the same ``default`` scope is a
    load error inside the sandbox. Previously injected providers and
    top-level keys are removed before the current payload merges in;
    user-created entries survive.
    """
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"mine": {"kind": "key"}}})
    )
    first = {
        "providers": {"gateway_a": {"kind": "gateway", "default": ["pi"]}},
        "server": "https://old.example.com",
    }
    second = {"providers": {"gateway_b": {"kind": "gateway", "default": ["pi"]}}}

    _materialize(render_host_config_write_command(first), tmp_path)
    written = _materialize(render_host_config_write_command(second), tmp_path)

    assert written["providers"] == {
        "mine": {"kind": "key"},
        "gateway_b": {"kind": "gateway", "default": ["pi"]},
    }
    # The previously injected non-providers key is gone, not just replaced.
    assert "server" not in written
    assert _read_marker(tmp_path) == second


def test_render_host_config_write_command_empty_payload_removes_injected_config(
    tmp_path: Path,
) -> None:
    """Removing ``host_config`` from server config cleans up on the next run."""
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text(
        yaml.safe_dump({"host": {"name": "keep-me"}})
    )

    _materialize(render_host_config_write_command(_GATEWAY_HOST_CONFIG), tmp_path)
    written = _materialize(render_host_config_write_command({}), tmp_path)

    assert written == {"host": {"name": "keep-me"}}
    assert _read_marker(tmp_path) is None


def test_render_host_config_write_command_preserves_user_created_entries(
    tmp_path: Path,
) -> None:
    """
    The server owns the names it injects; user-created config under OTHER names
    always survives. A provider the user adds themselves is never in the marker,
    so cleanup leaves it untouched while removing the injected entries by name.
    """
    injected = {
        "providers": {"gateway": {"kind": "gateway", "default": ["pi"]}},
        "server": "https://injected.example.com",
    }
    _materialize(render_host_config_write_command(injected), tmp_path)
    config_path = tmp_path / ".omnigent" / "config.yaml"
    with open(config_path) as f:
        merged = yaml.safe_load(f)
    merged["providers"]["mine"] = {"kind": "key"}  # user-created, never injected
    merged["default_agent"] = "/user/agent.yaml"  # user-owned top-level key
    config_path.write_text(yaml.safe_dump(merged))

    written = _materialize(render_host_config_write_command({}), tmp_path)

    assert written["providers"] == {"mine": {"kind": "key"}}  # user entry survives
    assert "gateway" not in written["providers"]  # injected name removed
    assert "server" not in written  # injected top-level key removed
    assert written["default_agent"] == "/user/agent.yaml"  # user key untouched
    assert _read_marker(tmp_path) is None


def test_render_host_config_write_command_rename_after_user_edit_leaves_no_stale_default(
    tmp_path: Path,
) -> None:
    """
    Renaming a gateway must not strand the old entry even when the user edited
    it in place — two providers claiming the same ``default`` scope is a sandbox
    load error. Removal is by name, so the old injected name goes regardless.
    """
    _materialize(
        render_host_config_write_command(
            {"providers": {"gateway_a": {"kind": "gateway", "default": ["pi"]}}}
        ),
        tmp_path,
    )
    config_path = tmp_path / ".omnigent" / "config.yaml"
    with open(config_path) as f:
        edited = yaml.safe_load(f)
    edited["providers"]["gateway_a"]["base_url"] = "http://user-edited"  # user edit
    config_path.write_text(yaml.safe_dump(edited))

    written = _materialize(
        render_host_config_write_command(
            {"providers": {"gateway_b": {"kind": "gateway", "default": ["pi"]}}}
        ),
        tmp_path,
    )

    assert sorted(written["providers"]) == ["gateway_b"]
    defaults = [n for n, v in written["providers"].items() if v.get("default") == ["pi"]]
    assert defaults == ["gateway_b"]  # exactly one default, no collision


@pytest.mark.parametrize(
    ("failure_mode", "target_name"),
    [("config", "config.yaml"), ("marker", ".injected_host_config.json")],
)
def test_render_host_config_write_command_interrupted_write_keeps_complete_file(
    tmp_path: Path,
    failure_mode: str,
    target_name: str,
) -> None:
    """A partial temp-file write never truncates either destination file."""
    first = {"providers": {"gateway_a": {"kind": "gateway"}}}
    second = {"providers": {"gateway_b": {"kind": "gateway"}}}
    _materialize(render_host_config_write_command(first), tmp_path)
    config_dir = tmp_path / ".omnigent"
    target = config_dir / target_name
    complete_contents = target.read_bytes()

    hook_dir = tmp_path / "python-hooks"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(
        """\
import json
import os
import yaml

failure = os.environ.get("FAIL_ATOMIC_WRITE")
if failure == "config":
    def fail_yaml(_data, stream, **_kwargs):
        stream.write("partial")
        raise OSError("simulated interrupted config write")
    yaml.safe_dump = fail_yaml
elif failure == "marker":
    def fail_json(_data, stream, *_args, **_kwargs):
        stream.write("{")
        raise OSError("simulated interrupted marker write")
    json.dump = fail_json
"""
    )

    result = _run_write_command(
        render_host_config_write_command(second),
        tmp_path,
        extra_env={
            "FAIL_ATOMIC_WRITE": failure_mode,
            "PYTHONPATH": str(hook_dir),
        },
        check=False,
    )

    assert result.returncode != 0
    assert target.read_bytes() == complete_contents
    assert set(config_dir.iterdir()) == {
        config_dir / "config.yaml",
        config_dir / ".injected_host_config.json",
    }


def test_render_host_config_write_command_empty_payload_without_marker_is_noop(
    tmp_path: Path,
) -> None:
    """The cleanup run on a sandbox that never saw an injection touches nothing."""
    _run_write_command(render_host_config_write_command({}), tmp_path)

    assert not (tmp_path / ".omnigent" / "config.yaml").exists()
    assert _read_marker(tmp_path) is None


def test_render_host_config_write_command_corrupt_marker_degrades_to_additive(
    tmp_path: Path,
) -> None:
    """
    Never delete without evidence: an unreadable marker skips the removal
    (today's additive behavior) rather than guessing what the server owns,
    and the run repairs the marker for the next cycle.
    """
    (tmp_path / ".omnigent").mkdir()
    (tmp_path / ".omnigent" / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"gateway_a": {"kind": "gateway"}}})
    )
    (tmp_path / ".omnigent" / ".injected_host_config.json").write_text("{not json")

    written = _materialize(render_host_config_write_command(_GATEWAY_HOST_CONFIG), tmp_path)

    providers = written["providers"]
    assert providers["gateway_a"] == {"kind": "gateway"}  # not removed
    assert "litellm" in providers
    assert _read_marker(tmp_path) == _GATEWAY_HOST_CONFIG


def test_start_host_without_host_config_runs_cleanup_on_resumable_launcher() -> None:
    """
    A resumable sandbox keeps its filesystem across wakes, so the cleanup
    must run even with no host_config — otherwise entries injected by a
    since-removed block outlive it forever.
    """

    class _ResumableLauncher(_RecordingLauncher):
        can_resume: ClassVar[bool] = True

    launcher = _ResumableLauncher()

    launcher.start_host(
        "sb-1",
        token="tok-123",
        host_id="host_abc",
        host_name="managed-abc",
        server_url="https://srv",
    )

    cleanup = render_host_config_write_command({})
    cleanup_index = next(i for i, cmd in enumerate(launcher.commands) if cmd.startswith(cleanup))
    host_index = next(
        i for i, cmd in enumerate(launcher.commands) if "omnigent host --server" in cmd
    )
    assert cleanup_index < host_index
