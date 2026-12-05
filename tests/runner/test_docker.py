"""Docker state follows a session's effective policy across SDK tool calls."""

from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from omnigent.entities import DEFAULT_ENVIRONMENT_ID
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import OSEnvironment
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.tool_dispatch import _execute_os_env_tool
from omnigent.spec.types import AgentSpec


def test_docker_replaces_a_filesystem_read_view_and_reuses_its_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    default = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=False))
    shared = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    factory = Mock(side_effect=[default, shared])
    monkeypatch.setattr(registry, "_create_primary_env", factory)
    spec = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    assert registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID) is default
    assert (
        registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec) is shared
    )
    default.close.assert_called_once()
    assert (
        registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec) is shared
    )
    assert registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID) is shared
    assert factory.call_count == 2
    shared.close.assert_not_called()


@pytest.mark.parametrize("keep_docker", [True, False])
def test_policy_tightening_retires_docker_state_before_replacing_the_owner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keep_docker: bool,
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    old = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    new = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    retired: list[bool] = []
    old.close.side_effect = lambda: retired.append(True)

    def create(*_args: object, **_kwargs: object) -> OSEnvironment:
        if not retired:
            return old
        return new

    monkeypatch.setattr(registry, "_create_primary_env", create)
    spec = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    assert registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec) is old
    assert registry.uses_docker("session")
    strict = replace(spec, sandbox=OSEnvSandboxSpec(docker=keep_docker, allow_network=False))
    assert (
        registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=strict) is new
    )
    old.close.assert_called_once()
    new.close.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_fails", [False, True])
@pytest.mark.parametrize("keep_docker", [False, True])
async def test_docker_replacement_keeps_other_sessions_responsive_and_failed_owner_owned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    close_fails: bool,
    keep_docker: bool,
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    old = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    new = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=keep_docker))
    factory = Mock(side_effect=[old, new])
    monkeypatch.setattr(registry, "_create_primary_env", factory)
    spec = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec)
    strict = replace(spec, sandbox=OSEnvSandboxSpec(docker=keep_docker, allow_network=False))
    close_started, release_close, close_finished = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def close() -> None:
        close_started.set()
        try:
            assert release_close.wait(timeout=5)
            if close_fails:
                raise OSError("Docker teardown failed")
        finally:
            close_finished.set()

    old.close.side_effect = close
    replacing = asyncio.create_task(
        asyncio.to_thread(
            registry.resolve_environment, "session", DEFAULT_ENVIRONMENT_ID, os_env_spec=strict
        )
    )
    try:
        assert await asyncio.to_thread(close_started.wait, 5)
        heartbeat = asyncio.Event()
        asyncio.get_running_loop().call_soon(heartbeat.set)
        # This synchronous lookup runs on the event loop while Docker close is blocked.
        assert not registry.uses_docker("other-session")
        await asyncio.wait_for(heartbeat.wait(), timeout=5)
        assert not close_finished.is_set()
        assert registry.uses_docker("session")
        factory.assert_called_once()
        release_close.set()
        if close_fails:
            with pytest.raises(OSError, match="Docker teardown failed"):
                await replacing
            assert registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID) is old
            assert registry._primary_env_specs["session"] == spec
            factory.assert_called_once()
            old.close.side_effect = None
            assert (
                await asyncio.to_thread(
                    registry.resolve_environment,
                    "session",
                    DEFAULT_ENVIRONMENT_ID,
                    os_env_spec=strict,
                )
                is new
            )
            assert old.close.call_count == 2
        else:
            assert await replacing is new
            old.close.assert_called_once()
        assert factory.call_count == 2
        assert not registry._primary_env_replacements
    finally:
        release_close.set()
        await asyncio.gather(replacing, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_policy", [False, True])
async def test_concurrent_docker_resolutions_wait_for_the_same_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, explicit_policy: bool
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    old = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    new = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    factory = Mock(side_effect=[old, new])
    monkeypatch.setattr(registry, "_create_primary_env", factory)
    spec = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec)
    strict = replace(spec, sandbox=OSEnvSandboxSpec(docker=True, allow_network=False))
    close_started, release_close, resolution_waiting = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )

    def close() -> None:
        close_started.set()
        assert release_close.wait(timeout=5)

    old.close.side_effect = close
    replacing = asyncio.create_task(
        asyncio.to_thread(
            registry.resolve_environment, "session", DEFAULT_ENVIRONMENT_ID, os_env_spec=strict
        )
    )
    waiting = None
    try:
        assert await asyncio.to_thread(close_started.wait, 5)
        pending = registry._primary_env_replacements["session"]
        original_wait = pending.wait

        def wait_for_replacement(timeout: float | None = None) -> bool:
            resolution_waiting.set()
            return original_wait(timeout)

        monkeypatch.setattr(pending, "wait", wait_for_replacement)
        waiting = asyncio.create_task(
            asyncio.to_thread(
                registry.resolve_environment,
                "session",
                DEFAULT_ENVIRONMENT_ID,
                os_env_spec=strict if explicit_policy else None,
            )
        )
        assert await asyncio.to_thread(resolution_waiting.wait, 5)
        # Neither an explicit policy nor a filesystem lookup may borrow a retiring owner.
        assert not waiting.done()
        old.close.assert_called_once()
        factory.assert_called_once()
        release_close.set()
        assert await replacing is new
        assert await waiting is new
        old.close.assert_called_once()
        assert factory.call_count == 2
        assert not registry._primary_env_replacements
    finally:
        release_close.set()
        await asyncio.gather(
            *[task for task in (replacing, waiting) if task is not None], return_exceptions=True
        )


