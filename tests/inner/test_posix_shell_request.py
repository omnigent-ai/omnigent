"""Standalone shell ownership with all process creation and signaling replaced."""

from __future__ import annotations

import contextlib
import io
import json
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from omnigent.inner import _posix_shell_bootstrap as bootstrap
from omnigent.inner import _posix_shell_request as shell_request
from omnigent.inner import os_env as os_env_module
from omnigent.inner._bounded_output import BoundedPipeCapture, CapturedOutput
from omnigent.inner._posix_shell_request import StandaloneShellRequest
from omnigent.inner._shell_request import RequestCancelled, ShellRequestResult
from omnigent.inner.os_env import _HelperProcessClient, _PreparedHelper
from omnigent.inner.sandbox import SandboxPolicy

pytestmark = pytest.mark.posix_only


def _policy(cwd: Path) -> SandboxPolicy:
    return SandboxPolicy(
        backend_type="none",
        active=False,
        read_roots=None,
        write_roots=[cwd],
        write_files=[],
        allow_network=False,
    )


@pytest.fixture
def launch_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[SimpleNamespace]:
    case = SimpleNamespace(
        request=StandaloneShellRequest(),
        mode="complete",
        config=None,
        admission=None,
        events=[],
        peer=None,
        thread=None,
        stopped=threading.Event(),
    )
    process = MagicMock(spec=subprocess.Popen)
    process.pid = 713260
    process.stdin = None
    process.stdout, process.stderr = io.BytesIO(), io.BytesIO()
    case.process = process
    capture = MagicMock(spec=BoundedPipeCapture)
    capture.poll.side_effect = lambda timeout: (
        case.stopped.wait(timeout) if case.mode == "timeout" else True
    )
    capture.partial_result.return_value = (CapturedOutput("result\n", 4), CapturedOutput("detail"))
    case.capture = capture
    case.capture_factory = Mock(return_value=capture)
    monkeypatch.setattr(shell_request, "BoundedPipeCapture", case.capture_factory)
    monkeypatch.setattr(shell_request, "remember_process_group", Mock())
    monkeypatch.setattr(shell_request, "refresh_process_tree", Mock())
    monkeypatch.setattr(shell_request, "kill_tree", lambda p: case.events.append(("tree", p.pid)))
    monkeypatch.setattr(
        shell_request,
        "os",
        SimpleNamespace(
            name="posix",
            getpgrp=lambda: 123,
            killpg=lambda pid, sig: case.events.append(("group", pid)),
        ),
    )

    def retire(*, timeout: float) -> int:
        case.events.append(("wait", process.pid))
        case.stopped.set()
        if case.peer is not None:
            with contextlib.suppress(OSError):
                case.peer.shutdown(socket.SHUT_RDWR)
        if case.thread is not None:
            case.thread.join(timeout=2)
            assert not case.thread.is_alive()
        return -9

    process.wait.side_effect = retire

    def spawn(argv: list[str], env: dict[str, str], descriptors: tuple[int, ...]) -> Mock:
        import os

        peer = socket.socket(fileno=os.dup(descriptors[0]))
        peer.settimeout(2)
        case.peer = peer

        def emulate() -> None:
            try:
                with peer:
                    config = json.loads(bootstrap._read_frame(peer, bootstrap._MAX_CONFIG_BYTES))
                    case.config = config
                    token = config["token"]
                    if case.mode == "ready-lost":
                        return
                    if case.mode == "cancel-ready":
                        case.request.cancel()
                    encoding = "unknown-codec" if case.mode == "encoding" else "utf-8"
                    ready_token = "0" * 64 if case.mode == "token" else token
                    peer.sendall(f"ready:{ready_token}:{encoding}\n".encode())
                    case.admission = bootstrap._read_frame(peer, 128)
                    if case.mode == "cancel-admitted":
                        case.request.cancel()
                    elif case.mode == "exit-lost":
                        return
                    elif case.mode not in {"timeout", "cancel-ready"}:
                        code = (
                            "invalid"
                            if case.mode == "exit-invalid"
                            else "7"
                            if case.mode == "nonzero"
                            else "0"
                        )
                        peer.sendall(f"exit:{token}:{code}\n".encode())
                    case.stopped.wait(3)
            except (ConnectionError, OSError, ValueError):
                pass

        case.thread = threading.Thread(target=emulate, daemon=True)
        case.thread.start()
        return process

    case.spawn = Mock(side_effect=spawn)
    try:
        yield case
    finally:
        retire(timeout=2)


