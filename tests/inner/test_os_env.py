"""Guard OS helper environments, command execution and file operations."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from typing import IO
from unittest.mock import Mock

import pytest

from omnigent.inner import os_env as os_env_module
from omnigent.inner._proc import kill_tree, process_alive, spawn_kwargs
from omnigent.inner.datamodel import CredentialProxySpec, OSEnvSandboxSpec, OSEnvSpec
from omnigent.inner.os_env import (
    CallerProcessOSEnvironment,
    _child_shell_env,
    _handle_helper_request,
    _HelperProcessClient,
    _project_root,
    _read_impl,
    _shell_impl,
    build_helper_env,
    create_os_environment,
)
from omnigent.inner.sandbox import HOST_SANDBOX_BACKEND_ENV, SandboxPolicy
from omnigent.runner.identity import (
    OMNIGENT_SESSION_ENV_VALUE,
    OMNIGENT_SESSION_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
)
from tests._helpers.polling import poll_until, poll_until_async


def _inactive_policy() -> SandboxPolicy:
    """A ``sandbox.type: none`` policy (user opted out of sandboxing).

    :returns: An inactive :class:`SandboxPolicy` whose ``build_helper_env``
        branch mirrors the parent environment.
    """
    return SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def _active_policy() -> SandboxPolicy:
    """An active policy that drives ``build_helper_env``'s allowlist branch.

    ``build_helper_env`` only consults ``active`` and ``env_passthrough``;
    the ``backend_type`` is never activated here, so ``"none"`` is fine.

    :returns: An active :class:`SandboxPolicy`.
    """
    return SandboxPolicy(
        backend_type="none",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )


def test_build_helper_env_inactive_strips_binding_token() -> None:
    """``sandbox.type: none`` mirrors parent env MINUS the binding token.

    Opting out of sandboxing grants the agent broad
    file/network access, but it must NOT additionally leak the runner's
    control-plane auth secret. Asserts ``PATH`` survives (the opt-out
    still mirrors the parent env) while the token is dropped.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        HOST_SANDBOX_BACKEND_ENV: "phoenix-kubernetes",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }

    env = build_helper_env(parent, _inactive_policy())

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert env[HOST_SANDBOX_BACKEND_ENV] == "phoenix-kubernetes"
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"


