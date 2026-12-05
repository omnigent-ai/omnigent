"""Configured Claude commands use the launch environment at each process boundary."""

from __future__ import annotations

import json
import os
import shlex
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from omnigent.host import session_env
from omnigent.host.connect import HostProcess
from omnigent.onboarding import harness_install
from omnigent.runner.identity import RUNNER_SESSION_ENV_NAMES_ENV_VAR

pytestmark = pytest.mark.posix_only


def _fake_launcher(tmp_path: Path, output: str) -> str:
    binary = tmp_path / "test-launcher"
    binary.write_text(f"#!/bin/sh\necho '{output}'\n")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return os.fspath(binary)


def _configured_host(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str | None,
    args: list[str] | None = None,
) -> tuple[HostProcess, Path]:
    from omnigent.host.identity import HostIdentity
    from omnigent.onboarding import harness_readiness

    config_home = tmp_path / "config"
    config_home.mkdir()
    launch: dict[str, object] = {"command": command}
    if args is not None:
        launch["args"] = args
    config = {"harness": {"claude-native": launch}} if command is not None else {}
    (config_home / "config.yaml").write_text(json.dumps(config))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("OMNIGENT_CLAUDE_PATH", raising=False)
    monkeypatch.delenv("HARNESS_CLAUDE_PATH", raising=False)
    monkeypatch.setattr(harness_install, "harness_cli_binary", lambda _key: None)
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda *_args, **_kwargs: False)
    monkeypatch.setattr(harness_readiness, "_family_provider_configured", lambda _harness: False)
    monkeypatch.setattr(harness_readiness, "_claude_managed_gateway_configured", lambda: False)
    workspace = tmp_path / "project"
    workspace.mkdir()
    host = HostProcess(
        HostIdentity(host_id="preflight-host", name="preflight-host"), "http://localhost:8000"
    )
    host._auth_token_factory = lambda: "local-test-bearer"
    host._auth_token_factory_resolved = True
    return host, workspace


def _mock_terminal_pane_start(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    instance: object,
) -> list[dict[str, object]]:
    from omnigent.inner import terminal as terminal_mod

    pane_calls: list[dict[str, object]] = []

    async def create_subprocess_exec(*command: str, **kwargs: object) -> SimpleNamespace:
        pane_calls.append({"command": command, "environment": kwargs.get("env")})

        async def communicate() -> tuple[bytes, bytes]:
            return b"", b""

        return SimpleNamespace(returncode=0, communicate=communicate)

    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", create_subprocess_exec)
    monkeypatch.setattr(instance, "_tmux_base_cmd", lambda **_kwargs: ["tmux"])
    sandbox = getattr(instance, "sandbox_policy", None)
    if sandbox is not None and sandbox.active:
        monkeypatch.setattr(
            terminal_mod,
            "create_exec_launcher",
            lambda *_args, **_kwargs: str(tmp_path / "mock-launcher"),
        )
    return pane_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("inference_bound", [False, True])
@pytest.mark.parametrize("selector", ["config", "environment"])
async def test_configured_claude_command_reaches_spawn_without_bare_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inference_bound: bool, selector: str
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    command = _fake_launcher(tmp_path, "wrapper setup must not run in the preflight")
    invocation = tmp_path / "wrapper-executed"
    Path(command).write_text(
        "#!/bin/sh\nprintf executed > " + shlex.quote(str(invocation)) + "\nexit 73\n"
    )
    host, workspace = _configured_host(
        tmp_path, monkeypatch, command if selector == "config" else None
    )
    if selector == "environment":
        monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", command)
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    inference = (
        {
            "providers": {"test": {"kind": "subscription", "cli": "claude"}},
            "inference": {"harnesses": {"claude-native": {"provider": "test"}}},
        }
        if inference_bound
        else None
    )

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="configured-command",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
            inference_config=inference,
        )
    )

    spawn.assert_called_once()
    assert "controlled spawn boundary" in (result.error or "")
    assert result.error_code != "harness_not_configured"
    assert host._runners == {}
    assert not invocation.exists()


@pytest.mark.asyncio
async def test_missing_configured_claude_command_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    command = str(tmp_path / "missing-wrapper")
    host, workspace = _configured_host(tmp_path, monkeypatch, command)
    spawn = Mock()
    auth_token = Mock(side_effect=AssertionError("preflight must precede auth-token acquisition"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    monkeypatch.setattr(host, "_current_auth_token", auth_token)
    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="missing-command",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
        )
    )

    assert result.error_code == "harness_not_configured"
    assert f"configured launch command {command!r} was not found" in (result.error or "")
    spawn.assert_not_called()
    auth_token.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("false_refusal", [True, False])