@pytest.mark.asyncio
async def test_session_cleanup_prevents_a_late_docker_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    old = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    factory = Mock(return_value=old)
    monkeypatch.setattr(registry, "_create_primary_env", factory)
    spec = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=spec)
    strict = replace(spec, sandbox=OSEnvSandboxSpec(docker=True, allow_network=False))
    close_started, release_close = threading.Event(), threading.Event()

    def close() -> None:
        if old.close.call_count == 1:
            close_started.set()
            assert release_close.wait(timeout=5)

    old.close.side_effect = close
    replacing = asyncio.create_task(
        asyncio.to_thread(
            registry.resolve_environment, "session", DEFAULT_ENVIRONMENT_ID, os_env_spec=strict
        )
    )
    try:
        assert await asyncio.to_thread(close_started.wait, 5)
        await registry.cleanup_session("session")
        assert not registry.has_primary_env("session")
        release_close.set()
        with pytest.raises(RuntimeError, match="retired during Docker replacement"):
            await replacing
        factory.assert_called_once()
        assert not registry.has_primary_env("session")
        assert not registry._primary_env_replacements
    finally:
        release_close.set()
        await asyncio.gather(replacing, return_exceptions=True)


@pytest.mark.asyncio
async def test_sdk_shell_calls_borrow_the_exact_same_docker_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    primary = Mock(spec=OSEnvironment)
    primary.shell = AsyncMock(return_value={"stdout": "ok", "exit_code": 0})
    registry = Mock(spec=SessionResourceRegistry)
    registry.uses_docker.return_value = True
    registry.resolve_environment.return_value = primary
    registry.lease_tool_environment = AsyncMock(side_effect=AssertionError("unexpected lease"))
    disposable = Mock(side_effect=AssertionError("unexpected disposable environment"))
    monkeypatch.setattr("omnigent.inner.os_env.create_os_environment", disposable)
    spec = AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(
            cwd=str(tmp_path),
            sandbox=OSEnvSandboxSpec(docker=True, write_paths=["."]),
        ),
    )
    for command in ("docker build -t example .", "docker run --rm example"):
        result = await _execute_os_env_tool(
            "sys_os_shell",
            {"command": command},
            agent_spec=spec,
            conversation_id="session",
            resource_registry=registry,
        )
        assert json.loads(result) == {"stdout": "ok", "exit_code": 0}
    assert primary.shell.await_count == 2
    assert registry.resolve_environment.call_count == 2
    for call in registry.resolve_environment.call_args_list:
        assert call.kwargs["os_env_spec"] == spec.os_env
    registry.lease_tool_environment.assert_not_awaited()
    primary.close.assert_not_called()
    disposable.assert_not_called()


@pytest.mark.asyncio
async def test_sdk_disabling_docker_retires_its_owner_before_disposable_calls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = SessionResourceRegistry(runner_workspace=tmp_path)
    retained = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=True))
    replacement = Mock(sandbox=SimpleNamespace(copy_on_write_roots=None, docker=False))
    replacement.shell = AsyncMock(return_value={"stdout": "replacement", "exit_code": 0})
    create_primary = Mock(side_effect=[retained, replacement])
    monkeypatch.setattr(registry, "_create_primary_env", create_primary)
    initial = OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(docker=True))
    registry.resolve_environment("session", DEFAULT_ENVIRONMENT_ID, os_env_spec=initial)
    lease = AsyncMock(return_value=None)
    monkeypatch.setattr(registry, "lease_tool_environment", lease)
    disposable = Mock(spec=OSEnvironment)
    disposable.shell = AsyncMock(return_value={"stdout": "disposable", "exit_code": 0})
    monkeypatch.setattr(
        "omnigent.inner.os_env.create_os_environment", Mock(return_value=disposable)
    )
    spec = AgentSpec(
        spec_version=1, os_env=replace(initial, sandbox=OSEnvSandboxSpec(docker=False))
    )
    try:
        first = await _execute_os_env_tool(
            "sys_os_shell",
            {"command": "first"},
            agent_spec=spec,
            conversation_id="session",
            resource_registry=registry,
        )
        assert json.loads(first)["stdout"] == "replacement"
        retained.close.assert_called_once()
        assert not registry.uses_docker("session")
        second = await _execute_os_env_tool(
            "sys_os_shell",
            {"command": "second"},
            agent_spec=spec,
            conversation_id="session",
            resource_registry=registry,
        )
        assert json.loads(second)["stdout"] == "disposable"
        assert create_primary.call_count == 2
        lease.assert_awaited_once()
        disposable.close.assert_called_once()
    finally:
        await registry.cleanup_session("session")