def test_build_helper_env_active_drops_binding_token() -> None:
    """The active allowlist branch never admits the binding token.

    The deny-by-default allowlist excludes the token's name, so even if
    it is present in the parent env it does not reach the helper.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        HOST_SANDBOX_BACKEND_ENV: "phoenix-kubernetes",
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR: "bug-binding-token-secret",
    }
    policy = _active_policy()
    policy.env_passthrough = [HOST_SANDBOX_BACKEND_ENV]

    env = build_helper_env(parent, policy)

    assert RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR not in env
    assert HOST_SANDBOX_BACKEND_ENV not in env
    assert "bug-binding-token-secret" not in env.values()
    assert env["PATH"] == "/usr/bin"  # PATH is in the default allowlist


def test_build_helper_env_active_passes_omnigent_session_marker() -> None:
    """The ``OMNIGENT`` session marker survives the active allowlist.

    The marker (set once on the runner process) must reach an agent's
    sandboxed shell so code running there can detect it is inside an
    Omnigent session, the way ``CLAUDE_CODE`` / ``CODEX`` are visible in
    their own agents' shells.

    :returns: None.
    """
    parent = {
        "PATH": "/usr/bin",
        OMNIGENT_SESSION_ENV_VAR: OMNIGENT_SESSION_ENV_VALUE,
    }

    env = build_helper_env(parent, _active_policy())

    assert env[OMNIGENT_SESSION_ENV_VAR] == OMNIGENT_SESSION_ENV_VALUE


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_build_helper_env_desktop_session_policy(active: bool, explicit: bool) -> None:
    parent = {
        "PATH": "/usr/bin",
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XDG_RUNTIME_DIR": "/run/user/1000",
    }

    policy = _active_policy() if active else _inactive_policy()
    if explicit:
        policy.env_passthrough = ["DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"]
    env = build_helper_env(parent, policy)

    assert env["PATH"] == "/usr/bin"
    if active:
        assert "DBUS_SESSION_BUS_ADDRESS" not in env
        assert "XDG_RUNTIME_DIR" not in env
    else:
        assert env == parent


# ---------------------------------------------------------------------------
# _shell_impl — command input and lifetime
# ---------------------------------------------------------------------------


def test_shell_impl_timeout_includes_exit_code(tmp_path: Path) -> None:
    """Timed-out shell commands still return the documented result fields."""
    shell_path = shutil.which("bash") or shutil.which("sh")
    assert shell_path is not None

    result = _shell_impl(
        command="printf partial-stdout; printf partial-stderr >&2; sleep 2",
        timeout=1,
        shell_path=shell_path,
        cwd=tmp_path,
    )

    assert result["stdout"] == "partial-stdout"
    assert result["stderr"] == "partial-stderr"
    assert result["exit_code"] is None
    assert result["timed_out"] is True
    assert result["error"] == "Command timed out after 1 seconds"


@pytest.mark.posix_only
@pytest.mark.parametrize("shell_name", ["bash", "zsh"])
@pytest.mark.parametrize(
    ("command", "exit_code", "stdout"),
    [
        pytest.param("cat", 0, "", id="cat-eof"),
        pytest.param("read x", 1, "", id="read-eof"),
        # Explicit heredoc input must survive while a later stray read reaches EOF.
        pytest.param("cat <<'END'\nheredoc\nEND\ncat", 0, "heredoc\n", id="heredoc-then-read"),
    ],
)
def test_shell_impl_empty_stdin_grid(
    tmp_path: Path, shell_name: str, command: str, exit_code: int, stdout: str
) -> None:
    # An open parent pipe exposes inherited-stdin hangs that pytest's own stdin can hide.
    shell = shutil.which(shell_name)
    if shell is None:
        pytest.skip(f"{shell_name} is not installed")
    script = (
        "import json, sys; from pathlib import Path; "
        "from omnigent.inner.os_env import _shell_impl; "
        "print(json.dumps(_shell_impl(command=sys.argv[1], timeout=2, "
        "shell_path=sys.argv[2], cwd=Path.cwd())))"
    )
    with subprocess.Popen(
        [sys.executable, "-c", script, command, shell],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
        **spawn_kwargs(),
    ) as process:
        try:
            process.wait(timeout=15)
        finally:
            if process.poll() is None:
                kill_tree(process)
        output, error = process.communicate()
    assert process.returncode == 0, error
    result = json.loads(output)
    assert not result["timed_out"], result
    assert result["exit_code"] == exit_code, result
    assert result["stdout"] == stdout


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
@pytest.mark.parametrize(
    ("command_kind", "timed_out"),
    [("foreground", True), ("live-shell", True), ("exited-shell", True), ("redirected", False)],
    ids=["foreground", "live-shell", "exited-shell", "successful-background"],
)
def test_shell_impl_child_lifetime(tmp_path: Path, command_kind: str, timed_out: bool) -> None:
    shell_path = shutil.which("bash") or shutil.which("sh")
    assert shell_path is not None
    pid_file = tmp_path / "child.pid"
    if command_kind == "foreground":
        child_command = f"echo $$ > {shlex.quote(str(pid_file))}; exec sleep 30"
        command = f"sh -c {shlex.quote(child_command)}; echo after"
    else:
        redirect = " > /dev/null 2>&1" if command_kind == "redirected" else ""
        command = f"sleep 30{redirect} & echo $! > {shlex.quote(str(pid_file))}"
        if command_kind == "live-shell":
            command += "; wait"

    try:
        started = time.monotonic()
        result = _shell_impl(
            command=command,
            timeout=1,
            shell_path=shell_path,
            cwd=tmp_path,
        )

        assert result["timed_out"] is timed_out
        if timed_out:
            assert time.monotonic() - started < 15
        assert result["stdout"] == ""
        assert result["stderr"] == ""
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 2
        while timed_out and process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert process_alive(pid) is not timed_out
    finally:
        if pid_file.exists():
            pid = int(pid_file.read_text())
            if process_alive(pid):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)


async def _wait_for_pids(*pid_files: Path) -> list[int]:
    await poll_until_async(
        lambda: all(path.exists() and path.read_text().strip() for path in pid_files),
        timeout_s=20,
    )
    return [int(path.read_text()) for path in pid_files]


def _kill_recorded(*pid_files: Path) -> None:
    for path in pid_files:
        if path.exists() and path.read_text().strip():
            with suppress(ProcessLookupError):
                os.kill(int(path.read_text()), signal.SIGKILL)


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
@pytest.mark.parametrize("disposable", [False, True], ids=["helper", "standalone"])
@pytest.mark.parametrize("ignores_term", [False, True], ids=["terminates", "ignores-sigterm"])
def test_cancelling_shell_stops_its_process_tree(
    tmp_path: Path, disposable: bool, ignores_term: bool
) -> None:
    shell_pid, child_pid = tmp_path / "shell.pid", tmp_path / "child.pid"
    trap = "trap '' TERM; " if ignores_term else ""
    command = (
        f"{trap}echo $$ > {shlex.quote(str(shell_pid))}; "
        f"sh -c {shlex.quote(trap + 'sleep 120')} & "
        f"echo $! > {shlex.quote(str(child_pid))}; wait"
    )
    os_env = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")),
        disposable_shell=disposable,
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)

    async def scenario() -> None:
        call = asyncio.create_task(os_env.shell(command, timeout=300))
        pids = await _wait_for_pids(shell_pid, child_pid)
        helper = os_env._helper._proc
        started = time.monotonic()
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert time.monotonic() - started < 8
        assert not any(process_alive(pid) for pid in pids)
        assert (await os_env.shell("echo reusable", timeout=10))["stdout"] == "reusable\n"
        if not disposable:
            assert os_env._helper._proc is helper
            # A cancellation frame that arrives after its reply leaves later requests in sync.
            assert helper is not None and helper.stdin is not None
            helper.stdin.write('{"op": "cancel_shell"}\n')
            helper.stdin.flush()
            assert (await os_env.shell("echo in-sync", timeout=10))["stdout"] == "in-sync\n"
            assert os_env._helper._proc is helper

    try:
        asyncio.run(scenario())
    finally:
        os_env.close()
        _kill_recorded(shell_pid, child_pid)


@pytest.mark.parametrize("command_state", ["running", "exited", "answered"])
def test_helper_cancellation_reaches_only_the_running_command(
    monkeypatch: pytest.MonkeyPatch, command_state: str
) -> None:
    stopped: list[object] = []
    monkeypatch.setattr(os_env_module, "stop_tree", lambda process, grace: stopped.append(process))
    control = os_env_module._HelperShellControl()
    command = Mock(spec=subprocess.Popen)
    control.received()
    control.started(command)
    if command_state != "running":
        control.exited()
    if command_state == "answered":
        control.finished()

    control.cancel_latest()

    assert stopped == ([command] if command_state == "running" else [])
    assert control.cancelled() is (command_state != "answered")


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
def test_cancelling_a_queued_helper_shell_never_runs_it(tmp_path: Path) -> None:
    running_pid, queued_marker = tmp_path / "running.pid", tmp_path / "queued-ran"
    os_env = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)

    async def scenario() -> None:
        running = asyncio.create_task(
            os_env.shell(f"echo $$ > {shlex.quote(str(running_pid))}; sleep 120", timeout=300)
        )
        [pid] = await _wait_for_pids(running_pid)
        queued = asyncio.create_task(
            os_env.shell(f"touch {shlex.quote(str(queued_marker))}", timeout=10)
        )
        await asyncio.sleep(0.2)
        started = time.monotonic()
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert time.monotonic() - started < 5
        assert process_alive(pid)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not process_alive(pid)
        assert not queued_marker.exists()

    try:
        asyncio.run(scenario())
    finally:
        os_env.close()
        _kill_recorded(running_pid)


def _start_request_write(
    cancellation: os_env_module._HelperShellCancellation,
    helper: subprocess.Popen[str],
    request: str,
) -> tuple[threading.Thread, list[BaseException]]:
    errors: list[BaseException] = []

    def write() -> None:
        try:
            cancellation.send(helper, request, threading.Lock())
        except (OSError, ValueError) as exc:
            errors.append(exc)

    writer = threading.Thread(target=write, daemon=True)
    writer.start()
    poll_until(lambda: cancellation._sending, timeout_s=5, interval_s=0.01)
    # Far larger than a pipe buffer, so the write is now blocked on the helper.
    time.sleep(0.1)
    return writer, errors


def _cancel_on_thread(cancellation: os_env_module._HelperShellCancellation) -> float:
    started = time.monotonic()
    canceller = threading.Thread(target=cancellation.cancel, daemon=True)
    canceller.start()
    canceller.join(timeout=2)
    assert not canceller.is_alive(), "cancel() blocked behind the request write"
    return time.monotonic() - started


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX pipes and signals")
def test_cancelling_during_a_stalled_request_write_kills_the_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os_env_module, "_HELPER_CANCEL_ESCALATION_S", 0.2)
    helper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    cancellation = os_env_module._HelperShellCancellation()
    request = json.dumps({"op": "shell", "command": "x" * 4_000_000}) + "\n"
    try:
        writer, errors = _start_request_write(cancellation, helper, request)

        assert _cancel_on_thread(cancellation) < 0.5
        assert helper.wait(timeout=5) == -signal.SIGKILL
        writer.join(timeout=5)
        assert not writer.is_alive()
        assert errors, "the stalled write should fail once its helper is killed"
    finally:
        cancellation.answered()
        helper.kill()
        helper.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX pipes")
def test_cancelling_during_a_request_write_sends_the_frame_after_the_request(
    tmp_path: Path,
) -> None:
    received = tmp_path / "received"
    drain_later = (
        f"import sys, time; time.sleep(0.5); open({str(received)!r}, 'w').write(sys.stdin.read())"
    )
    helper = subprocess.Popen(
        [sys.executable, "-c", drain_later],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        text=True,
    )
    cancellation = os_env_module._HelperShellCancellation()
    request = json.dumps({"op": "shell", "command": "x" * 1_000_000}) + "\n"
    try:
        writer, errors = _start_request_write(cancellation, helper, request)
        assert cancellation._sending

        assert _cancel_on_thread(cancellation) < 0.5
        writer.join(timeout=10)
        assert not writer.is_alive() and not errors
        cancellation.answered()
        assert helper.stdin is not None
        helper.stdin.close()
        assert helper.wait(timeout=10) == 0
        assert received.read_text() == request + '{"op": "cancel_shell"}\n'
    finally:
        cancellation.answered()
        helper.kill()
        helper.wait()


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
def test_an_unanswered_shell_cancellation_replaces_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The helper's own SIGTERM grace outlasts this, so only the parent's escalation answers.
    monkeypatch.setattr(os_env_module, "_HELPER_CANCEL_ESCALATION_S", 0.2)
    shell_pid = tmp_path / "shell.pid"
    os_env = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)

    async def scenario() -> None:
        call = asyncio.create_task(
            os_env.shell(
                f"trap '' TERM; echo $$ > {shlex.quote(str(shell_pid))}; sleep 120", timeout=300
            )
        )
        [pid] = await _wait_for_pids(shell_pid)
        helper = os_env._helper._proc
        assert helper is not None
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        # Killed by the parent, rather than answering after its own SIGTERM grace.
        assert helper.poll() == -signal.SIGKILL
        assert not process_alive(pid)
        assert (await os_env.shell("echo recovered", timeout=10))["stdout"] == "recovered\n"
        assert os_env._helper._proc is not helper

    try:
        asyncio.run(scenario())
    finally:
        os_env.close()
        _kill_recorded(shell_pid)


@pytest.mark.skipif(sys.platform == "win32", reason="Requires POSIX shell commands and signals")
def test_a_cancellation_escalation_after_the_reply_retires_the_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_env = create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)
    client = os_env._helper
    cancellation = os_env_module._HelperShellCancellation()
    answered = cancellation.answered
    killed: list[subprocess.Popen[str]] = []

    def escalate_then_answer() -> bool:
        # The escalation timer fires after the reply is read, before answered() runs.
        helper = cancellation._helper
        assert helper is not None
        killed.append(helper)
        cancellation._kill_unanswered(helper)
        return answered()

    monkeypatch.setattr(cancellation, "answered", escalate_then_answer)
    try:
        request: dict[str, object] = {"op": "shell", "command": "echo first", "timeout": 10}
        assert client.cancellable_shell(request, cancellation)["stdout"] == "first\n"
        [helper] = killed
        assert helper.wait(timeout=5) == -signal.SIGKILL
        # The killed helper may not have exited yet when the next request checks it.
        monkeypatch.setattr(helper, "poll", lambda: None)

        follow_up: dict[str, object] = {"op": "shell", "command": "echo second", "timeout": 10}
        result = client.cancellable_shell(follow_up, os_env_module._HelperShellCancellation())
        assert result["stdout"] == "second\n"
        assert client._proc is not None and client._proc is not helper
    finally:
        os_env.close()


def test_a_cancellation_escalation_after_answered_leaves_the_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed: list[object] = []
    monkeypatch.setattr(os_env_module, "kill_tree", killed.append)
    cancellation = os_env_module._HelperShellCancellation()
    helper = Mock(spec=subprocess.Popen)
    cancellation._helper = helper

    assert cancellation.answered() is False
    cancellation._kill_unanswered(helper)

    assert killed == []
    assert cancellation.answered() is False


# ---------------------------------------------------------------------------
# _read_impl — binary file handling
# ---------------------------------------------------------------------------

_BINARY = b"\x89PNG\r\n\x1a\n\x00\x01\x02\xff"


def test_read_impl_binary_descriptor_for_agent(tmp_path: Path) -> None:
    """With no byte cap (agent ``sys_os_read`` path) binary is not inlined.

    The base64 payload would be useless to the model and could saturate the
    context window, so only a descriptor is returned.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["content"] == ""
    assert result["total_bytes"] == len(_BINARY)
    # Not truncated — the payload was deliberately omitted, not cut short.
    assert result["truncated"] is False
    assert "note" in result


