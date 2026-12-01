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


def test_bootstrap_releases_nonowning_output_descriptors_before_waiting_for_completion() -> None:
    import os

    with contextlib.ExitStack() as stack:
        streams = []
        readers = []
        for text in ("stdout", "stderr"):
            reader, writer = os.pipe()
            stack.callback(os.close, reader)
            stack.callback(os.close, writer)
            os.set_blocking(reader, False)
            stream = stack.enter_context(
                io.TextIOWrapper(io.FileIO(writer, "wb", closefd=False), encoding="utf-8")
            )
            stream.write(text)
            streams.append(stream)
            readers.append(reader)
        stdout, stderr = streams
        with os.fdopen(os.dup(stdout.fileno()), "wb", buffering=0) as descendant:
            bootstrap._release_output(stdout, stderr)
            assert os.read(readers[0], 1024) == b"stdout"
            assert os.read(readers[1], 1024) == b"stderr"
            assert os.read(readers[1], 1) == b""
            descendant.write(b"descendant")
            assert os.read(readers[0], 1024) == b"descendant"
            with pytest.raises(BlockingIOError):
                os.read(readers[0], 1)
        assert os.read(readers[0], 1) == b""
        for stream in streams:
            assert not stream.closed
            stream.write("shutdown flush")
            stream.flush()