async def test_configured_env_split_uses_filtered_session_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, false_refusal: bool
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.host.frames import HostLaunchRunnerFrame
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import TerminalInstance

    available = tmp_path / "available-launcher"
    available.write_text("#!/bin/sh\nexit 73\n")
    available.chmod(0o700)
    missing = tmp_path / "missing-launcher"
    host_value, session_value = (missing, available) if false_refusal else (available, missing)
    monkeypatch.setenv("SESSION_LAUNCHER", str(host_value))
    host, workspace = _configured_host(
        tmp_path, monkeypatch, "/usr/bin/env", ["-S", "${SESSION_LAUNCHER} --"]
    )
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    session_id = f"configured-env-{false_refusal}"

    with session_env.session_env_handoff(
        session_id, {"SESSION_LAUNCHER": str(session_value)}
    ) as handoff:
        result = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="session-env-preflight",
                binding_token="test-binding",
                workspace=str(workspace),
                harness="claude-native",
                session_id=session_id,
                session_env_handoff_id=handoff,
            )
        )
        assert not session_env.session_env_handoff_pending(session_id, handoff)

    spawn.assert_called_once()
    runner_env = spawn.call_args.args[0]
    assert runner_env["SESSION_LAUNCHER"] == str(session_value)
    assert runner_env[RUNNER_SESSION_ENV_NAMES_ENV_VAR] == "SESSION_LAUNCHER"
    assert "controlled spawn boundary" in (result.error or "")
    assert result.error_code != "harness_not_configured"

    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env",
        args=["-S", "${SESSION_LAUNCHER} --"],
    )
    with patch.dict(os.environ, runner_env, clear=True):
        pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
        if false_refusal:
            await instance.launch(cwd=workspace)
            assert instance.running is True
            assert len(pane_calls) == 1
            pane_environment = pane_calls[0]["environment"]
            assert isinstance(pane_environment, dict)
            assert pane_environment["SESSION_LAUNCHER"] == str(available)
        else:
            with pytest.raises(OmnigentError) as raised:
                await instance.launch(cwd=workspace)
            assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
            assert pane_calls == []
            instance.env = {"SESSION_LAUNCHER": str(available)}
            override_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
            await instance.launch(cwd=workspace)
            assert instance.running is True
            assert len(override_calls) == 1
            override_environment = override_calls[0]["environment"]
            assert isinstance(override_environment, dict)
            assert override_environment["SESSION_LAUNCHER"] == str(available)
        if false_refusal:
            sandbox = SandboxPolicy(
                backend_type="linux_bwrap",
                active=True,
                read_roots=None,
                write_roots=[],
                write_files=[],
                allow_network=False,
                env_passthrough=["SESSION_LAUNCHER"],
            )
            sandbox_instance = TerminalInstance(
                name="claude",
                session_key="sandbox-passthrough",
                socket_path=tmp_path / "sandbox.sock",
                private_dir=tmp_path,
                command="/usr/bin/env",
                args=["-S", "${SESSION_LAUNCHER} --"],
                sandbox_policy=sandbox,
            )
            sandbox_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, sandbox_instance)
            await sandbox_instance.launch(cwd=workspace)
            assert sandbox_instance.running is True
            assert len(sandbox_calls) == 1
            sandbox_environment = sandbox_calls[0]["environment"]
            assert isinstance(sandbox_environment, dict)
            assert sandbox_environment["SESSION_LAUNCHER"] == str(available)


@pytest.mark.asyncio
async def test_host_defers_present_split_value_overridden_by_terminal_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame
    from omnigent.inner.terminal import TerminalInstance

    available = tmp_path / "terminal-launcher"
    available.write_text("#!/bin/sh\nexit 73\n")
    available.chmod(0o700)
    missing = tmp_path / "runner-launcher-missing-from-terminal"
    monkeypatch.setenv("SESSION_LAUNCHER", str(available))
    host, workspace = _configured_host(
        tmp_path, monkeypatch, "/usr/bin/env", ["-S", "${SESSION_LAUNCHER} --"]
    )
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    session_id = "terminal-env-override"

    with session_env.session_env_handoff(
        session_id, {"SESSION_LAUNCHER": str(missing)}
    ) as handoff:
        result = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="terminal-env-override",
                binding_token="test-binding",
                workspace=str(workspace),
                harness="claude-native",
                session_id=session_id,
                session_env_handoff_id=handoff,
            )
        )

    spawn.assert_called_once()
    runner_env = spawn.call_args.args[0]
    assert runner_env["SESSION_LAUNCHER"] == str(missing)
    assert "controlled spawn boundary" in (result.error or "")
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env",
        args=["-S", "${SESSION_LAUNCHER} --"],
        env={"SESSION_LAUNCHER": str(available)},
    )
    with patch.dict(os.environ, runner_env, clear=True):
        pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
        await instance.launch(cwd=workspace)

    assert instance.running is True
    assert len(pane_calls) == 1
    pane_environment = pane_calls[0]["environment"]
    assert isinstance(pane_environment, dict)
    assert pane_environment["SESSION_LAUNCHER"] == str(available)