def test_read_impl_binary_inlined_within_cap(tmp_path: Path) -> None:
    """A byte cap larger than the file inlines the whole payload, untruncated.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_bytes=10 * 1024 * 1024)

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == _BINARY
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is False


def test_read_impl_binary_truncated_at_cap(tmp_path: Path) -> None:
    """A byte cap smaller than the file truncates and flags it.

    :returns: None.
    """
    f = tmp_path / "logo.png"
    f.write_bytes(_BINARY)

    result = _read_impl(f, offset=1, limit=2_000, max_bytes=4)

    assert base64.b64decode(result["content"]) == _BINARY[:4]
    assert result["returned_bytes"] == 4
    assert result["total_bytes"] == len(_BINARY)
    assert result["truncated"] is True


@pytest.mark.parametrize("kind", ["text", "binary", "large", "fifo", "outside"])
def test_regular_original_read_is_bounded(tmp_path: Path, kind: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = workspace / "file"
    if kind == "fifo":
        if not hasattr(os, "mkfifo"):
            pytest.skip("FIFO requires POSIX")
        os.mkfifo(path)
    elif kind == "outside":
        outside = tmp_path / "outside"
        outside.write_text("private")
        path.symlink_to(outside)
    else:
        path.write_bytes({"text": b"hello\n", "binary": b"\x00\xff", "large": b"x" * 20}[kind])
    result = _handle_helper_request(
        request={"op": "read", "path": "file", "max_bytes": 10, "regular_only": True},
        cwd=workspace,
        shell_path="/bin/sh",
        sandbox=_inactive_policy(),
    )
    if kind == "text":
        assert result["content"] == "hello\n"
    else:
        assert "error" in result


def _make_large_binary(path: Path, size: int) -> None:
    """Write a sparse file with a binary prefix and a logical size of *size*.

    The 8 KB binary prefix forces the prefix-sniff to classify it binary; the
    ``truncate`` extends the (sparse) file to *size* without writing the bytes,
    so the test stays cheap while exercising a large logical file.

    :returns: None.
    """
    with path.open("wb") as fh:
        fh.write(b"\xff\xfe\x00\x01" * 2_048)  # 8 KB of non-UTF-8 bytes
        fh.truncate(size)


def test_read_impl_binary_descriptor_does_not_read_whole_file(tmp_path: Path) -> None:
    """The descriptor path is O(1): it stats the size, never reading content.

    Regression guard for inlining the whole file (``path.read_bytes()``) just
    to compute ``total_bytes`` — which would OOM on large workspace blobs.

    :returns: None.
    """
    size = 256 * 1024 * 1024  # 256 MB logical, only ~8 KB on disk
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["total_bytes"] == size
    assert result["content"] == ""
    # A full read would have allocated ~256 MB; bounded reads stay tiny.
    assert peak < 10 * 1024 * 1024


def test_read_impl_binary_cap_reads_only_the_cap(tmp_path: Path) -> None:
    """The byte-capped path reads at most ``max_bytes``, not the file.

    :returns: None.
    """
    size = 256 * 1024 * 1024
    f = tmp_path / "big.bin"
    _make_large_binary(f, size)

    tracemalloc.start()
    try:
        result = _read_impl(f, offset=1, limit=2_000, max_bytes=16)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["returned_bytes"] == 16
    assert result["total_bytes"] == size
    assert result["truncated"] is True
    assert peak < 10 * 1024 * 1024


@pytest.mark.parametrize(
    ("file_size", "byte_cap"),
    [
        pytest.param(11 * 1024**2, 10 * 1024**2, id="11MiB-10MiB-cap"),
        pytest.param(1024**3, 64 * 1024, id="1GiB-64KiB-cap"),
    ],
)
def test_read_impl_text_cap_does_not_read_entire_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, file_size: int, byte_cap: int
) -> None:
    """Oversized files, even with a huge first line, only read a bounded prefix."""
    path = tmp_path / "oversized.txt"
    with path.open("wb") as fh:
        fh.write(b"x" * (byte_cap + 1))
        fh.truncate(file_size)
    assert path.stat().st_size == file_size

    reads: list[int] = []
    original_open = Path.open

    class BoundedReader(io.BufferedReader):
        def read(self, size: int = -1) -> bytes:
            assert 0 <= size <= byte_cap + 1, "attempted an unbounded file read"
            data = super().read(size)
            reads.append(len(data))
            return data

    def guarded_open(file_path, mode="r", *args, **kwargs):
        if file_path != path:
            return original_open(file_path, mode, *args, **kwargs)
        assert mode == "rb", "text reads must enforce the byte cap before decoding"
        return BoundedReader(io.FileIO(path, "r"))

    monkeypatch.setattr(Path, "open", guarded_open)
    tracemalloc.start()
    try:
        result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert result["encoding"] == "utf-8"
    assert result["content"] == "x" * byte_cap
    assert result["truncated"] is True
    assert result["total_lines"] is None
    assert sum(reads) <= byte_cap + 1 + 8192
    assert sum(reads) < file_size
    assert peak < max(4 * 1024**2, 4 * byte_cap)


@pytest.mark.parametrize(
    ("raw", "byte_cap", "expected", "truncated"),
    [
        (b"", 1, "", False),
        (b"abc", 3, "abc", False),
        (b"abcdef", 3, "abc", True),
        ("abcé".encode(), 4, "abc", True),
        ("abcé".encode(), 5, "abcé", False),
        ("a😀tail".encode(), 4, "a", True),
    ],
)
def test_read_impl_text_byte_cap_preserves_utf8(
    tmp_path: Path, raw: bytes, byte_cap: int, expected: str, truncated: bool
) -> None:
    """The byte cap distinguishes complete files from prefixes ending mid-codepoint."""
    path = tmp_path / "text.txt"
    path.write_bytes(raw)

    result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)

    assert result["encoding"] == "utf-8"
    assert result["content"] == expected
    assert result["truncated"] is truncated


def test_read_impl_invalid_utf8_after_sniff_falls_back_to_bounded_binary(tmp_path: Path) -> None:
    """A text prefix followed by invalid UTF-8 retains the byte cap on fallback."""
    path = tmp_path / "late-binary.dat"
    raw = b"a" * 8192 + b"\xff" + b"b" * 128
    byte_cap = 8192 + 64
    path.write_bytes(raw)

    result = _read_impl(path, offset=1, limit=None, max_bytes=byte_cap)

    assert result["encoding"] == "base64"
    assert base64.b64decode(result["content"]) == raw[:byte_cap]
    assert result["returned_bytes"] == byte_cap
    assert result["total_bytes"] == len(raw)
    assert result["truncated"] is True


def test_read_impl_multibyte_char_straddling_sniff_boundary_is_text(tmp_path: Path) -> None:
    """A multi-byte char split across the 8 KB sniff boundary stays text.

    The incremental decoder must treat the truncated trailing sequence as
    *incomplete*, not invalid — otherwise valid UTF-8 would be misread as
    binary purely because of where the prefix happened to be cut.

    :returns: None.
    """
    # 8 KB sniff window cuts the 3-byte '€' (0xE2 0x82 0xAC) at byte 8191.
    text = "a" * 8_190 + "€" + "tail\n"
    f = tmp_path / "wide.txt"
    f.write_text(text, encoding="utf-8")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "utf-8"
    assert result["content"] == text


def test_read_impl_nul_byte_file_classified_binary(tmp_path: Path) -> None:
    """A NUL byte marks a file binary even though ``\\x00`` is valid UTF-8.

    UTF-16/NUL-laden files decode cleanly as UTF-8, so without an explicit NUL
    check they'd be misread as text and line-windowed into garbage.

    :returns: None.
    """
    # UTF-16-LE-style ASCII: every byte is valid UTF-8, but the interleaved
    # NULs make this binary.
    f = tmp_path / "utf16.bin"
    f.write_bytes(b"H\x00e\x00l\x00l\x00o\x00")

    result = _read_impl(f, offset=1, limit=2_000)

    assert result["encoding"] == "base64"
    assert result["total_bytes"] == 10


# ---------------------------------------------------------------------------
# _child_shell_env — omnigent's own package root must not leak onto the
# PYTHONPATH of agent shell commands (it would shadow the project's packages).
# ---------------------------------------------------------------------------


def test_child_shell_env_strips_project_root_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """omnigent's project root is removed; a project entry is preserved.

    The helper prepends its project root to ``PYTHONPATH`` so it can import
    omnigent at startup. Commands the agent runs must not inherit that entry,
    or omnigent's ``site-packages`` shadows the project venv's own packages.

    :returns: None.
    """
    project_entry = "/opt/venvs/proj/lib/python3.13/site-packages"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))

    env = _child_shell_env()

    assert env["PYTHONPATH"] == project_entry


def test_child_shell_env_drops_var_when_only_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the sole entry is omnigent's root, ``PYTHONPATH`` is unset.

    Leaving an empty ``PYTHONPATH`` would put the shell command's cwd on
    ``sys.path``; dropping the var entirely avoids that surprise.

    :returns: None.
    """
    monkeypatch.setenv("PYTHONPATH", str(_project_root()))

    env = _child_shell_env()

    assert "PYTHONPATH" not in env


