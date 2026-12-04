"""Tests for per-user host service installation."""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.host import service


def _capture_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = 1 if args[:2] == ["launchctl", "print"] else 0
        return subprocess.CompletedProcess(args, returncode, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_record_service", lambda installed: None)
    monkeypatch.setattr(service, "_forget_service", lambda installed: None)
    return calls


def test_enable_launchd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    monkeypatch.setattr(service.sys, "executable", "/opt/omnigent/bin/python")
    calls = _capture_runs(monkeypatch)

    installed = service.enable_user_host_service(
        "https://example.com",
        environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    payload = plistlib.loads(installed.path.read_bytes())
    assert installed.path == tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    assert payload["Label"] == "ai.omnigent.host"
    assert payload["ProgramArguments"] == [
        "/opt/omnigent/bin/python",
        "-P",
        "-m",
        "omnigent.host.service_entry",
        "--server",
        "https://example.com",
    ]
    assert payload["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin"
    assert payload["KeepAlive"] == {"SuccessfulExit": False}
    assert "ProcessType" not in payload
    assert calls == [
        ["launchctl", "bootout", "gui/501/ai.omnigent.host"],
        [
            "launchctl",
            "bootstrap",
            "gui/501",
            str(installed.path),
        ],
    ]
    assert installed.path.stat().st_mode & 0o777 == 0o600


def test_disable_launchd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls = _capture_runs(monkeypatch)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["launchctl", "bootout", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
    ]


def test_disable_launchd_tolerates_stale_print_during_async_unload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale ``launchctl print`` right after ``bootout`` must not leak the plist.

    ``bootout`` unloads asynchronously, so ``print`` can still report the job
    for a moment; disable must retry instead of aborting before the unlink.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.0)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls: list[list[str]] = []
    print_answers = iter([0, 113])  # stale window, then the job is gone

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = next(print_answers) if args[:2] == ["launchctl", "print"] else 0
        return subprocess.CompletedProcess(args, returncode, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_forget_service", lambda installed: None)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["launchctl", "bootout", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
    ]


def test_disable_launchd_removes_plist_even_when_job_never_unloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely stuck job still must not retain the RunAtLoad plist.

    The error is surfaced, but only after the definition is removed — a
    surviving plist would silently restore the service at the next login.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_TIMEOUT", 0.0)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.0)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    forgotten: list[service.HostService] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_forget_service", forgotten.append)

    with pytest.raises(service.HostServiceError, match="still running"):
        service.disable_user_host_service()

    assert not path.exists()
    assert forgotten, "the uninstall ledger entry must still be cleared"


def test_enable_systemd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service.sys, "executable", "/opt/omnigent/bin/python")
    calls = _capture_runs(monkeypatch)

    installed = service.enable_user_host_service(
        None,
        environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    unit = installed.path.read_text()
    assert installed.path == tmp_path / "xdg/systemd/user/omnigent-host.service"
    assert 'Environment="HOME=' in unit
    assert (
        'ExecStart="/opt/omnigent/bin/python" "-P" "-m" "omnigent.host.service_entry" "--local"'
    ) in unit
    assert "Restart=on-failure" in unit
    assert "RestartPreventExitStatus=78 143" in unit
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "omnigent-host.service"],
    ]