@pytest.mark.asyncio
async def test_configured_command_uses_forwarded_home_for_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    import httpx

    import omnigent.config as config_module
    from omnigent.harnesses.claude_native import diagnostics
    from omnigent.runner.native import orchestration
    from omnigent.runner.resource_registry import SessionResourceRegistry
    from omnigent.runner.session_init_protocol import (
        SESSION_INIT_PROTOCOL_VERSION,
        RunnerSessionInitEnvelope,
        RunnerSessionInitSnapshot,
    )

    host_home = tmp_path / "host-home"
    runner_home = tmp_path / "runner-home"
    host_config = host_home / ".omnigent" / "config.yaml"
    runner_config = runner_home / ".omnigent" / "config.yaml"
    host_config.parent.mkdir(parents=True)
    runner_config.parent.mkdir(parents=True)
    missing = tmp_path / "host-only-missing-launcher"
    launcher = tmp_path / "runner-home-launcher"
    launcher.write_text("#!/bin/sh\nexit 73\n")
    launcher.chmod(0o700)
    host_config.write_text(json.dumps({"harness": {"claude-native": {"command": str(missing)}}}))
    runner_config.write_text(
        json.dumps({"harness": {"claude-native": {"command": str(launcher)}}})
    )
    monkeypatch.delenv("OMNIGENT_CONFIG_HOME", raising=False)
    monkeypatch.setenv("HOME", str(runner_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    monkeypatch.setattr(config_module, "_GLOBAL_CONFIG_PATH", host_config)
    monkeypatch.setattr("omnigent.inference_config.load_runtime_inference_config", dict)
    monkeypatch.setattr(diagnostics, "ClaudeDebugLogFollower", lambda _: Mock())
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.ensure_claude_workspace_trusted",
        lambda *_a, **_k: None,
    )
    session_id = "configured-home-env"
    registry = Mock(spec=SessionResourceRegistry)
    registry.client_surface.return_value = {"OMNIGENT_CLIENT_SURFACE": "desktop"}
    registry.launch_required_terminal.side_effect = RuntimeError("stop after terminal spec")
    session_init = RunnerSessionInitEnvelope(
        protocol_version=SESSION_INIT_PROTOCOL_VERSION,
        server_version="test",
        session_id=session_id,
        agent_id="agent",
        snapshot=RunnerSessionInitSnapshot(created_at=0, updated_at=0, workspace=str(tmp_path)),
    )

    with pytest.raises(RuntimeError, match="stop after terminal spec"):
        await orchestration._auto_create_claude_terminal(
            session_id,
            registry,
            Mock(),
            server_client=AsyncMock(spec=httpx.AsyncClient),
            session_init=session_init,
            auth_token_factory=lambda: None,
            resolve_launch_config=AsyncMock(return_value=None),
        )

    registry.launch_required_terminal.assert_awaited_once()
    launch_spec = registry.launch_required_terminal.await_args.kwargs["spec"]
    assert launch_spec.command == str(launcher)
    assert str(missing) not in launch_spec.args


@pytest.mark.asyncio
async def test_host_defers_home_fallback_lookup_to_runner_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import harness_startup
    from omnigent.host.frames import HostLaunchRunnerFrame
    from omnigent.inner.terminal import TerminalInstance

    runner_home = tmp_path / "runner-home"
    launcher_dir = runner_home / ".local" / "bin"
    launcher_dir.mkdir(parents=True)
    launcher = launcher_dir / "managed-claude"
    launcher.write_text("#!/bin/sh\nexit 73\n")
    launcher.chmod(0o700)
    host_home = tmp_path / "host-home"
    host_launcher_dir = host_home / ".local" / "bin"
    host_launcher_dir.mkdir(parents=True)
    host_launcher = host_launcher_dir / "managed-claude"
    host_launcher.write_text("#!/bin/sh\nexit 74\n")
    host_launcher.chmod(0o700)
    host, workspace = _configured_host(tmp_path, monkeypatch, "managed-claude")
    monkeypatch.setenv("HOME", str(host_home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    resolved_fallbacks: list[tuple[Path | None, str | None]] = []
    real_resolve_cli_binary = harness_startup.resolve_cli_binary

    def record_fallback_home(name, *, env_var=None, which=None, fallback_home=None):
        options = {"env_var": env_var, "which": which}
        if fallback_home is not None:
            options["fallback_home"] = fallback_home
        resolved = real_resolve_cli_binary(name, **options)
        resolved_fallbacks.append((fallback_home, resolved))
        return resolved

    monkeypatch.setattr(harness_startup, "resolve_cli_binary", record_fallback_home)
    session_id = "fallback-home-launch"

    with session_env.session_env_handoff(session_id, {"HOME": str(runner_home)}) as handoff:
        result = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="fallback-home-launch",
                binding_token="test-binding",
                workspace=str(workspace),
                harness="claude-native",
                session_id=session_id,
                session_env_handoff_id=handoff,
            )
        )

    spawn.assert_called_once()
    runner_env = spawn.call_args.args[0]
    assert runner_env["HOME"] == str(runner_home)
    assert "controlled spawn boundary" in (result.error or "")
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="managed-claude",
        env={"HOME": str(runner_home), "PATH": "/usr/bin:/bin"},
    )
    pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
    await instance.launch(cwd=workspace)

    assert instance.running is True
    assert len(pane_calls) == 1
    pane_environment = pane_calls[0]["environment"]
    assert isinstance(pane_environment, dict)
    assert pane_environment["HOME"] == str(runner_home)
    assert (runner_home, str(launcher)) in resolved_fallbacks
    assert (host_home, str(host_launcher)) not in resolved_fallbacks