def test_child_shell_env_noop_without_pythonpath(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``PYTHONPATH`` in the parent env means nothing to strip.

    :returns: None.
    """
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")

    env = _child_shell_env()

    assert "PYTHONPATH" not in env
    assert env["PATH"] == "/usr/bin"


# ---------------------------------------------------------------------------
# End-to-end: the real helper must not leak omnigent's package root into a
# sys_os_shell command's PYTHONPATH. Guards the wiring in _shell_impl, not
# just _child_shell_env in isolation.
# ---------------------------------------------------------------------------


def test_shell_command_does_not_see_omnigent_project_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shell command's ``PYTHONPATH`` drops omnigent's root, keeps the rest.

    Spawns a real ``caller_process`` helper (``sandbox: none`` so it runs on
    every platform) with omnigent's root pre-seeded on ``PYTHONPATH`` — the
    same shape the helper spawn produces — and asserts the agent's command
    sees the sibling project entry but not omnigent's, so project subprocesses
    resolve their own packages.

    :returns: None.
    """
    project_entry = "/opt/venvs/proj/site-packages"
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([str(_project_root()), project_entry]))

    os_env = create_os_environment(
        OSEnvSpec(type="caller_process", sandbox=OSEnvSandboxSpec(type="none"))
    )
    assert os_env is not None
    try:
        result = asyncio.run(os_env.shell("echo PP=$PYTHONPATH"))
    finally:
        os_env.close()

    out = result.get("stdout", "")
    assert project_entry in out
    assert str(_project_root()) not in out