def _launch(case: SimpleNamespace, cwd: Path) -> ShellRequestResult:
    return case.request.run(
        argv=["/bin/sh", "-c", "private-command"],
        cwd=cwd,
        policy=_policy(cwd),
        launcher_env={"PATH": "/trusted"},
        command_env={"HTTP_PROXY": "private-token"},
        timeout=1,
        max_output=17,
        spawn=case.spawn,
    )


@pytest.mark.parametrize("mode", ["complete", "nonzero", "timeout"])
def test_standalone_results_keep_configuration_private_and_retire_before_reaping(
    launch_case: SimpleNamespace, tmp_path: Path, mode: str
) -> None:
    case = launch_case
    case.mode = mode
    result = _launch(case, tmp_path)
    assert result.stdout == CapturedOutput("result\n", 4)
    assert result.exit_code == (None if mode == "timeout" else 7 if mode == "nonzero" else 0)
    assert result.timed_out is (mode == "timeout")
    assert result.encoding == "utf-8"
    assert case.request.admitted
    assert case.config["env"] == {"HTTP_PROXY": "private-token"}
    assert case.admission == f"admit:{case.config['token']}".encode()
    argv, env, descriptors = case.spawn.call_args.args
    assert argv[:3] == [sys.executable, "-P", "-c"]
    assert "private-command" not in argv and "private-token" not in str(argv)
    assert env == {"PATH": "/trusted"} and len(descriptors) == 1
    assert case.events == [("tree", 713260), ("group", 713260), ("wait", 713260)]
    case.process.poll.assert_not_called()
    case.capture_factory.assert_called_once_with(
        case.process.stdout,
        case.process.stderr,
        encoding="utf-8",
        max_chars=17,
    )
    case.capture.close.assert_called_once_with()


@pytest.mark.parametrize(
    "mode,admitted,error",
    [
        ("ready-lost", False, OSError),
        ("token", False, OSError),
        ("encoding", False, OSError),
        ("exit-lost", True, OSError),
        ("exit-invalid", True, OSError),
        ("cancel-ready", False, RequestCancelled),
        ("cancel-admitted", True, RequestCancelled),
    ],
)
def test_standalone_faults_never_replay_and_always_retire_the_owned_launcher(
    launch_case: SimpleNamespace,
    tmp_path: Path,
    mode: str,
    admitted: bool,
    error: type[Exception],
) -> None:
    case = launch_case
    case.mode = mode
    with pytest.raises(error):
        _launch(case, tmp_path)
    assert case.request.admitted is admitted
    assert case.spawn.call_count == 1
    assert case.events == [("tree", 713260), ("group", 713260), ("wait", 713260)]
    assert case.process.stdout.closed and case.process.stderr.closed
    assert not case.thread.is_alive()


@pytest.mark.parametrize("failure", ["gone", "permission", "other"])
def test_group_signal_races_cannot_skip_reaping_the_pinned_launcher(
    monkeypatch: pytest.MonkeyPatch, launch_case: SimpleNamespace, tmp_path: Path, failure: str
) -> None:
    case = launch_case
    error = {
        "gone": ProcessLookupError(3, "group exited"),
        "permission": PermissionError(1, "group contains only exited processes"),
        "other": OSError(5, "unexpected group failure"),
    }[failure]

    def signal_group(pid: int, _signal: int) -> None:
        case.events.append(("group", pid))
        raise error

    monkeypatch.setattr(shell_request.os, "killpg", signal_group)
    if failure == "other":
        with pytest.raises(OSError, match="unexpected group failure"):
            _launch(case, tmp_path)
    else:
        assert _launch(case, tmp_path).exit_code == 0
    case.process.wait.assert_called_once()
    assert case.events == [("tree", 713260), ("group", 713260), ("wait", 713260)]
    if failure == "permission":
        case.process.kill.assert_called_once_with()