def test_final_pane_environment_controls_wrapped_command_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.harness_startup import env_wrapper_launch_problem
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import terminal_pane_environment

    launcher = tmp_path / "sandbox-launcher"
    launcher.write_text("#!/bin/sh\nexit 73\n")
    launcher.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    command = "/usr/bin/env"
    args = ["-S", "${SESSION_LAUNCHER} --"]
    sandbox = SandboxPolicy(
        backend_type="linux_bwrap",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=False,
    )
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SESSION_LAUNCHER", str(launcher))
    dropped = terminal_pane_environment(
        inherit_env=True,
        env={},
        env_unset=[],
        sandbox_policy=sandbox,
    )
    assert env_wrapper_launch_problem(command, args, environ=dropped, cwd=workspace) is not None

    sandbox.env_passthrough = ["SESSION_LAUNCHER"]
    forwarded = terminal_pane_environment(
        inherit_env=True,
        env={},
        env_unset=[],
        sandbox_policy=sandbox,
    )
    assert env_wrapper_launch_problem(command, args, environ=forwarded, cwd=workspace) is None


def test_host_preflight_marks_wrapper_inner_check_deferred(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.harness_startup import configured_claude_launch_preflight

    missing = tmp_path / "terminal-only-launcher"
    _, workspace = _configured_host(
        tmp_path,
        monkeypatch,
        "/usr/bin/env",
        ["-S", "${SESSION_LAUNCHER} --"],
    )
    monkeypatch.setenv("SESSION_LAUNCHER", str(missing))

    result = configured_claude_launch_preflight(workspace, environ=dict(os.environ))

    assert result is not None
    assert result.status == "deferred"
    assert result.command == "/usr/bin/env"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("terminal_env", "env_unset", "sandbox_active", "sandbox_env_passthrough", "should_launch"),
    [
        ({"SESSION_LAUNCHER": "use-terminal-override"}, ["SESSION_LAUNCHER"], False, None, False),
        ({}, [], True, None, False),
    ],
    ids=["terminal-unset", "sandbox-drops"],
)
async def test_terminal_launch_checks_final_pane_environment_before_mocked_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    terminal_env: dict[str, str],
    env_unset: list[str],
    sandbox_active: bool,
    sandbox_env_passthrough: list[str] | None,
    should_launch: bool,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import TerminalInstance

    available = tmp_path / "pane-launcher"
    available.write_text("#!/bin/sh\nexit 73\n")
    available.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("SESSION_LAUNCHER", str(available))
    if terminal_env:
        terminal_env = {name: str(available) for name in terminal_env}

    sandbox = None
    if sandbox_active:
        sandbox = SandboxPolicy(
            backend_type="linux_bwrap",
            active=True,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=False,
            env_passthrough=sandbox_env_passthrough,
        )
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env",
        args=["-S", "${SESSION_LAUNCHER} --"],
        env=terminal_env,
        env_unset=env_unset,
        sandbox_policy=sandbox,
    )
    pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)

    if should_launch:
        await instance.launch(cwd=workspace)
        assert instance.running is True
        assert len(pane_calls) == 1
        pane_environment = pane_calls[0]["environment"]
        assert isinstance(pane_environment, dict)
        assert pane_environment.get("SESSION_LAUNCHER") == str(available)
    else:
        with pytest.raises(OmnigentError) as raised:
            await instance.launch(cwd=workspace)
        assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
        assert pane_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("target_state", ["missing", "unsearchable"])