@pytest.fixture
def launch_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[SimpleNamespace]:
    case = SimpleNamespace(
        request=StandaloneShellRequest(),
        mode="complete",
        config=None,
        admission=None,
        completion=None,
        completion_received=threading.Event(),
        result_sent=threading.Event(),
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
    capture.result.return_value = capture.partial_result.return_value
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
        if (
            case.mode in {"complete", "nonzero"}
            and case.request.admitted
            and not case.stopped.is_set()
        ):
            case.completion_received.wait(0.5)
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
                        case.result_sent.set()
                    if case.mode in {"complete", "nonzero"}:
                        case.completion = bootstrap._read_frame(peer, 128)
                        case.completion_received.set()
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


def test_owner_loss_retires_bootstrap_even_when_group_signals_are_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    terminate = Mock()
    monkeypatch.setattr(
        bootstrap,
        "os",
        SimpleNamespace(
            getpid=lambda: 713260,
            killpg=Mock(side_effect=PermissionError("group signaling denied")),
            kill=terminate,
        ),
    )
    with pytest.raises(PermissionError, match="group signaling denied"):
        bootstrap._abort_group()
    terminate.assert_called_once_with(713260, signal.SIGKILL)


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
    assert case.events == (
        [("tree", 713260), ("group", 713260), ("wait", 713260)]
        if mode == "timeout"
        else [("wait", 713260)]
    )
    if mode != "timeout":
        assert case.completion == f"complete:{case.config['token']}".encode()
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
    case.mode = "cancel-admitted"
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
        with pytest.raises(RequestCancelled):
            _launch(case, tmp_path)
    case.process.wait.assert_called_once()
    assert case.events == [("tree", 713260), ("group", 713260), ("wait", 713260)]
    if failure == "permission":
        case.process.kill.assert_called_once_with()


def test_high_numbered_control_sockets_support_both_startup_directions(
    monkeypatch: pytest.MonkeyPatch, launch_case: SimpleNamespace, tmp_path: Path
) -> None:
    import fcntl
    import os
    import resource

    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard <= 2048:
        pytest.skip("requires a file descriptor limit above 2048")
    if soft <= 2048:
        resource.setrlimit(resource.RLIMIT_NOFILE, (2049, hard))
    pair = socket.socketpair
    descriptors: list[int] = []

    def high_pair() -> tuple[socket.socket, socket.socket]:
        parent, child = pair()
        try:
            descriptor = fcntl.fcntl(parent.fileno(), fcntl.F_DUPFD, 2048)
            os.set_inheritable(descriptor, False)
            descriptors.append(descriptor)
            return socket.socket(fileno=descriptor), child
        finally:
            parent.close()

    monkeypatch.setattr(shell_request.socket, "socketpair", high_pair)
    try:
        assert _launch(launch_case, tmp_path).exit_code == 0
        assert launch_case.request.admitted and launch_case.completion_received.is_set()
        assert descriptors[0] >= 2048
        with pytest.raises(OSError):
            os.fstat(descriptors[0])
    finally:
        if soft <= 2048:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def test_verbose_output_does_not_inspect_the_process_tree_for_every_chunk(
    monkeypatch: pytest.MonkeyPatch, launch_case: SimpleNamespace, tmp_path: Path
) -> None:
    case = launch_case
    clock = [0.0]
    monkeypatch.setattr(shell_request, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    read = case.request._read_frame

    def pending_result(control: socket.socket, pending: bytearray) -> bytes | None:
        if case.request.admitted:
            if case.capture.poll.call_count < 100:
                return None
            assert case.result_sent.wait(1)
        return read(control, pending)

    def drain(_timeout: float) -> bool:
        clock[0] += 0.001
        return True

    monkeypatch.setattr(case.request, "_read_frame", pending_result)
    case.capture.poll.side_effect = drain
    assert _launch(case, tmp_path).exit_code == 0
    assert case.capture.poll.call_count >= 100
    assert shell_request.refresh_process_tree.call_count <= 3


def test_output_eof_waits_for_the_exit_frame_without_spinning(
    monkeypatch: pytest.MonkeyPatch, launch_case: SimpleNamespace, tmp_path: Path
) -> None:
    case = launch_case
    selector_factory = shell_request.selectors.DefaultSelector
    waits = []
    reads = 0
    read_frame = case.request._read_frame

    def observe_selector():
        selector = selector_factory()
        select = selector.select

        def wait(timeout=None):
            if case.request.admitted and any(
                key.events & shell_request.selectors.EVENT_READ
                for key in selector.get_map().values()
            ):
                waits.append(timeout)
            return select(timeout)

        monkeypatch.setattr(selector, "select", wait)
        return selector

    def delay_exit(control: socket.socket, pending: bytearray) -> bytes | None:
        nonlocal reads
        if case.request.admitted and not waits:
            reads += 1
            assert reads < 3, "Output EOF caused control reads without a readiness wait"
            return None
        return read_frame(control, pending)

    monkeypatch.setattr(shell_request.selectors, "DefaultSelector", observe_selector)
    monkeypatch.setattr(case.request, "_read_frame", delay_exit)
    assert _launch(case, tmp_path).exit_code == 0
    assert waits and all(0 < timeout <= shell_request._POLL_S for timeout in waits)
    assert reads == 1


def test_unresponsive_normal_retirement_falls_back_to_teardown_without_replay(
    launch_case: SimpleNamespace, tmp_path: Path
) -> None:
    case = launch_case
    wait = case.process.wait.side_effect
    attempts = 0

    def blocked_wait(*, timeout: float) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            assert case.completion_received.wait(1)
            case.events.append(("wait-timeout", case.process.pid))
            raise subprocess.TimeoutExpired("bootstrap", timeout)
        return wait(timeout=timeout)

    case.process.wait.side_effect = blocked_wait
    with pytest.raises(subprocess.TimeoutExpired):
        _launch(case, tmp_path)
    assert case.request.admitted and case.spawn.call_count == 1
    assert case.events == [
        ("wait-timeout", 713260),
        ("tree", 713260),
        ("group", 713260),
        ("wait", 713260),
    ]


@pytest.mark.parametrize("ending", ["complete", "not-admitted", "uncertain", "retirement"])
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
            request.admitted = ending in {"uncertain", "retirement"}
            request.run.return_value = ShellRequestResult(
                CapturedOutput("ok"), CapturedOutput(""), 0, False, "utf-8"
            )
            if ending != "complete":
                request.run.side_effect = (
                    subprocess.TimeoutExpired("bootstrap", 2)
                    if ending == "retirement"
                    else OSError("lost")
                )
            result = warm.standalone_shell("true", 7, 99, request)
            if ending == "complete":
                assert result["stdout"] == "ok"
            else:
                assert ("may already have run" in result["error"]) is (
                    ending in {"uncertain", "retirement"}
                )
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
