"""Real POSIX shell dispatch without restarting the session's file helper."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path

import psutil
import pytest

from omnigent.inner import _posix_shell_request as shell_request
from omnigent.inner._posix_shell_request import StandaloneShellRequest
from omnigent.inner._proc import process_alive
from omnigent.inner.async_utils import run_sync_cleanup
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    CallerProcessOSEnvironment,
    _HelperProcessClient,
    create_os_environment,
)
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.tool_dispatch import _execute_os_env_tool
from omnigent.runtime.filesystem_registry import AgentEditFilesystemRegistry
from omnigent.spec.types import AgentSpec
from tests._helpers.polling import poll_until_async
from tests._helpers.shell_lifecycle import detached_output_command

pytestmark = [pytest.mark.posix_only, pytest.mark.asyncio, pytest.mark.timeout(60)]
_BACKENDS = [
    "none",
    pytest.param(
        "darwin_seatbelt",
        marks=pytest.mark.skipif(sys.platform != "darwin", reason="requires macOS Seatbelt"),
    ),
]


def _spec(cwd: Path, backend: str) -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        os_env=OSEnvSpec(
            cwd=str(cwd),
            sandbox=OSEnvSandboxSpec(type=backend, write_paths=["."]),
        ),
    )


async def _helper(registry: SessionResourceRegistry, spec: AgentSpec) -> subprocess.Popen[str]:
    assert spec.os_env is not None
    lease = await registry.lease_tool_environment("standalone-shell", spec.os_env)
    assert lease is not None
    try:
        assert isinstance(lease.environment, CallerProcessOSEnvironment)
        process = lease.environment._helper._proc
        assert process is not None
        return process
    finally:
        await lease.release(reusable=True)


@pytest.mark.parametrize("backend", _BACKENDS)
async def test_real_standalone_shells_preserve_a_single_file_helper(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    spec = _spec(tmp_path, backend)
    (tmp_path / "note.txt").write_text("before\n")
    registry = SessionResourceRegistry()
    changes = AgentEditFilesystemRegistry(watch_path=tmp_path)
    execute = partial(
        _execute_os_env_tool,
        agent_spec=spec,
        conversation_id="standalone-shell",
        resource_registry=registry,
        filesystem_registry=changes,
    )
    helpers: list[subprocess.Popen[str]] = []
    launchers: list[subprocess.Popen[bytes]] = []
    scratch: list[Path] = []
    backgrounds: list[psutil.Process] = []
    start, spawn = _HelperProcessClient._start_locked, _HelperProcessClient._spawn_standalone_shell

    def record_start(owner: _HelperProcessClient) -> None:
        start(owner)
        assert owner._proc is not None
        helpers.append(owner._proc)

    def record_spawn(owner: _HelperProcessClient, *args: object) -> subprocess.Popen[bytes]:
        process = spawn(owner, *args)
        launchers.append(process)
        if owner._tmpdir is not None:
            scratch.append(owner._tmpdir)
        return process

    monkeypatch.setattr(_HelperProcessClient, "_start_locked", record_start)
    monkeypatch.setattr(_HelperProcessClient, "_spawn_standalone_shell", record_spawn)
    try:
        first = json.loads(
            await execute("sys_os_shell", {"command": "printf first", "timeout": 10})
        )
        assert first.get("stdout") == "first" and first.get("exit_code") == 0, first
        assert not helpers
        assert (
            json.loads(await execute("sys_os_read", {"path": "note.txt"}))["content"] == "before\n"
        )
        original = await _helper(registry, spec)
        assert spec.os_env is not None
        lease = await registry.lease_tool_environment("standalone-shell", spec.os_env)
        assert lease is not None
        try:
            command = shlex.join(
                [sys.executable, "-I", "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
            )
            for input_data in ("", "framework input α\nsecond line\n"):
                result = await lease.environment.shell_with_input(
                    command, input_data, timeout=10, max_output=128
                )
                assert result.get("exit_code") == 0, result
                assert result.get("stdout") == input_data
        finally:
            await lease.release(reusable=True)
        assert json.loads(
            await execute("sys_os_write", {"path": "created.txt", "content": "hello\n"})
        )["created"]
        assert (
            json.loads(
                await execute(
                    "sys_os_edit", {"path": "note.txt", "oldText": "before", "newText": "after"}
                )
            )["replacements"]
            == 1
        )
        result = json.loads(
            await execute(
                "sys_os_shell",
                {
                    "command": "pwd; cat note.txt created.txt; printf shell > shell-created.txt",
                    "timeout": 10,
                },
            )
        )
        assert result["exit_code"] == 0, result
        assert result["stdout"] == f"{tmp_path.resolve()}\nafter\nhello\n"
        nonzero = json.loads(
            await execute("sys_os_shell", {"command": "printf detail >&2; exit 7", "timeout": 10})
        )
        assert nonzero["exit_code"] == 7 and "detail" in nonzero["error"], nonzero
        for status in (0, 7):
            marker = tmp_path / f"redirected-{status}.pid"
            result = json.loads(
                await execute(
                    "sys_os_shell",
                    {
                        "command": (
                            "sleep 30 >/dev/null 2>&1 & "
                            f"echo $! > {shlex.quote(str(marker))}; exit {status}"
                        ),
                        "timeout": 10,
                    },
                )
            )
            assert result.get("exit_code") == status, result
            child = psutil.Process(int(marker.read_text()))
            backgrounds.append(child)
            assert process_alive(child.pid)
        assert (
            json.loads(await execute("sys_os_read", {"path": "note.txt"}))["content"] == "after\n"
        )
        assert await _helper(registry, spec) is original and original.poll() is None
        assert helpers == [original] and len(launchers) == 5
        assert all(process.returncode is not None for process in launchers)
        assert all(not directory.exists() for directory in scratch)
        assert changes.get_baseline("note.txt") == "before\n"
        assert (tmp_path / "shell-created.txt").read_text() == "shell"
        assert {
            item["path"]: item["status"]
            for item in changes.list_changed_files("standalone-shell", limit=10)
        } == {"created.txt": "created", "note.txt": "modified"}
    finally:
        try:
            for child in backgrounds:
                with contextlib.suppress(psutil.NoSuchProcess):
                    child.kill()
                await poll_until_async(lambda pid=child.pid: not process_alive(pid), timeout_s=5)
        finally:
            await registry.cleanup_session("standalone-shell")
            changes.stop()
    assert all(process.poll() is not None for process in helpers)


@pytest.mark.parametrize("backend", _BACKENDS)
@pytest.mark.parametrize(
    "ending", ["timeout", "cancel", "lost", "owner-lost", "detached-timeout", "detached-cancel"]
)
async def test_real_standalone_failures_keep_the_file_helper_and_never_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str, ending: str
) -> None:
    spec = _spec(tmp_path, backend)
    (tmp_path / "note.txt").write_text("ready\n")
    registry = SessionResourceRegistry()
    execute = partial(
        _execute_os_env_tool,
        agent_spec=spec,
        conversation_id="standalone-shell",
        resource_registry=registry,
    )
    launchers: list[subprocess.Popen[bytes]] = []
    spawn = _HelperProcessClient._spawn_standalone_shell

    def observe(owner: _HelperProcessClient, *args: object) -> subprocess.Popen[bytes]:
        process = spawn(owner, *args)
        launchers.append(process)
        return process

    monkeypatch.setattr(_HelperProcessClient, "_spawn_standalone_shell", observe)
    task = None
    lease = None
    child_pid = None
    ordinary_child: psutil.Process | None = None
    detached: list[psutil.Process] = []
    effect = ending.removeprefix("detached-")
    reply_lost = threading.Event()
    cleanup_started = threading.Event()
    allow_cleanup = threading.Event()
    cleanup_ran = threading.Event()
    if ending == "owner-lost":
        stop_launcher = shell_request._stop_launcher

        def hold_parent_cleanup(process: subprocess.Popen[bytes]) -> None:
            cleanup_started.set()
            try:
                assert allow_cleanup.wait(10), (
                    "Owner-loss assertions did not release parent cleanup"
                )
            finally:
                cleanup_ran.set()
                stop_launcher(process)

        monkeypatch.setattr(shell_request, "_stop_launcher", hold_parent_cleanup)
    if ending in {"lost", "owner-lost"}:
        read_frame = StandaloneShellRequest._read_frame

        def lose_reply(
            request: StandaloneShellRequest, control: socket.socket, pending: bytearray
        ) -> bytes | None:
            marker = tmp_path / "once.txt"
            if (
                request.admitted
                and marker.exists()
                and marker.read_text() == "once"
                and (
                    ending != "owner-lost"
                    or (
                        (tmp_path / "child.pid").exists()
                        and bool((tmp_path / "child.pid").read_text().strip())
                    )
                )
                and not reply_lost.is_set()
            ):
                reply_lost.set()
                control.shutdown(socket.SHUT_RDWR)
            return read_frame(request, control, pending)

        monkeypatch.setattr(StandaloneShellRequest, "_read_frame", lose_reply)
    try:
        assert (
            json.loads(await execute("sys_os_read", {"path": "note.txt"}))["content"] == "ready\n"
        )
        original = await _helper(registry, spec)
        if effect == "cancel":
            assert spec.os_env is not None
            lease = await registry.lease_tool_environment("standalone-shell", spec.os_env)
            assert lease is not None
        command = "sleep 30 & echo $! > child.pid; printf started; wait"
        if ending == "lost":
            command = "printf once >> once.txt; sleep 30"
        elif ending == "owner-lost":
            command = "printf once >> once.txt; " + command
        ready = tmp_path / ("once.txt" if ending == "lost" else "child.pid")
        if ending.startswith("detached-"):
            ready = tmp_path / "descendant.ready"
            command = shlex.join(
                detached_output_command(ready, effect, exit_code=0, ready_timeout=8)
            )
        task = asyncio.create_task(
            execute(
                "sys_os_shell", {"command": command, "timeout": 2 if effect == "timeout" else 15}
            )
        )
        await poll_until_async(
            lambda: (ready.exists() and bool(ready.read_text().strip())) or task.done(),
            timeout_s=10,
        )
        assert ready.exists(), await task
        if ending.startswith("detached-"):
            detached = psutil.Process(launchers[0].pid).children(recursive=True)
            assert any(
                child.ppid() != launchers[0].pid
                and os.getpgid(child.pid) == os.getsid(child.pid) == child.pid
                for child in detached
            ), "The captured tree must include a non-direct child that owns a separate session"
        elif ending != "lost":
            child_pid = int(ready.read_text())
            with contextlib.suppress(psutil.NoSuchProcess):
                ordinary_child = psutil.Process(child_pid)
        if ending == "owner-lost":
            assert child_pid is not None
            await poll_until_async(cleanup_started.is_set, timeout_s=5)
            await poll_until_async(lambda: not process_alive(launchers[0].pid), timeout_s=5)
            if backend == "darwin_seatbelt":
                # Seatbelt permits self-signaling; the parent owns descendant cleanup.
                assert process_alive(child_pid)
            else:
                await poll_until_async(lambda: not process_alive(child_pid), timeout_s=5)
            assert not cleanup_ran.is_set()
            allow_cleanup.set()
        if effect == "cancel":
            assert (
                json.loads(await execute("sys_os_read", {"path": "note.txt"}))["content"]
                == "ready\n"
            )
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)
            await lease.release(reusable=True)
            lease = None
        else:
            result = json.loads(await task)
            if effect == "timeout":
                output = "descendant-ready" if detached else "started"
                assert result.get("timed_out") is True and output in result["stdout"], result
            else:
                assert "may already have run" in result["error"], result
                assert reply_lost.is_set()
                assert (tmp_path / "once.txt").read_text() == "once"
        if child_pid is not None:
            await poll_until_async(lambda: not process_alive(child_pid), timeout_s=5)
        if detached:
            await poll_until_async(
                lambda: all(not process_alive(child.pid) for child in detached), timeout_s=5
            )
        assert len(launchers) == 1 and launchers[0].returncode is not None
        assert (
            json.loads(await execute("sys_os_read", {"path": "note.txt"}))["content"] == "ready\n"
        )
        assert await _helper(registry, spec) is original and original.poll() is None
    finally:
        allow_cleanup.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if lease is not None:
            await lease.release(reusable=False)
        cleanup_targets = detached if ordinary_child is None else [ordinary_child, *detached]
        for child in cleanup_targets:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()
        await registry.cleanup_session("standalone-shell")


@pytest.mark.parametrize("backend", _BACKENDS)
async def test_real_standalone_shells_refresh_cwd_environment_and_masks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, backend: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    spec = _spec(workspace, backend)
    assert spec.os_env is not None and spec.os_env.sandbox is not None
    spec.os_env.sandbox.env_passthrough = ["OMNIGENT_TEST_SHELL_VALUE", "SHLVL"]
    monkeypatch.setenv("SHLVL", "7")
    registry = SessionResourceRegistry()
    execute = partial(
        _execute_os_env_tool, conversation_id="standalone-shell", resource_registry=registry
    )
    try:
        for value in ("first", "second"):
            monkeypatch.setenv("OMNIGENT_TEST_SHELL_VALUE", value)
            command = 'printf "%s|%s" "$OMNIGENT_TEST_SHELL_VALUE" "$SHLVL"'
            legacy = create_os_environment(spec.os_env)
            assert legacy is not None
            try:
                expected = await legacy.shell(command, timeout=10)
            finally:
                await run_sync_cleanup(legacy.close, component="standalone_shell_environment")
            result = json.loads(
                await execute(
                    "sys_os_shell",
                    {"command": command, "timeout": 10},
                    agent_spec=spec,
                )
            )
            assert result["stdout"].split("|")[0] == value, result
            assert result["stdout"] == expected["stdout"], (result, expected)
            assert result["cwd"] == str(workspace.resolve()), result
        moved = json.loads(
            await execute(
                "sys_os_shell", {"command": "pwd", "timeout": 10}, agent_spec=_spec(other, backend)
            )
        )
        assert moved["stdout"].strip() == str(other.resolve()), moved
        (workspace / ".secret").write_text("private")
        result = json.loads(
            await execute(
                "sys_os_shell", {"command": "cat .secret", "timeout": 10}, agent_spec=spec
            )
        )
        if backend == "darwin_seatbelt":
            assert result["exit_code"] != 0 and "private" not in result["stdout"], result
        else:
            assert result["stdout"] == "private", result
    finally:
        await registry.cleanup_session("standalone-shell")


@pytest.mark.parametrize("backend", _BACKENDS)
async def test_real_standalone_shells_preserve_group_signal_results(
    tmp_path: Path, backend: str
) -> None:
    spec = _spec(tmp_path, backend)
    execute = partial(_execute_os_env_tool, agent_spec=spec)
    assert spec.os_env is not None
    commands = [("trap 'kill 0' EXIT; echo hi", signal.SIGTERM)]
    if backend == "none":
        commands.extend(
            (f"printf 'hi\\n'; kill -{name} 0", signum)
            for name, signum in (("KILL", signal.SIGKILL), ("ALRM", signal.SIGALRM))
        )
    for command, signum in commands:
        legacy = create_os_environment(spec.os_env)
        assert legacy is not None
        try:
            expected = await legacy.shell(command, timeout=10)
        finally:
            await run_sync_cleanup(legacy.close, component="standalone_shell_compatibility")
        signaled = json.loads(await execute("sys_os_shell", {"command": command, "timeout": 10}))
        assert signaled["stdout"] == expected["stdout"] == "hi\n", (signaled, expected)
        assert signaled["exit_code"] == expected["exit_code"], (signaled, expected)
        assert signaled["timed_out"] is expected["timed_out"] is False, (signaled, expected)
        if sys.platform.startswith("linux") or signum in {signal.SIGKILL, signal.SIGALRM}:
            assert signaled["exit_code"] == -signum, signaled
        assert "may already have run" not in signaled.get("error", ""), signaled