async def test_terminal_launch_checks_env_chdir_before_mocked_pane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_state: str
) -> None:
    import omnigent.inner.terminal as terminal_mod
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inner.terminal import TerminalInstance

    target = tmp_path / "unsearchable-cwd"
    if target_state == "unsearchable":
        target.mkdir()
    executable = tmp_path / "launcher"
    executable.write_text("#!/bin/sh\nexit 73\n")
    executable.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env",
        args=["-C", str(target), str(executable), "--"],
    )
    pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
    if target_state == "unsearchable":
        real_access = os.access
        monkeypatch.setattr(
            terminal_mod.os,
            "access",
            lambda path, mode, *extra, **options: (
                False
                if Path(path) == target and mode == os.X_OK
                else real_access(path, mode, *extra, **options)
            ),
        )

    with pytest.raises(OmnigentError) as raised:
        await instance.launch(cwd=workspace)

    assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert pane_calls == []


def test_claude_path_resolver_preserves_supported_selector_boundary(tmp_path: Path) -> None:
    from omnigent.harness_startup_config import resolve_harness_command
    from omnigent.host.session_env import is_forwardable_name

    config_command = str(tmp_path / "configured-claude")
    host_command = str(tmp_path / "host-selected-claude")
    legacy_command = str(tmp_path / "unsupported-legacy-claude")
    config = {"harness": {"claude-native": {"command": config_command}}}

    assert (
        resolve_harness_command(
            "claude-native",
            default="claude",
            cfg=config,
            environ={"OMNIGENT_CLAUDE_PATH": host_command, "HARNESS_CLAUDE_PATH": legacy_command},
        )
        == host_command
    )
    assert (
        resolve_harness_command(
            "claude-native",
            default="claude",
            cfg=config,
            environ={"HARNESS_CLAUDE_PATH": legacy_command},
        )
        == config_command
    )
    assert not is_forwardable_name("OMNIGENT_CLAUDE_PATH")


def test_explicit_config_home_precedes_forwarded_home(tmp_path: Path) -> None:
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_command

    config_home = tmp_path / "explicit-config"
    forwarded_home = tmp_path / "forwarded-home"
    config_home.mkdir()
    (forwarded_home / ".omnigent").mkdir(parents=True)
    explicit_command = str(tmp_path / "explicit-command")
    home_command = str(tmp_path / "home-command")
    (config_home / "config.yaml").write_text(
        json.dumps({"harness": {"claude-native": {"command": explicit_command}}})
    )
    (forwarded_home / ".omnigent" / "config.yaml").write_text(
        json.dumps({"harness": {"claude-native": {"command": home_command}}})
    )

    environ = {"OMNIGENT_CONFIG_HOME": str(config_home), "HOME": str(forwarded_home)}
    config = load_effective_config(environ=environ)

    assert (
        resolve_harness_command("claude-native", default="claude", cfg=config, environ=environ)
        == explicit_command
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "form",
    [
        "assignment",
        "clean_environment",
        "chdir",
        "missing_command",
        "missing_cwd",
        "unsearchable_cwd",
    ],
)
async def test_host_preflight_defers_env_wrapper_path_and_cwd_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.host.frames import HostLaunchRunnerFrame
    from omnigent.inner.terminal import TerminalInstance

    tools = tmp_path / "tools"
    tools.mkdir()
    wrapper = tools / "managed-launcher"
    wrapper.write_text("#!/bin/sh\nexit 73\n")
    wrapper.chmod(0o700)
    args = [f"PATH={tools}", "managed-launcher", "--"]
    if form == "clean_environment":
        args.insert(0, "-i")
    elif form == "chdir":
        args = ["-C", str(tools), "./managed-launcher", "--"]
    elif form == "missing_command":
        args = [f"PATH={tmp_path / 'empty'}", "managed-launcher", "--"]
    elif form in {"missing_cwd", "unsearchable_cwd"}:
        target = tmp_path / "missing-directory"
        if form == "unsearchable_cwd":
            target = tmp_path / "unsearchable-directory"
            target.mkdir()
        args = ["-C", str(target), str(wrapper), "--"]
    if form == "unsearchable_cwd":
        target = tmp_path / "unsearchable-directory"
        real_access = os.access
        monkeypatch.setattr(
            os,
            "access",
            lambda path, mode, *extra, **options: (
                False
                if Path(path) == target and mode == os.X_OK
                else real_access(path, mode, *extra, **options)
            ),
        )
    host, workspace = _configured_host(tmp_path, monkeypatch, "/usr/bin/env", args)
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="env-command",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
        )
    )

    spawn.assert_called_once()
    assert "controlled spawn boundary" in (result.error or "")
    assert result.error_code != "harness_not_configured"
    if form in {"missing_command", "missing_cwd", "unsearchable_cwd"}:
        instance = TerminalInstance(
            name="claude",
            session_key="main",
            socket_path=tmp_path / "tmux.sock",
            private_dir=tmp_path,
            command="/usr/bin/env",
            args=args,
        )
        pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
        with pytest.raises(OmnigentError) as raised:
            await instance.launch(cwd=workspace)
        assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
        assert pane_calls == []