def _recorded_command(installed: service.HostService) -> list[str]:
    contents = installed.path.read_bytes()
    if installed.kind == "launchd":
        return list(plistlib.loads(contents)["ProgramArguments"])
    (exec_start,) = (
        line for line in contents.decode().splitlines() if line.startswith("ExecStart=")
    )
    return shlex.split(exec_start.removeprefix("ExecStart="))


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_wrapper_launched_service_survives_interpreter_cache_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """Re-enabling through a wrapper replaces a service pinned to its disposable cache venv."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: system)
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    cache_venv = tmp_path / "cache" / "wrapper-venv"
    cache_python = cache_venv / "bin" / "python"
    cache_python.parent.mkdir(parents=True)
    cache_python.write_text("")
    cache_python.chmod(0o755)
    monkeypatch.setattr(service.sys, "executable", str(cache_python))
    wrapper = tmp_path / "tool bin" / "my wrapper"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    calls = _capture_runs(monkeypatch)
    environment = {"HOME": str(tmp_path), "PATH": f"{wrapper.parent}:/usr/bin:/bin"}
    stale = service.enable_user_host_service("https://example.com", environment=environment)
    assert _recorded_command(stale)[0] == str(cache_python)
    calls.clear()
    shutil.rmtree(cache_venv)

    installed = service.enable_user_host_service(
        "https://example.com",
        environment={
            **environment,
            "OMNIGENT_WRAPPER_COMMAND": shlex.join(
                [str(wrapper), "omni", "--profile", 'team "quoted"\\config']
            ),
        },
    )

    command = _recorded_command(installed)
    assert os.access(command[0], os.X_OK), f"service launches missing {command[0]}"
    assert command == [
        str(wrapper),
        "omni",
        "--profile",
        'team "quoted"\\config',
        "host-service-entry",
        "--server",
        "https://example.com",
    ]
    if system == "Linux":
        assert (
            f'ExecStart="{wrapper}" "omni" "--profile" '
            '"team \\"quoted\\"\\\\config" "host-service-entry" '
            '"--server" "https://example.com"'
        ) in installed.path.read_text().splitlines()
    reloads = {
        "Darwin": [
            ["launchctl", "bootout", f"gui/501/{installed.label}"],
            ["launchctl", "bootstrap", "gui/501", str(installed.path)],
        ],
        "Linux": [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", installed.label],
            ["systemctl", "--user", "restart", installed.label],
        ],
    }
    assert calls == reloads[system]


@pytest.mark.parametrize(
    ("configured", "wrapper_mode", "error"),
    [
        pytest.param("wrapper omni", None, "Cannot find 'wrapper'", id="missing"),
        pytest.param("wrapper omni", 0o644, "Cannot find 'wrapper'", id="not-executable"),
        pytest.param(
            "wrapper 'omni", 0o755, "Cannot parse OMNIGENT_WRAPPER_COMMAND", id="bad-quote"
        ),
        pytest.param("wrapper omni\r", 0o755, "carriage return", id="carriage-return"),
    ],
)
@pytest.mark.parametrize("existing_definition", [False, True], ids=["fresh", "existing"])
def test_service_refuses_unusable_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    wrapper_mode: int | None,
    error: str,
    existing_definition: bool,
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    calls = _capture_runs(monkeypatch)
    if wrapper_mode is not None:
        (tmp_path / "wrapper").write_text("#!/bin/sh\n")
        (tmp_path / "wrapper").chmod(wrapper_mode)
    environment = {"PATH": str(tmp_path), "OMNIGENT_WRAPPER_COMMAND": configured}
    definition = tmp_path / "xdg/systemd/user/omnigent-host.service"
    previous = b"[Service]\nExecStart=/missing/cache/python -m omnigent.host.service_entry\n"
    if existing_definition:
        definition.parent.mkdir(parents=True)
        definition.write_bytes(previous)

    with pytest.raises(service.HostServiceError, match=error):
        service.validate_user_host_service(None, environment=environment)
    with pytest.raises(service.HostServiceError, match=error):
        service.enable_user_host_service(None, environment=environment)

    assert calls == []
    if existing_definition:
        assert definition.read_bytes() == previous
    else:
        assert not definition.exists()


@pytest.mark.parametrize("by_path", [False, True], ids=["path-lookup", "absolute-path"])
@pytest.mark.parametrize(
    "symlink_parent", [False, True], ids=["direct", "symlink-parent-traversal"]
)
def test_wrapper_command_keeps_quoted_words(
    tmp_path: Path, by_path: bool, symlink_parent: bool
) -> None:
    wrapper = tmp_path / "tool $dir" / "my wrapper"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    selected = wrapper
    if symlink_parent:
        nested = wrapper.parent / "nested"
        nested.mkdir()
        alias = tmp_path / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        link = wrapper.with_name("wrapper link")
        link.symlink_to(wrapper)
        wrapper = link
        selected = alias / ".." / link.name
    executable = shlex.quote(str(selected) if by_path else selected.name)

    command = service._service_command(
        None,
        {
            "PATH": str(selected.parent),
            "OMNIGENT_WRAPPER_COMMAND": f"{executable} 'omni cli' --flag",
        },
    )

    assert command == [str(wrapper), "omni cli", "--flag", "host-service-entry", "--local"]
    assert shutil.which(command[0]) == command[0]
    if symlink_parent:
        assert Path(command[0]).is_symlink()


def test_systemd_unit_escapes_specifiers_dollars_and_newlines() -> None:
    unit = service._systemd_unit(
        command=["/opt/%literal/$tools/python", "--server", "https://example.com/%h/$target"],
        environment={"CONFIG": "$HOME/%h", "HEADERS": "first: 1\nsecond: C:\\new"},
    ).decode()

    assert 'Environment="CONFIG=$HOME/%%h"' in unit
    assert 'Environment="HEADERS=first: 1\\nsecond: C:\\\\new"' in unit.splitlines()
    assert (
        'ExecStart="/opt/%%literal/$tools/python" "--server" "https://example.com/%%h/$$target"'
    ) in unit


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_service_persists_explicit_host_credentials_privately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    from omnigent.cli import _build_host_daemon_env

    monkeypatch.setattr(
        service.os,
        "environ",
        {
            "HOME": str(tmp_path),
            "OMNIGENT_CONFIG_HOME": str(tmp_path / "config"),
            "OMNIGENT_DATA_DIR": str(tmp_path / "state"),
            "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "MY_GATEWAY_TOKEN,ANTHROPIC_CUSTOM_HEADERS",
            "MY_GATEWAY_TOKEN": "synthetic-provider-key",
            "ANTHROPIC_CUSTOM_HEADERS": (
                "x-databricks-use-coding-agent-mode: true\n"
                "Databricks-Custom-Coding-Agent: claude-code"
            ),
            "UNRELATED_SHELL_SECRET": "unrelated-secret",
        },
    )
    monkeypatch.setattr(service.platform, "system", lambda: system)
    _capture_runs(monkeypatch)
    installed = service.enable_user_host_service(
        "https://example.com",
        environment=_build_host_daemon_env(server_url="https://example.com"),
    )

    contents = installed.path.read_bytes()
    if system == "Darwin":
        assert plistlib.loads(contents)["EnvironmentVariables"]["MY_GATEWAY_TOKEN"] == (
            "synthetic-provider-key"
        )
        assert plistlib.loads(contents)["EnvironmentVariables"]["ANTHROPIC_CUSTOM_HEADERS"] == (
            "x-databricks-use-coding-agent-mode: true\nDatabricks-Custom-Coding-Agent: claude-code"
        )
    else:
        assert b'Environment="MY_GATEWAY_TOKEN=synthetic-provider-key"' in contents
        unit_lines = [line for line in contents.decode().splitlines() if line]
        assert all(line.startswith("[") or "=" in line for line in unit_lines), unit_lines
        assert (
            'Environment="ANTHROPIC_CUSTOM_HEADERS=x-databricks-use-coding-agent-mode: true'
            '\\nDatabricks-Custom-Coding-Agent: claude-code"'
        ) in unit_lines
    assert b"unrelated-secret" not in contents
    assert installed.path.stat().st_mode & 0o777 == 0o600


def test_disable_systemd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    path = tmp_path / ".config/systemd/user/omnigent-host.service"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls = _capture_runs(monkeypatch)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["systemctl", "--user", "disable", "--now", "omnigent-host.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]


def test_host_service_rejects_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")

    with pytest.raises(service.HostServiceError, match="macOS and Linux"):
        service.enable_user_host_service(None, environment={})


def test_service_entry_maps_fatal_host_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.cli import cli
    from omnigent.host import HOST_FATAL_EXIT_CODE, service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--local"])

    def _fatal(**kwargs: object) -> None:
        raise SystemExit(HOST_FATAL_EXIT_CODE)

    monkeypatch.setattr(cli, "main", _fatal)

    assert service_entry.main() == 0


def test_service_entry_waits_while_another_daemon_serves_the_workspace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A service host next to another URL's daemon for its workspace waits.

    Starting would be refused, and the service manager would restart the host
    every few seconds; it starts once the other daemon is gone instead.
    """
    from types import SimpleNamespace

    from omnigent import cli as cli_module
    from omnigent.host import service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--server", "https://ws.example.com"])
    monkeypatch.setattr(cli_module, "_resolve_host_server", lambda server: server)
    sibling = SimpleNamespace(pid=4242, target="https://other.example.com/api/2.0/omnigent")
    answers = [sibling, sibling, None]
    monkeypatch.setattr(cli_module, "_same_workspace_daemon", lambda _url: answers.pop(0))
    sleeps: list[float] = []
    monkeypatch.setattr(service_entry.time, "sleep", sleeps.append)
    hosts: list[list[str]] = []
    monkeypatch.setattr(cli_module.cli, "main", lambda **kwargs: hosts.append(kwargs["args"]))

    assert service_entry.main() == 0

    assert sleeps == [service_entry._STANDBY_POLL_S] * 2
    assert hosts == [["host", "--server", "https://ws.example.com", "--non-interactive"]]
    assert capsys.readouterr().err.count("waiting until it stops") == 1


