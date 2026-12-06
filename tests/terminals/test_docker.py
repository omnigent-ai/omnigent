"""Inherited Docker terminals borrow the session's engine and its lifetime."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.inner import terminal
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import CallerProcessOSEnvironment, create_os_environment
from omnigent.inner.sandbox import SandboxPolicy
from omnigent.sandbox import docker_paths
from omnigent.sandbox.docker_policy import DockerPolicy
from omnigent.terminals import TerminalRegistry


@pytest.fixture
def primary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(terminal, "IS_LINUX", True)
    monkeypatch.setattr(terminal, "_short_terminal_socket_path", lambda path: path)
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
    environment._helper._proc = Mock(poll=Mock(return_value=None))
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
        assert environment._helper._docker_borrowers == 1
        service.prepare.assert_called_once()
        factory.assert_not_called()
    finally:
        await registry.close("session", "shell", "main")
    environment.close.assert_not_called()
    service.close.assert_not_called()
    assert environment._helper._docker_borrowers == 0
    assert not instance.private_dir.exists()
    assert not instance.socket_path.exists()


@pytest.mark.parametrize("failure", ["preparation", "construction", "launch", "cancellation"])
async def test_failed_inherited_terminal_does_not_close_primary(
    primary, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    environment, service, _settings = primary
    if failure == "preparation":
        service.prepare.side_effect = OSError("engine unavailable")
    elif failure == "construction":
        monkeypatch.setattr(
            environment, "prepare_sandbox", Mock(side_effect=OSError("sandbox unavailable"))
        )
    else:
        monkeypatch.setattr(
            terminal.TerminalInstance,
            "launch",
            AsyncMock(
                side_effect=asyncio.CancelledError()
                if failure == "cancellation"
                else OSError("spawn failed")
            ),
        )
    registry = TerminalRegistry()
    registry.environment_resolver = Mock(return_value=environment)
    expected = asyncio.CancelledError if failure == "cancellation" else OSError
    with pytest.raises(expected):
        await registry.launch(
            "session", "shell", "main", TerminalEnvSpec(), parent_os_env=environment.spec
        )
    environment.close.assert_not_called()
    service.close.assert_not_called()
    assert environment._helper._docker_borrowers == 0
    assert registry.active_conversation_ids() == []


@pytest.mark.parametrize("consumer", ["terminal", "sdk"])
@pytest.mark.parametrize("change", ["dead-helper", "stale-env", "stale-mounts", "model-access"])
async def test_borrowed_engine_rejects_restart_from_other_consumers(
    primary, monkeypatch: pytest.MonkeyPatch, consumer: str, change: str
) -> None:
    environment, service, settings = primary
    helper = environment._helper
    previous_access = helper._model_access
    first = terminal.create_terminal_instance(
        "shell",
        "first",
        TerminalEnvSpec(),
        parent_os_env_spec=environment.spec,
        parent_environment=environment,
    ).instance
    process = helper._proc
    start = Mock(side_effect=AssertionError("A borrowed engine must not be replaced"))
    monkeypatch.setattr(helper, "_start_unchecked_locked", start)
    access = None
    if change == "dead-helper":
        process.poll.return_value = 1
    elif change == "stale-env":
        helper._launch_env = {"TEST_HARMLESS_PASSTHROUGH": "obsolete"}
    elif change == "stale-mounts":
        helper._launch = (lambda: "current", "obsolete")
    else:
        access = ClaudeModelAccess("https://model.test", "authorization", lambda: "key")
    try:
        with pytest.raises(RuntimeError, match="Start a fresh session"):
            if consumer == "terminal":
                terminal.create_terminal_instance(
                    "shell",
                    "second",
                    TerminalEnvSpec(),
                    parent_os_env_spec=environment.spec,
                    parent_environment=environment,
                    model_access=access,
                )
            elif access is not None:
                environment.isolate_model_credentials(access)
            else:
                await environment.read("example.txt")

        assert helper._proc is process
        assert helper._docker_environment is service
        assert helper._model_access is previous_access
        assert helper._docker_borrowers == 1
        assert first.env == settings
        service.close.assert_not_called()
        service.prepare.assert_called_once_with()
        process.terminate.assert_not_called()
        start.assert_not_called()
    finally:
        await first.close()
    assert helper._docker_borrowers == 0
    service.close.assert_not_called()


@pytest.mark.parametrize("operation", ["read", "write"])
@pytest.mark.parametrize("fault", ["broken-pipe", "eof"])
async def test_helper_io_failure_cannot_retire_a_borrowed_engine(
    primary, operation: str, fault: str
) -> None:
    environment, service, _settings = primary
    process = environment._helper._proc
    if fault == "broken-pipe":
        process.stdin.write.side_effect = BrokenPipeError("helper disconnected")
    else:
        process.stdout.readline.return_value = ""
    with environment.borrow_docker_environment():
        with pytest.raises(RuntimeError, match="Start a fresh session"):
            if operation == "read":
                await environment.read("example.txt")
            else:
                await environment.write("example.txt", "content")
        assert environment._helper._proc is process
        service.close.assert_not_called()


async def test_multiple_terminals_keep_engine_until_the_last_borrow_is_released(primary) -> None:
    environment, service, settings = primary
    first_access = ClaudeModelAccess("https://model.test", "authorization", lambda: "old-key")
    refreshed_access = ClaudeModelAccess("https://model.test", "authorization", lambda: "new-key")
    # Equal authority may refresh its credential without restarting the shared relay.
    environment._helper._model_access = first_access
    first = terminal.create_terminal_instance(
        "shell",
        "first",
        TerminalEnvSpec(),
        parent_os_env_spec=environment.spec,
        parent_environment=environment,
        model_access=first_access,
    ).instance
    second = terminal.create_terminal_instance(
        "shell",
        "second",
        TerminalEnvSpec(),
        parent_os_env_spec=environment.spec,
        parent_environment=environment,
        model_access=refreshed_access,
    ).instance
    try:
        assert first.env == second.env == settings
        assert first_access.credential() == "new-key"
        assert environment._helper._docker_borrowers == 2
        await first.close()
        await first.close()
        assert environment._helper._docker_borrowers == 1
        environment._helper._proc.poll.return_value = 1
        with pytest.raises(RuntimeError, match="Start a fresh session"):
            await environment.read("example.txt")
    finally:
        await first.close()
        await second.close()
    assert environment._helper._docker_borrowers == 0
    service.close.assert_not_called()
    # Once every terminal is gone, the owner can apply a new model authority.
    replacement_access = replace(refreshed_access, base_url="https://other-model.test")
    environment.isolate_model_credentials(replacement_access)
    service.close.assert_called_once_with()


def test_explicit_session_close_retires_borrowed_engine_and_refuses_new_borrows(primary) -> None:
    environment, service, _settings = primary
    with environment.borrow_docker_environment():
        environment.close()
        service.close.assert_called_once_with()
        with pytest.raises(RuntimeError, match="Start a fresh session"):
            with environment.borrow_docker_environment():
                pytest.fail("A retired session must not lend an engine")
    assert environment._helper._docker_borrowers == 0


def test_first_borrow_prepares_the_session_helper_and_engine(
    primary, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment, service, settings = primary
    helper = environment._helper
    process = helper._proc
    helper._proc = helper._docker_environment = None
    factory = Mock(return_value=service)
    monkeypatch.setattr("omnigent.sandbox.docker.DockerEnvironment", factory)

    def start_helper():
        helper._prepared = helper._prepare_locked()
        helper._proc = process

    monkeypatch.setattr(helper, "_start_unchecked_locked", start_helper)
    with environment.borrow_docker_environment() as (policy, env):
        assert env == settings
        assert policy.docker_client_dir == str(environment.cwd / "service/client")
        assert helper._docker_borrowers == 1
        assert helper._proc is process
        factory.assert_called_once_with(environment.sandbox, environment.cwd)
    assert helper._docker_borrowers == 0
    service.close.assert_not_called()


def test_missing_engine_cannot_leave_an_active_borrow(primary) -> None:
    environment, _service, _settings = primary
    environment._helper._docker_environment = None
    with pytest.raises(RuntimeError, match=r"unavailable\. Start a fresh session"):
        with environment.borrow_docker_environment():
            pytest.fail("A missing engine must not be borrowed")
    assert environment._helper._docker_borrowers == 0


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