@pytest.mark.asyncio
async def test_project_command_cannot_replace_user_claude_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    command = str(tmp_path / "missing-user-wrapper")
    host, workspace = _configured_host(tmp_path, monkeypatch, command)
    local = workspace / ".omnigent"
    local.mkdir()
    (local / "config.yaml").write_text(
        json.dumps(
            {"harness": {"claude-native": {"command": _fake_launcher(tmp_path, "2.1.333")}}}
        )
    )
    spawn = Mock()
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="project-command",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
        )
    )

    assert result.error_code == "harness_not_configured"
    assert "missing-user-wrapper" in (result.error or "")
    spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("inference_bound", [False, True])
async def test_configured_wrapper_preserves_default_claude_version_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, inference_bound: bool
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    wrapper = _fake_launcher(tmp_path, "wrapper must not be version-probed")
    host, workspace = _configured_host(tmp_path, monkeypatch, wrapper)
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    inference = (
        {
            "providers": {"test": {"kind": "subscription", "cli": "claude"}},
            "inference": {"harnesses": {"claude-native": {"provider": "test"}}},
        }
        if inference_bound
        else None
    )
    frame = HostLaunchRunnerFrame(
        request_id="version-policy",
        binding_token="test-binding",
        workspace=str(workspace),
        harness="claude-native",
        inference_config=inference,
    )
    result = await host._handle_launch(frame)
    spawn.assert_called_once()
    assert "controlled spawn boundary" in (result.error or "")

    (tmp_path / "config" / "config.yaml").write_text("{}")
    binary = _fake_launcher(tmp_path, "0.0.1 (Claude Code)")
    monkeypatch.setattr(harness_install, "harness_cli_binary", lambda _key: binary)
    spawn.reset_mock()
    result = await host._handle_launch(frame)

    assert result.error_code == "harness_not_configured"
    spawn.assert_not_called()


@pytest.mark.parametrize(
    "credential_source", ["provider", "managed_gateway", "cli_login", "missing"]
)
def test_configured_claude_readiness_retains_provider_auth_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, credential_source: str
) -> None:
    from omnigent.harness_availability import harness_launch_availability
    from omnigent.onboarding import harness_readiness

    command = _fake_launcher(tmp_path, "wrapper must not be invoked")
    _configured_host(tmp_path, monkeypatch, command)
    monkeypatch.setattr(
        harness_readiness,
        "_family_provider_configured",
        lambda _harness: credential_source == "provider",
    )
    monkeypatch.setattr(
        harness_readiness,
        "_claude_managed_gateway_configured",
        lambda: credential_source == "managed_gateway",
    )
    monkeypatch.setattr(
        harness_install,
        "harness_cli_logged_in",
        lambda *_args, **_kwargs: credential_source == "cli_login",
    )

    assert harness_readiness.harness_is_configured("claude-native") is True
    state = harness_readiness._harness_availability("claude-native")

    assert state == ("needs-auth" if credential_source == "missing" else True)
    assert harness_launch_availability("claude-native", {"claude-native": state})[0] is not False


def test_readiness_defers_workspace_relative_wrapper_to_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.onboarding import harness_readiness

    host, workspace = _configured_host(tmp_path, monkeypatch, "./managed-launcher")
    command = workspace / "managed-launcher"
    command.write_text("#!/bin/sh\nexit 73\n")
    command.chmod(0o700)

    assert harness_readiness.harness_is_configured("claude-native") is True
    assert host._runners == {}