def test_service_entry_local_mode_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent import cli as cli_module
    from omnigent.host import service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--local"])

    def _unexpected(_url: str) -> None:
        raise AssertionError("local mode has no workspace to wait for")

    monkeypatch.setattr(cli_module, "_same_workspace_daemon", _unexpected)
    hosts: list[list[str]] = []
    monkeypatch.setattr(cli_module.cli, "main", lambda **kwargs: hosts.append(kwargs["args"]))

    assert service_entry.main() == 0
    assert hosts == [["host", "--server", "", "--non-interactive"]]


def test_starts_at_boot_needs_an_enabled_unit_and_linger_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("USER", "dev")
    monkeypatch.setattr(service, "SYSTEMD_LINGER_DIR", tmp_path / "linger")
    unit_dir = tmp_path / "config" / "systemd" / "user"
    assert service.starts_at_boot() is False  # no unit at all
    unit_dir.mkdir(parents=True)
    (unit_dir / service.SYSTEMD_UNIT).write_text("[Unit]\n")
    (unit_dir / "default.target.wants").mkdir()
    (unit_dir / "default.target.wants" / service.SYSTEMD_UNIT).write_text("")
    assert service.starts_at_boot() is False  # enabled, but starts only at login
    (tmp_path / "linger").mkdir()
    (tmp_path / "linger" / "dev").write_text("")
    assert service.starts_at_boot() is True


def test_starts_at_boot_is_unknown_off_macos_and_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")
    assert service.starts_at_boot() is None