# ---------------------------------------------------------------------------
# Helper restarts: a request that may already have run is never sent twice.
# ---------------------------------------------------------------------------

_HELPER_BACKENDS = [
    "none",
    pytest.param(
        "linux_bwrap",
        marks=pytest.mark.skipif(
            sys.platform != "linux" or shutil.which("bwrap") is None,
            reason="requires Linux and bwrap",
        ),
    ),
]


def _helper_env(
    workspace: Path,
    backend: str,
    *,
    relaunch_when_stale: bool = False,
    env_passthrough: list[str] | None = None,
) -> CallerProcessOSEnvironment:
    os_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                type=backend,
                read_paths=[str(_project_root())],
                write_paths=["."],
                env_passthrough=env_passthrough,
            ),
        ),
        relaunch_when_stale=relaunch_when_stale,
    )
    assert isinstance(os_env, CallerProcessOSEnvironment)
    return os_env


@pytest.mark.parametrize("declares_stability", [False, True])
def test_reused_helper_requires_declared_launch_stability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, declares_stability: bool
) -> None:
    """A live helper is reusable only when its backend declares a stable fingerprint."""
    os_env = _helper_env(tmp_path, "none", relaunch_when_stale=True)
    helper = os_env._helper
    process = Mock()
    process.poll.return_value = None
    helper._proc = process
    helper._launch = (lambda: "stable", "stable" if declares_stability else None)
    start = Mock()
    monkeypatch.setattr(helper, "_start_locked", start)
    try:
        with helper._lock:
            helper._ensure_started_locked()
        if declares_stability:
            start.assert_not_called()
            process.terminate.assert_not_called()
            assert helper._proc is process
        else:
            start.assert_called_once_with()
            process.terminate.assert_called_once_with()
    finally:
        os_env.close()