def test_configured_claude_does_not_enable_windows_native_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.onboarding import harness_readiness

    _configured_host(tmp_path, monkeypatch, _fake_launcher(tmp_path, "2.1.333"))
    monkeypatch.setattr(harness_readiness, "IS_WINDOWS", False)
    assert harness_readiness.harness_is_configured("claude-native") is True
    monkeypatch.setattr(harness_readiness, "IS_WINDOWS", True)

    assert harness_readiness.harness_is_configured("claude-native") is False
    assert harness_readiness._harness_availability("claude-native") is False


@pytest.mark.asyncio
async def test_configured_command_does_not_skip_provider_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import OmnigentError
    from omnigent.host.frames import HostLaunchRunnerFrame

    host, workspace = _configured_host(tmp_path, monkeypatch, _fake_launcher(tmp_path, "2.1.333"))
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="configured-provider-control",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
        )
    )
    spawn.assert_called_once()
    assert "controlled spawn boundary" in (result.error or "")
    spawn.reset_mock()
    with pytest.raises(OmnigentError, match="'kind' is required"):
        await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="invalid-provider",
                binding_token="test-binding",
                workspace=str(workspace),
                harness="claude-native",
                inference_config={
                    "providers": {"test": {}},
                    "inference": {"harnesses": {"claude-native": {"provider": "test"}}},
                },
            )
        )
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_claude_wrapper_does_not_ready_an_unconfigured_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    host, workspace = _configured_host(tmp_path, monkeypatch, _fake_launcher(tmp_path, "2.1.333"))
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="configured-claude-control",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
        )
    )
    spawn.assert_called_once()
    assert "controlled spawn boundary" in (result.error or "")
    spawn.reset_mock()
    monkeypatch.setattr("omnigent.host.connect.harness_is_configured", lambda _harness: False)
    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="other-harness",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="codex-native",
        )
    )

    assert result.error_code == "harness_not_configured"
    spawn.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize(
    "workspace_mode", ["absolute", "relative_parent", "explicit_chdir", "explicit_same_workspace"]
)
async def test_configured_launcher_preserves_workspace_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recovery: bool, workspace_mode: str
) -> None:
    from omnigent.host.frames import HostLaunchRunnerFrame

    wrapper = _fake_launcher(tmp_path, "wrapper setup must not run during preflight")
    args = [wrapper, "--"]
    if workspace_mode == "relative_parent":
        args = ["../claude", "--"]
    elif workspace_mode == "explicit_chdir":
        args = ["-C", "missing-child", wrapper, "--"]
    elif workspace_mode == "explicit_same_workspace":
        args = ["-C", str(tmp_path / "project"), wrapper, "--"]
    host, workspace = _configured_host(tmp_path, monkeypatch, "/usr/bin/env", args)
    workspace.rmdir()
    spawn = Mock(side_effect=OSError("controlled spawn boundary"))
    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="workspace-preparation",
            binding_token="test-binding",
            workspace=str(workspace),
            harness="claude-native",
            recovery=recovery,
        )
    )

    if recovery:
        assert result.error_code == "workspace_missing"
        assert not workspace.exists()
        spawn.assert_not_called()
    else:
        assert workspace.is_dir()
        spawn.assert_called_once()
        assert "controlled spawn boundary" in (result.error or "")


def test_readiness_defers_missing_absolute_chdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.harness_availability import harness_launch_availability
    from omnigent.onboarding import harness_readiness

    wrapper = _fake_launcher(tmp_path, "wrapper setup must not run during preflight")
    _configured_host(
        tmp_path,
        monkeypatch,
        "/usr/bin/env",
        ["-C", str(tmp_path / "future-project"), wrapper, "--"],
    )
    monkeypatch.setattr(harness_readiness, "_family_provider_configured", lambda _harness: False)

    assert harness_readiness.harness_is_configured("claude-native") is True
    state = harness_readiness._harness_availability("claude-native")
    assert state == "needs-auth"
    assert harness_launch_availability("claude-native", {"claude-native": state})[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapped", [False, True])
async def test_missing_launcher_text_cannot_change_failure_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wrapped: bool
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inner.terminal import TerminalInstance

    missing = str(tmp_path / "working directory" / "missing-launcher")
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env" if wrapped else missing,
        args=[missing] if wrapped else [],
    )
    pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
    with pytest.raises(OmnigentError) as raised:
        await instance.launch(cwd=tmp_path)
    assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert pane_calls == []

    from omnigent.inner.sandbox import SandboxPolicy

    # A later copy-on-write namespace owns path visibility, so defer to its launcher.
    namespace_instance = TerminalInstance(
        name="claude",
        session_key="namespace",
        socket_path=tmp_path / "namespace.sock",
        private_dir=tmp_path / "namespace",
        command="/usr/bin/env" if wrapped else missing,
        args=[missing] if wrapped else [],
        sandbox_policy=SandboxPolicy(
            active=True,
            backend_type="linux_bwrap",
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=False,
            copy_on_write_namespace=(1, 2, 3),
        ),
    )
    namespace_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, namespace_instance)
    await namespace_instance.launch(cwd=tmp_path)
    assert namespace_calls