@pytest.mark.parametrize("ending", ["complete", "not-admitted", "uncertain"])
def test_disposable_shell_resources_do_not_borrow_the_warm_helper_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ending: str
) -> None:
    warm = _HelperProcessClient(cwd=tmp_path, shell_path="/bin/sh", sandbox=_policy(tmp_path))
    warm._tmpdir = tmp_path / "warm"
    warm._tmpdir.mkdir()
    warm._egress_auth_token = "warm-token"
    owners: list[_HelperProcessClient] = []
    directories: list[Path] = []

    def prepare(owner: _HelperProcessClient) -> _PreparedHelper:
        assert owner is not warm and owner._proc is None
        owners.append(owner)
        owner._tmpdir = tmp_path / f"shell-{len(owners)}"
        owner._tmpdir.mkdir()
        directories.append(owner._tmpdir)
        owner._egress_auth_token = f"shell-token-{len(owners)}"
        return _PreparedHelper(owner.sandbox, tmp_path, {"HTTP_PROXY": "http://127.0.0.1:1234"})

    monkeypatch.setattr(_HelperProcessClient, "_prepare_locked", prepare)
    monkeypatch.setattr(
        _HelperProcessClient,
        "_start_locked",
        Mock(side_effect=AssertionError("full helper started")),
    )
    try:
        for _ in range(2):
            request = Mock(spec=StandaloneShellRequest)
            request.admitted = ending == "uncertain"
            request.run.return_value = ShellRequestResult(
                CapturedOutput("ok"), CapturedOutput(""), 0, False, "utf-8"
            )
            if ending != "complete":
                request.run.side_effect = OSError("lost")
            result = warm.standalone_shell("true", 7, 99, request)
            if ending == "complete":
                assert result["stdout"] == "ok"
            else:
                assert ("may already have run" in result["error"]) is (ending == "uncertain")
            assert request.run.call_count == 1
            values = request.run.call_args.kwargs
            assert (
                values["command_env"]["HTTP_PROXY"]
                == f"http://omnigent:shell-token-{len(owners)}@127.0.0.1:1234"
            )
            assert values["launcher_env"]["HTTP_PROXY"] == "http://127.0.0.1:1234"
            assert warm._tmpdir.exists() and warm._egress_auth_token == "warm-token"
            assert all(not path.exists() for path in directories)
        assert len(owners) == 2
    finally:
        warm.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["persistent", "fork", "scratch", "copy-on-write", "backend"])
async def test_standalone_mode_preserves_special_environment_lifetimes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    environment = os_env_module.create_os_environment(
        OSEnvSpec(cwd=str(tmp_path), sandbox=OSEnvSandboxSpec(type="none")),
        disposable_shell=True,
    )
    assert isinstance(environment, os_env_module.CallerProcessOSEnvironment)
    if mode == "persistent":
        environment._disposable_shell = False
    elif mode == "fork":
        environment.spec.fork = True
    elif mode == "scratch":
        environment._start_in_scratch = True
    elif mode == "copy-on-write":
        environment._copy_on_write_environment = Mock()
    else:
        monkeypatch.setattr(shell_request, "supports_standalone_shell", lambda _: False)
    legacy = Mock(return_value={"stdout": "legacy", "exit_code": 0})
    standalone = Mock(side_effect=AssertionError("special environment used standalone launch"))
    monkeypatch.setattr(environment._helper, "request", legacy)
    monkeypatch.setattr(environment._helper, "standalone_shell", standalone)
    try:
        assert await environment.shell("true", timeout=7) == {"stdout": "legacy", "exit_code": 0}
        legacy.assert_called_once_with({"op": "shell", "command": "true", "timeout": 7})
        standalone.assert_not_called()
    finally:
        environment.close()