@pytest.mark.posix_only
@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_reused_helper_refreshes_effective_parent_environment(
    tmp_path: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changed or removed inherited values relaunch; filtered-out values do not."""
    name = "TEST_HARMLESS_PASSTHROUGH"
    monkeypatch.setenv(name, "first")
    os_env = _helper_env(tmp_path, backend, relaunch_when_stale=True, env_passthrough=[name])
    command = 'printf "%s" "${TEST_HARMLESS_PASSTHROUGH-unset}"'
    try:
        assert asyncio.run(os_env.shell(command))["stdout"] == "first"
        first = os_env._helper._proc
        assert first is not None
        monkeypatch.setenv("TEST_HARMLESS_FILTERED", "changed")
        assert asyncio.run(os_env.shell(command))["stdout"] == "first"
        unchanged = os_env._helper._proc
        if backend == "none":
            assert unchanged is not first and first.poll() is not None
        else:
            assert unchanged is first

        monkeypatch.setenv(name, "second")
        assert asyncio.run(os_env.shell(command))["stdout"] == "second"
        changed = os_env._helper._proc
        assert changed is not None and changed is not unchanged
        assert unchanged is not None and unchanged.poll() is not None
        monkeypatch.delenv(name)
        assert asyncio.run(os_env.shell(command))["stdout"] == "unset"
        removed = os_env._helper._proc
        assert removed is not None and removed is not changed and changed.poll() is not None
        assert asyncio.run(os_env.shell(command))["stdout"] == "unset"
        assert os_env._helper._proc is removed
    finally:
        os_env.close()


@pytest.mark.parametrize(
    "backend",
    [
        *_HELPER_BACKENDS,
        pytest.param(
            "darwin_seatbelt",
            marks=pytest.mark.skipif(sys.platform != "darwin", reason="macOS only"),
        ),
    ],
)
def test_git_reads_preserve_filters_inside_the_session_sandbox(
    tmp_path: Path, backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    repo = workspace / "repo"
    repo.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("outside-sentinel")

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    git("init")
    (repo / "file").write_text("HELLO\n")
    (repo / "binary").write_bytes(b"\x00\xff")
    (repo / "large").write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "base")
    git("clone", "--bare", str(repo), str(tmp_path / "outside-git"))
    (workspace / "filter.sh").write_text(
        f"if cat {shlex.quote(str(outside))} >/dev/null 2>&1; then echo readable; "
        "else echo blocked; fi >../attempt\ntr '[:lower:]' '[:upper:]'\n"
    )
    git("config", "filter.guard.clean", "sh ../filter.sh")
    git("config", "filter.guard.required", "true")
    git("config", "core.fsmonitor", "touch ../fsmonitor-ran")
    (repo / ".git/info/attributes").write_text("file filter=guard\n")
    (repo / "file").write_text("hello\n")
    index = (repo / ".git/index").read_bytes()
    monkeypatch.setenv("HOME", str(workspace))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing-git-dir"))
    os_env = _helper_env(workspace, backend)
    try:
        result = os_env.run_git(["status", "--porcelain", "--", "file"], repo, 5)
        assert result.returncode == 0 and result.stdout == b"", result.stderr
        assert (workspace / "attempt").read_text().strip() == (
            "readable" if backend == "none" else "blocked"
        )
        assert not (workspace / "fsmonitor-ran").exists()
        assert (repo / ".git/index").read_bytes() == index
        (repo / "file").write_text("different\n")
        assert (
            os_env.run_git(["diff", "--numstat", "HEAD", "--", "file"], repo, 5).stdout
            == b"1\t1\tfile\n"
        )
        assert os_env.run_git(["show", "HEAD:binary"], repo, 5).stdout == b"\x00\xff"
        assert os_env.run_git(["show", "HEAD:missing"], repo, 5).returncode != 0
        with pytest.raises(OSError, match="10 MiB"):
            os_env.run_git(["show", "HEAD:large"], repo, 5)
        with pytest.raises(OSError, match="outside"):
            os_env.run_git(["status"], tmp_path, 5)
        if backend != "none":
            redirect = workspace / "redirect"
            redirect.mkdir()
            (redirect / ".git").write_text(f"gitdir: {tmp_path}/outside-git\n")
            assert os_env.run_git(["show", "HEAD:binary"], redirect, 5).returncode != 0
    finally:
        os_env.close()

    if backend == "none":
        return
    (repo / ".git/info/attributes").unlink()
    scratch_env = create_os_environment(
        OSEnvSpec(
            type="caller_process",
            cwd=str(workspace),
            sandbox=OSEnvSandboxSpec(
                type=backend,
                read_paths=[str(_project_root()), str(workspace)],
            ),
            start_in_scratch=True,
        )
    )
    assert scratch_env is not None
    try:
        assert scratch_env.run_git(["status", "--porcelain"], repo, 5).returncode == 0
        assert scratch_env.run_git(["show", "HEAD:binary"], repo, 5).stdout == b"\x00\xff"
        with pytest.raises(OSError, match="outside"):
            scratch_env.run_git(["status"], tmp_path, 5)
    finally:
        scratch_env.close()


def test_git_read_timeout_survives_helper_transport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os_env = _helper_env(tmp_path, "none")

    def timed_out(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired("git", 0.1)

    monkeypatch.setattr(subprocess, "run", timed_out)
    monkeypatch.setattr(
        os_env._helper,
        "request",
        lambda request: _handle_helper_request(
            request=request, cwd=tmp_path, shell_path="/bin/sh", sandbox=_inactive_policy()
        ),
    )
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            os_env.run_git(["status", "--porcelain"], tmp_path, 0.1)
        with pytest.raises(OSError, match="Invalid Git"):
            os_env.run_git(["config", "core.worktree", "/outside"], tmp_path, 1)
    finally:
        os_env.close()


def test_git_read_deadline_includes_waiting_for_the_helper(tmp_path: Path) -> None:
    os_env = _helper_env(tmp_path, "none")
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with os_env._helper._lock:
                result = executor.submit(os_env.run_git, ["status"], tmp_path, 0.02)
                with pytest.raises(subprocess.TimeoutExpired):
                    result.result(timeout=1)
            assert os_env._helper._proc is None
    finally:
        os_env.close()


class _UnsentRequest:
    """Helper stdin that fails like a dead pipe, so the helper never sees the request."""

    def __init__(self, stdin: IO[str]) -> None:
        self._stdin = stdin

    def write(self, text: str) -> int:
        raise BrokenPipeError("helper pipe is closed")

    def flush(self) -> None:
        self._stdin.flush()

    def close(self) -> None:
        self._stdin.close()


class _UnreadReply:
    """Helper stdout whose helper is killed before its reply is read."""

    def __init__(self, helper: subprocess.Popen[str]) -> None:
        assert helper.stdout is not None
        self._helper = helper
        self._stdout = helper.stdout

    def readline(self) -> str:
        self._helper.kill()
        self._helper.wait(timeout=10)
        return ""

    def close(self) -> None:
        self._stdout.close()


@pytest.mark.parametrize("failure_at", ["write", "flush"])
@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"op": "read", "path": "notes.txt"}, id="read"),
        pytest.param({"op": "write", "path": "notes.txt", "content": "next"}, id="write"),
        pytest.param(
            {"op": "edit", "path": "notes.txt", "oldText": "before", "newText": "after"},
            id="edit",
        ),
        pytest.param({"op": "delete", "path": "notes.txt"}, id="delete"),
        pytest.param({"op": "shell", "command": "true", "timeout": 1}, id="shell"),
    ],
)
def test_helper_send_failure_does_not_prove_the_request_was_undelivered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    failure_at: str,
) -> None:
    helper = _HelperProcessClient(cwd=tmp_path, shell_path="/bin/sh", sandbox=_inactive_policy())
    delivered: list[dict[str, object]] = []
    processes: list[Mock] = []

    def start() -> None:
        if helper._proc is not None:
            return
        first = not processes
        process = Mock()

        def write(line: str) -> int:
            delivered.append(json.loads(line))
            if first and failure_at == "write":
                raise BrokenPipeError("request accepted before the write failed")
            return len(line)

        process.stdin.write.side_effect = write
        if first and failure_at == "flush":
            process.stdin.flush.side_effect = BrokenPipeError(
                "request accepted before flush failed"
            )
        process.stdout.readline.return_value = '{"content": "observed"}\n'
        processes.append(process)
        helper._proc = process

    def stop() -> None:
        helper._proc = None

    monkeypatch.setattr(helper, "_ensure_started_locked", start)
    monkeypatch.setattr(helper, "_stop_locked", stop)
    try:
        result = helper.request(payload)
        if payload["op"] == "read":
            assert result == {"content": "observed"}
            assert delivered == [payload, payload]
            assert len(processes) == 2
        else:
            assert "may already have run" in result.get("error", ""), result
            assert "not sent again" in result["error"]
            assert delivered == [payload]
            assert len(processes) == 1 and helper._proc is None
            assert helper.request({"op": "read", "path": "notes.txt"}) == {"content": "observed"}
            assert delivered == [payload, {"op": "read", "path": "notes.txt"}]
    finally:
        helper.close()


def _fail_next_request(
    os_env: CallerProcessOSEnvironment, *, delivered: bool
) -> subprocess.Popen[str]:
    helper = os_env._helper._proc
    assert helper is not None and helper.stdin is not None
    if delivered:
        helper.stdout = _UnreadReply(helper)  # type: ignore[assignment]
    else:
        helper.stdin = _UnsentRequest(helper.stdin)  # type: ignore[assignment]
    return helper


@pytest.mark.parametrize("stderr_text", ["", "helper startup failed\n", "helper failed: café\n"])
@pytest.mark.parametrize("encoding", ["utf-8", "latin-1"])
def test_helper_exit_detail_does_not_wait_for_stderr_eof(
    tmp_path: Path, stderr_text: str, encoding: str
) -> None:
    os_env = _helper_env(tmp_path, "none")
    read_fd, write_fd = os.pipe()
    try:
        with (
            os.fdopen(read_fd, "r", encoding=encoding) as stderr_reader,
            os.fdopen(write_fd, "wb", buffering=0) as stderr_writer,
        ):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import os, sys; os.close(1); "
                    "os.write(2, sys.argv[1].encode(sys.argv[2])); os._exit(7)",
                    stderr_text,
                    encoding,
                ],
                stdout=subprocess.PIPE,
                stderr=stderr_writer,
                text=True,
                encoding=encoding,
            )
            process.stderr = stderr_reader
            os_env._helper._proc = process
            assert process.stdout is not None
            assert process.stdout.read() == ""
            # A surviving descendant can keep this pipe open after the helper exits.
            with ThreadPoolExecutor(max_workers=1) as executor:
                result = executor.submit(os_env._helper._helper_exit_detail_locked)
                try:
                    detail = result.result(timeout=5)
                finally:
                    stderr_writer.close()
            assert process.wait(timeout=10) == 7
            expected = "OS environment helper exited with code 7"
            if stderr_text:
                expected += f": {stderr_text.strip()}"
            assert detail == expected
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_shell_command_is_not_rerun_when_its_helper_dies_before_replying(
    tmp_path: Path, backend: str
) -> None:
    """A command that ran before its helper died is reported, not run again."""
    workspace = tmp_path.resolve()
    os_env = _helper_env(workspace, backend)
    try:
        result = asyncio.run(os_env.shell("echo once >> marker.txt; kill -9 $PPID"))
        assert "may already have run" in result.get("error", ""), result
        assert (workspace / "marker.txt").read_text() == "once\n"
        after = asyncio.run(os_env.shell("echo next"))
        assert after.get("stdout") == "next\n", after
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
@pytest.mark.parametrize("config_file_transport", [False, True], ids=["native", "config-file"])
def test_read_is_answered_by_a_new_helper_when_the_first_dies_before_replying(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
    config_file_transport: bool,
) -> None:
    """Read retries and helper cleanup work with either config transport."""

    created_scratch_dirs: list[Path] = []
    create_tmpdir = os_env_module.create_private_tmpdir

    def track_tmpdir() -> Path:
        path = create_tmpdir()
        created_scratch_dirs.append(path)
        return path

    monkeypatch.setattr(os_env_module, "create_private_tmpdir", track_tmpdir)
    if config_file_transport:
        monkeypatch.setattr(os_env_module, "IS_WINDOWS", True)
    workspace = tmp_path.resolve()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(workspace / "parent-runtime"))
    (workspace / "notes.txt").write_text("kept\n")
    os_env = _helper_env(workspace, backend)
    try:
        if config_file_transport:
            spawn = Mock(side_effect=OSError("controlled helper spawn failure"))
            with monkeypatch.context() as failed_spawn:
                failed_spawn.setattr(os_env_module.subprocess, "Popen", spawn)
                with pytest.raises(OSError, match="controlled helper spawn failure"):
                    asyncio.run(os_env.read("notes.txt"))
            if backend == "none":
                assert spawn.call_args.kwargs["env"]["XDG_RUNTIME_DIR"] == str(
                    workspace / "parent-runtime"
                )
            assert created_scratch_dirs and all(not path.exists() for path in created_scratch_dirs)
            assert os_env._helper._tmpdir is None
        assert asyncio.run(os_env.read("notes.txt")).get("content") == "kept\n"
        first_scratch_dir = os_env._helper._tmpdir
        if first_scratch_dir is not None:
            assert not (first_scratch_dir / "helper-config.json").exists()
        dead_helper = _fail_next_request(os_env, delivered=True)
        result = asyncio.run(os_env.read("notes.txt"))
        assert result.get("content") == "kept\n", result
        assert os_env._helper._proc is not dead_helper
        if first_scratch_dir is not None:
            assert not first_scratch_dir.exists()

        os_env.close()
        os_env = _helper_env(workspace, backend, relaunch_when_stale=True)
        helper = os_env._helper
        # Empty sources exercise credential refresh without an upstream.
        helper.sandbox.credential_proxy = CredentialProxySpec(entries=[])
        start_helper = helper._start_locked
        started_helpers: list[subprocess.Popen[str]] = []
        started_scratch_dirs: list[Path | None] = []

        def start_with_lost_first_reply() -> None:
            start_helper()
            assert helper._proc is not None
            started_helpers.append(helper._proc)
            started_scratch_dirs.append(helper._tmpdir)
            if len(started_helpers) == 1:
                _fail_next_request(os_env, delivered=True)

        monkeypatch.setattr(helper, "_start_locked", start_with_lost_first_reply)
        result = asyncio.run(os_env.read("notes.txt"))
        assert result.get("content") == "kept\n", result
        assert len(started_helpers) == 2
        assert helper._proc is started_helpers[-1] and helper._proc is not started_helpers[0]
        first_scratch_dir = started_scratch_dirs[0]
        if first_scratch_dir is not None:
            assert not first_scratch_dir.exists()
        if helper._tmpdir is not None:
            assert not (helper._tmpdir / "helper-config.json").exists()
    finally:
        os_env.close()
    assert all(not path.exists() for path in created_scratch_dirs)


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
def test_mutation_send_failure_requires_an_explicit_retry(tmp_path: Path, backend: str) -> None:
    """A failed send leaves delivery uncertain even when this fault sent no bytes."""
    workspace = tmp_path.resolve()
    os_env = _helper_env(workspace, backend)
    try:
        assert asyncio.run(os_env.shell("true")).get("exit_code") == 0
        first_helper = _fail_next_request(os_env, delivered=False)
        result = asyncio.run(os_env.shell("echo once >> marker.txt"))
        assert "may already have run" in result.get("error", ""), result
        assert not (workspace / "marker.txt").exists()
        assert os_env._helper._proc is None
        result = asyncio.run(os_env.shell("echo once >> marker.txt"))
        assert result.get("exit_code") == 0, result
        assert (workspace / "marker.txt").read_text() == "once\n"
        assert os_env._helper._proc is not first_helper
    finally:
        os_env.close()


@pytest.mark.parametrize("backend", _HELPER_BACKENDS)
@pytest.mark.parametrize("timeout_child", [False, True], ids=["completed", "timed-out-child"])
def test_close_stops_the_helper_and_releases_its_spawner_thread(
    tmp_path: Path, backend: str, timeout_child: bool
) -> None:
    """Closing ends the helper and its spawning thread, and can be repeated."""
    (tmp_path / "notes.txt").write_text("kept\n")
    os_env = _helper_env(tmp_path.resolve(), backend)
    if timeout_child:
        pid_file = tmp_path / "child.pid"
        try:
            result = asyncio.run(
                os_env.shell(f"sleep 30 & echo $! > {shlex.quote(str(pid_file))}", timeout=1)
            )
            assert result.get("timed_out") is True
            child_pid = int(pid_file.read_text())
            # The sandbox may have a private PID namespace; inspect it there.
            check = (
                "import psutil; "
                f"print({child_pid} in [p.pid for p in psutil.process_iter(['status']) "
                "if p.info['status'] != psutil.STATUS_ZOMBIE])"
            )
            status = asyncio.run(
                os_env.shell(f"{shlex.quote(sys.executable)} -c {shlex.quote(check)}")
            )
            assert status.get("stdout", "").strip() == "False", status
        except BaseException:
            try:
                with suppress(Exception):
                    if pid_file.exists():
                        asyncio.run(os_env.shell(f"kill -9 {int(pid_file.read_text())}"))
            finally:
                os_env.close()
            raise
    assert asyncio.run(os_env.read("notes.txt")).get("content") == "kept\n"
    helper = os_env._helper._proc
    assert helper is not None
    spawner_threads = list(os_env._helper._spawner._threads)
    assert spawner_threads
    os_env.close()
    assert helper.wait(timeout=10) is not None
    for thread in spawner_threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    os_env.close()
    assert asyncio.run(os_env.shell("true")) == {"error": "OS environment helper is closed"}