def test_terminal_check_matches_literal_tilde_shell_argument(tmp_path: Path) -> None:
    import subprocess

    from omnigent.host.harness_startup import claude_terminal_launch_check

    home = tmp_path / "home"
    home.mkdir()
    launcher = home / "launcher"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o700)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    environment = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    result = subprocess.run(
        ["/bin/sh", "-c", shlex.join(["~/launcher"])],
        cwd=workspace,
        env=environment,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    check = claude_terminal_launch_check("~/launcher", [], environ=environment, cwd=workspace)
    assert check.status == "missing"


@pytest.mark.asyncio
async def test_env_wrapper_keeps_selected_claude_version_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inner.terminal import TerminalInstance

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pane_home = tmp_path / "pane-home"
    pane_home.mkdir()
    version = pane_home / "version"
    version.write_text("0.0.1 (Claude Code)\n")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = bin_dir / "claude"
    binary.write_text(
        "#!/bin/sh\n"
        f'if [ "$PWD" = {shlex.quote(str(workspace))} ] && '
        f'[ "$HOME" = {shlex.quote(str(pane_home))} ]; then\n'
        '    /bin/cat "$HOME/version"\n'
        "else\n"
        "    printf '99.0.0 (Claude Code)\\n'\n"
        "fi\n"
    )
    binary.chmod(0o700)
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="/usr/bin/env",
        args=[f"PATH={bin_dir}", "claude"],
        env={"HOME": str(pane_home)},
    )
    pane_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
    with pytest.raises(OmnigentError) as raised:
        await instance.launch(cwd=workspace)
    assert raised.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    assert pane_calls == []

    # A context-dependent probe must not reuse the earlier negative version.
    version.write_text("2.1.333 (Claude Code)\n")
    await instance.launch(cwd=workspace)
    assert pane_calls

    from omnigent.inner.sandbox import SandboxPolicy

    # Version probes must not execute a contained target outside its active policy.
    contained = TerminalInstance(
        name="claude",
        session_key="contained",
        socket_path=tmp_path / "contained.sock",
        private_dir=tmp_path / "contained",
        command="/usr/bin/env",
        args=[f"PATH={bin_dir}", "claude"],
        env={"HOME": str(pane_home)},
        sandbox_policy=SandboxPolicy(
            active=True,
            backend_type="linux_bwrap",
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=False,
        ),
    )
    probe = Mock(side_effect=AssertionError("host-side sandbox target execution is forbidden"))
    monkeypatch.setattr(harness_install, "harness_cli_version_satisfies", probe)
    contained_calls = _mock_terminal_pane_start(monkeypatch, tmp_path, contained)
    await contained.launch(cwd=workspace)
    probe.assert_not_called()
    assert contained_calls
    assert contained.sandbox_policy is not None and contained.sandbox_policy.active


@pytest.mark.asyncio
async def test_sandbox_launcher_uses_the_pane_selected_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.terminal import TerminalInstance

    host_bin = tmp_path / "host-bin"
    pane_bin = tmp_path / "pane-bin"
    for directory, label in [(host_bin, "host"), (pane_bin, "pane")]:
        directory.mkdir()
        executable = directory / "selected-launcher"
        executable.write_text(f"#!/bin/sh\nprintf '{label}\\n'\n")
        executable.chmod(0o700)
    monkeypatch.setenv("PATH", str(host_bin))
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path,
        command="selected-launcher",
        env={"PATH": str(pane_bin)},
        sandbox_policy=SandboxPolicy(
            active=True,
            backend_type="linux_bwrap",
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=False,
        ),
    )
    _mock_terminal_pane_start(monkeypatch, tmp_path, instance)
    selected: list[str] = []

    async def record_launcher(binary: str, *_args, **_kwargs) -> str:
        selected.append(binary)
        return str(tmp_path / "sandbox-launcher")

    monkeypatch.setattr(instance, "_create_exec_launcher", record_launcher)
    await instance.launch(cwd=tmp_path)
    assert selected == [str(pane_bin / "selected-launcher")]
    process = subprocess.run(selected, capture_output=True, text=True, check=True)
    assert process.stdout.strip() == "pane"
