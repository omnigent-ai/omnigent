"""Inherited Docker terminals borrow the session's engine and its lifetime."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.inner import terminal
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import docker_paths
from omnigent.sandbox.docker_policy import DockerPolicy
from omnigent.terminals import TerminalRegistry


@pytest.fixture
def primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(terminal, "IS_LINUX", True)
    monkeypatch.setattr(docker_paths, "docker_control_root", lambda: tmp_path / "controls")
    monkeypatch.setattr(
        "omnigent.sandbox.docker_policy.docker_control_root", lambda: tmp_path / "controls"
    )
    spec = OSEnvSpec(
        cwd=str(tmp_path),
        sandbox=OSEnvSandboxSpec(type="linux_bwrap", docker=True, write_paths=[str(tmp_path)]),
    )
    policy = SandboxPolicy("linux_bwrap", True, [tmp_path], [tmp_path], [], False, docker=True)
    environment = create_os_environment(spec, sandbox_policy=policy)
    assert isinstance(environment, CallerProcessOSEnvironment)
    client = tmp_path / "service/client"
    settings = {
        "DOCKER_HOST": f"unix://{client}/api.sock",
        "DOCKER_CONFIG": str(client / "config"),
        "DOCKER_BUILDKIT": "1",
    }
    service = Mock()
    service.prepare.return_value = (replace(policy, docker_client_dir=str(client)), settings)
    monkeypatch.setattr(environment._helper, "_docker_environment", service)
    monkeypatch.setattr(environment._helper, "_ensure_started_locked", Mock())
    monkeypatch.setattr(environment, "close", Mock(wraps=environment.close))
    monkeypatch.setattr(terminal, "_require_supported_tmux", lambda: None)
    monkeypatch.setattr(terminal.TerminalInstance, "_tmux", AsyncMock())
    try:
        yield environment, service, settings
    finally:
        environment.close()


@pytest.mark.parametrize("inherit", [None, "inherit"])
async def test_inherited_terminal_borrows_docker_without_owning_primary(
    primary, monkeypatch: pytest.MonkeyPatch, inherit
) -> None:
    environment, service, settings = primary
    factory = Mock(
        side_effect=AssertionError("Inherited Docker must not create another environment")
    )
    monkeypatch.setattr(terminal, "create_os_environment", factory)

    async def launch(instance, **_kwargs):
        instance.running = True

    monkeypatch.setattr(terminal.TerminalInstance, "launch", launch)
    monkeypatch.setattr(terminal.TerminalInstance, "is_alive", AsyncMock(return_value=True))
    registry = TerminalRegistry()
    registry.environment_resolver = Mock(return_value=environment)
    instance = await registry.launch(
        "session", "shell", "main", TerminalEnvSpec(os_env=inherit), parent_os_env=environment.spec
    )
    try:
        registry.environment_resolver.assert_called_once_with("session", environment.spec)
        assert instance.os_env is environment
        assert instance.socket_path.parent == docker_paths.docker_control_root()
        assert not instance.socket_path.is_relative_to(instance.private_dir)
        assert instance.env == settings
        assert instance.sandbox_policy.docker_client_dir == str(environment.cwd / "service/client")
        assert instance.private_dir.resolve() in instance.sandbox_policy.write_roots
        assert instance.socket_path.resolve() in instance.sandbox_policy.deny_unix_socket_paths
        assert environment.sandbox.docker_client_dir is None
        assert instance.private_dir.resolve() not in environment.sandbox.write_roots
        environment._helper._ensure_started_locked.assert_called_once()
        service.prepare.assert_called_once()
        factory.assert_not_called()
    finally:
        await registry.close("session", "shell", "main")
    environment.close.assert_not_called()
    service.close.assert_not_called()
    assert not instance.private_dir.exists()
    assert not instance.socket_path.exists()


@pytest.mark.parametrize("failure", ["preparation", "launch"])
async def test_failed_inherited_terminal_does_not_close_primary(
    primary, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    environment, service, _settings = primary
    if failure == "preparation":
        service.prepare.side_effect = OSError("engine unavailable")
    else:
        monkeypatch.setattr(
            terminal.TerminalInstance, "launch", AsyncMock(side_effect=OSError("spawn failed"))
        )
    registry = TerminalRegistry()
    registry.environment_resolver = Mock(return_value=environment)
    with pytest.raises(OSError, match=r"engine unavailable|spawn failed"):
        await registry.launch(
            "session", "shell", "main", TerminalEnvSpec(), parent_os_env=environment.spec
        )
    environment.close.assert_not_called()
    service.close.assert_not_called()
    assert registry.active_conversation_ids() == []


@pytest.mark.parametrize("independent", ["explicit", "fork", "cwd_override", "sandbox_override"])
async def test_terminal_policy_overrides_keep_their_own_environment(
    primary, monkeypatch: pytest.MonkeyPatch, independent: str
) -> None:
    environment, service, _settings = primary
    owned = Mock(sandbox=environment.sandbox)
    factory = Mock(return_value=owned)
    monkeypatch.setattr(terminal, "create_os_environment", factory)
    spec = TerminalEnvSpec(
        os_env=environment.spec if independent == "explicit" else None,
        allow_cwd_override=True,
        allow_sandbox_override=True,
    )
    created = terminal.create_terminal_instance(
        "shell",
        "main",
        spec,
        parent_os_env_spec=replace(environment.spec, fork=independent == "fork"),
        parent_environment=environment,
        cwd_override=str(environment.cwd / "subdirectory")
        if independent == "cwd_override"
        else None,
        sandbox_override="linux_bwrap" if independent == "sandbox_override" else None,
    )
    await created.instance.close()
    assert created.instance.os_env is owned
    factory.assert_called_once()
    assert factory.call_args.kwargs.get("sandbox_policy") is None
    owned.close.assert_called_once()
    environment.close.assert_not_called()
    service.prepare.assert_not_called()


@pytest.mark.parametrize("override", ["cwd_override", "sandbox_override"])
async def test_overridden_terminal_does_not_resolve_the_parent_owner(
    primary, monkeypatch: pytest.MonkeyPatch, override: str
) -> None:
    environment, _service, _settings = primary
    registry = TerminalRegistry()
    registry.environment_resolver = Mock(
        side_effect=AssertionError("Must not borrow parent policy")
    )
    factory = Mock(side_effect=OSError("independent environment requested"))
    monkeypatch.setattr(terminal, "create_os_environment", factory)
    with pytest.raises(OSError, match="independent environment requested"):
        await registry.launch(
            "session",
            "shell",
            "main",
            TerminalEnvSpec(allow_cwd_override=True, allow_sandbox_override=True),
            parent_os_env=environment.spec,
            **{
                override: str(environment.cwd / "subdirectory")
                if override == "cwd_override"
                else "linux_bwrap"
            },
        )
    registry.environment_resolver.assert_not_called()
    factory.assert_called_once()


async def test_inherited_docker_terminal_requires_a_session_owner(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="session resource registry"):
        await TerminalRegistry().launch(
            "session",
            "shell",
            "main",
            TerminalEnvSpec(),
            parent_os_env=OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True)),
        )


async def test_linux_terminals_without_docker_reserve_controls_before_launch(
    primary, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, _service, _settings = primary
    policy = replace(environment.sandbox, docker=False)
    owned = Mock(sandbox=policy)
    monkeypatch.setattr(terminal, "create_os_environment", Mock(return_value=owned))
    created = terminal.create_terminal_instance(
        "shell",
        "main",
        TerminalEnvSpec(os_env=replace(environment.spec, sandbox=OSEnvSandboxSpec(docker=False))),
    )
    try:
        socket_path = created.instance.socket_path
        assert socket_path.parent == docker_paths.docker_control_root()
        admission = DockerPolicy(environment.sandbox, environment.cwd)
        for source in (socket_path, socket_path.parent, socket_path.parent.parent):
            with pytest.raises(ValueError, match="control paths"):
                admission.bind(str(source), "/control", False)
        socket_path.touch()
    finally:
        await created.instance.close()
    assert not socket_path.exists()


@pytest.mark.parametrize("returncode", [0, 1])
def test_orphan_sweep_reaps_reserved_socket_or_preserves_failed_cleanup(
    primary, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    instance_dir = tmp_path / "omnigent-terminal-orphan"
    instance_dir.mkdir()
    terminal.owner_claim.write_owner_claim(instance_dir)
    socket_path = terminal._terminal_socket_path(instance_dir, reserve=True)
    socket_path.touch()
    monkeypatch.setattr(terminal, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal.owner_claim, "owner_is_gone", lambda *_args, **_kwargs: True)
    kill = Mock(return_value=Mock(returncode=returncode, stderr=b"cleanup failed"))
    monkeypatch.setattr(terminal.subprocess, "run", kill)
    assert terminal.reap_orphaned_terminals() == (1 if returncode == 0 else 0)
    assert kill.call_args.args[0] == ["tmux", "-S", str(socket_path), "kill-server"]
    assert socket_path.exists() == (returncode != 0)
    assert instance_dir.exists() == (returncode != 0)
