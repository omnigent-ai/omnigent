"""Standalone shell ownership with all process creation and signaling replaced."""

from __future__ import annotations

import contextlib
import errno
import io
import json
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock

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


@pytest.mark.parametrize("failure", ["rejected", "partial", "owner-lost", "owner-partial"])
def test_bootstrap_retires_the_command_on_admission_failure_or_owner_loss(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: str
) -> None:
    token = "a" * 64
    config = {
        "token": token,
        "argv": ["/bin/sh", "-c", "true"],
        "cwd": str(tmp_path),
        "env": {},
        "separate_group": True,
    }
    frames = [json.dumps(config).encode() + b"\n"]
    if failure == "rejected":
        frames.append(b"reject\n")
    elif failure == "partial":
        frames.extend([f"admit:{token[:12]}".encode(), b""])
    else:
        frames.append(f"admit:{token}\n".encode())
        if failure == "owner-partial":
            frames.append(f"complete:{token[:12]}".encode())
        frames.append(b"")
    control = Mock(spec=socket.socket)
    control.recv.side_effect = frames
    command = Mock(spec=bootstrap._CommandGroup)
    command.aborted = False
    prepare = Mock(return_value=(command, "utf-8"))
    signal_handler = Mock()
    abort_group = Mock(side_effect=SystemExit("simulated group termination"))
    release_output = Mock()
    owner = Mock()
    watchers = []

    def watch_owner(*, target, name, daemon):
        assert name == "shell-owner" and daemon
        watchers.append(target)
        return owner

    # Execute the actual watcher at the command's wait, with no background scheduling.
    command.wait_status.side_effect = lambda: watchers[0]()
    monkeypatch.setattr(
        bootstrap,
        "os",
        SimpleNamespace(getpid=lambda: 713260, getpgrp=lambda: 713260, path=bootstrap.os.path),
    )
    monkeypatch.setattr(bootstrap.signal, "signal", signal_handler)
    monkeypatch.setattr(bootstrap, "_CAN_PIN_COMMAND", True)
    monkeypatch.setattr(bootstrap, "_prepare_command", prepare)
    monkeypatch.setattr(bootstrap, "_abort_group", abort_group)
    monkeypatch.setattr(bootstrap, "_release_output", release_output)
    monkeypatch.setattr(
        bootstrap,
        "threading",
        SimpleNamespace(Event=threading.Event, Lock=threading.Lock, Thread=watch_owner),
    )
    owner_lost = failure.startswith("owner-")
    with pytest.raises(SystemExit if owner_lost else ConnectionError):
        bootstrap._run(control)
    prepare.assert_called_once_with(control, token, config["argv"], str(tmp_path), {}, True, None)
    control.sendall.assert_called_once_with(f"ready:{token}:utf-8\n".encode())
    command.close.assert_called_once_with(normal=False)
    release_output.assert_not_called()
    if owner_lost:
        owner.start.assert_called_once_with()
        command.start.assert_called_once_with()
        command.wait_status.assert_called_once_with()
        command.abort.assert_called_once_with()
        abort_group.assert_called_once_with()
    else:
        assert not watchers
        command.start.assert_not_called()
        command.wait_status.assert_not_called()
        abort_group.assert_not_called()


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


@pytest.mark.parametrize("observer", ["linux", "darwin"])
@pytest.mark.parametrize(
    "exit_code,ending",
    [
        (0, "complete"),
        (7, "complete"),
        (-9, "complete"),
        (-9, "abort"),
        (None, "reject"),
        (-9, "blocked-admission"),
    ],
)
def test_command_group_observes_exit_without_reaping_until_the_owner_decides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    observer: str,
    exit_code: int | None,
    ending: str,
) -> None:
    import os

    events = []
    readers = []
    process = Mock(pid=713260)
    process.wait.side_effect = lambda **kwargs: events.append("reaped") or exit_code

    def spawn(argv, **options):
        assert argv[:4] == [sys.executable, "-I", "-S", "-c"]
        assert "echo result" not in str(argv) and "private-value" not in str(argv)
        assert options["start_new_session"] is True
        readers.append(os.dup(options["stdin"].fileno()))
        return process

    waitid = Mock(
        return_value=SimpleNamespace(
            si_code=1 if exit_code in {None, 0, 7} else 2, si_status=abs(exit_code or 0)
        )
    )
    signal_group = Mock(side_effect=lambda *args: events.append("signaled"))
    monkeypatch.setattr(
        bootstrap,
        "os",
        SimpleNamespace(
            pipe=os.pipe,
            fdopen=os.fdopen,
            killpg=signal_group,
            waitid=waitid,
            P_PID=1,
            WEXITED=4,
            WNOWAIT=0x1000000,
            CLD_EXITED=1,
            waitstatus_to_exitcode=os.waitstatus_to_exitcode,
        ),
    )
    queue = Mock()
    event = SimpleNamespace(
        ident=713260,
        flags=0,
        fflags=0x84000000,
        data=(exit_code << 8) if exit_code is not None and exit_code >= 0 else abs(exit_code or 0),
    )
    queue.control.side_effect = [[], [event]]
    monkeypatch.setattr(
        bootstrap,
        "select",
        SimpleNamespace(
            kqueue=Mock(return_value=queue),
            kevent=Mock(),
            KQ_FILTER_PROC=-5,
            KQ_EV_ADD=1,
            KQ_EV_ONESHOT=0x10,
            KQ_NOTE_EXIT=0x80000000,
            KQ_EV_ERROR=0x4000,
        ),
    )
    monkeypatch.setattr(
        bootstrap, "sys", SimpleNamespace(platform=observer, executable=sys.executable)
    )
    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(Popen=Mock(side_effect=spawn)))
    command_env = {"REQUEST_ONLY": "private-value", "SHLVL": "7", "LC_CTYPE": "C"}
    command = bootstrap._CommandGroup(
        ["/bin/sh", "-c", "echo result"], str(tmp_path), command_env, True
    )
    try:
        reader = readers[0]
        os.set_blocking(reader, False)
        with pytest.raises(BlockingIOError):
            os.read(reader, 16)
        if observer == "darwin":
            queue.control.assert_called_once()
        if ending == "reject":
            command.abort()
        if ending == "blocked-admission":
            writing, release, aborted = threading.Event(), threading.Event(), threading.Event()

            def stalled_write(payload):
                writing.set()
                assert release.wait(5)
                return len(payload)

            def abort():
                command.abort()
                aborted.set()

            gate = Mock(wraps=command.gate)
            gate.write.side_effect = stalled_write
            monkeypatch.setattr(command, "gate", gate)
            writer = threading.Thread(target=command.start, daemon=True)
            stopper = threading.Thread(target=abort, daemon=True)
            try:
                writer.start()
                assert writing.wait(2)
                stopper.start()
                assert aborted.wait(2), "Cleanup waited for the blocked admission writer"
                signal_group.assert_called_once()
            finally:
                release.set()
                writer.join(timeout=2)
                if stopper.ident is not None:
                    stopper.join(timeout=2)
                assert not writer.is_alive() and not stopper.is_alive()
        else:
            command.start()
        if ending == "reject":
            with pytest.raises(BlockingIOError):
                os.read(reader, 16)
        else:
            if ending != "blocked-admission":
                admitted = json.loads(os.read(reader, 4096))
                assert admitted == {"argv": ["/bin/sh", "-c", "echo result"], "env": command_env}
            assert command.wait_status() == exit_code
            if observer == "linux":
                waitid.assert_called_once_with(1, 713260, 4 | 0x1000000)
            else:
                waitid.assert_not_called()
        process.wait.assert_not_called()
        process.poll.assert_not_called()
        command.close(normal=ending == "complete")
        assert os.read(reader, 16) == b""
        if ending == "complete":
            signal_group.assert_not_called()
        else:
            assert events[-2:] == ["signaled", "reaped"]
        signal_count = signal_group.call_count
        command.abort()
        assert signal_group.call_count == signal_count
    finally:
        if not command.retired:
            command.close(normal=False)
        for reader in readers:
            os.close(reader)


@pytest.fixture
def launch_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[SimpleNamespace]:
    case = SimpleNamespace(
        request=StandaloneShellRequest(),
        mode="complete",
        config=None,
        admission=None,
        completion=None,
        abort=None,
        abort_refreshes=0,
        command_started=False,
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
                    if case.mode == "startup-error":
                        relay_error = OSError("private-token private-command")
                        relay_error.__cause__ = OSError(errno.EADDRINUSE, "private-token")
                        with monkeypatch.context() as fault:
                            fault.setattr(bootstrap, "os", SimpleNamespace(chdir=Mock()))
                            fault.setattr(
                                bootstrap,
                                "runpy",
                                SimpleNamespace(
                                    run_path=Mock(
                                        return_value={"start_relay": Mock(side_effect=relay_error)}
                                    )
                                ),
                            )
                            with contextlib.suppress(OSError):
                                bootstrap._prepare_command(
                                    peer,
                                    token,
                                    config["argv"],
                                    config["cwd"],
                                    config["env"],
                                    config["separate_group"],
                                    {
                                        "source": "relay.py",
                                        "port": 1234,
                                        "socket_path": "relay.sock",
                                    },
                                )
                        return
                    if case.mode == "startup-expiry":
                        case.stopped.wait(3)
                        return
                    if case.mode == "cancel-ready":
                        case.request.cancel()
                    encoding = "unknown-codec" if case.mode == "encoding" else "utf-8"
                    ready_token = "0" * 64 if case.mode == "token" else token
                    peer.sendall(f"ready:{ready_token}:{encoding}\n".encode())
                    case.admission = bootstrap._read_frame(peer, 128)
                    if case.admission != f"admit:{token}".encode():
                        return
                    case.command_started = True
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
                    else:
                        case.abort = bootstrap._read_frame(peer, 128)
                        case.abort_refreshes = shell_request.refresh_process_tree.call_count
                        if case.abort == f"abort:{token}".encode():
                            # Exit and abort acknowledgments may arrive in one read.
                            peer.sendall(f"exit:{token}:-9\nstopped:{token}\n".encode())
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


def test_shared_group_owner_loss_does_not_wait_for_a_stalled_command_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    entering, release, aborted = threading.Event(), threading.Event(), threading.Event()
    process = Mock()

    def spawn(*args, **kwargs):
        entering.set()
        assert release.wait(5)
        return process

    monkeypatch.setattr(bootstrap, "subprocess", SimpleNamespace(Popen=spawn, DEVNULL=-3))
    command = bootstrap._CommandGroup(["/bin/sh", "-c", "true"], str(tmp_path), {}, False)

    def abort():
        command.abort()
        aborted.set()

    starter = threading.Thread(target=command.start, daemon=True)
    stopper = threading.Thread(target=abort, daemon=True)
    try:
        starter.start()
        assert entering.wait(2)
        stopper.start()
        assert aborted.wait(2), "Owner-loss cleanup waited for command startup"
        process.wait.assert_not_called()
    finally:
        release.set()
        starter.join(timeout=2)
        if stopper.ident is not None:
            stopper.join(timeout=2)
        assert not starter.is_alive() and not stopper.is_alive()
        command.close(normal=True)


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


@pytest.mark.parametrize("mode", ["complete", "nonzero", "timeout", "decode-error"])
def test_standalone_results_keep_configuration_private_and_retire_before_reaping(
    launch_case: SimpleNamespace, tmp_path: Path, mode: str
) -> None:
    case = launch_case
    case.mode = mode
    expected_stdout = (
        CapturedOutput("", decoding_error="invalid UTF-8")
        if mode == "decode-error"
        else CapturedOutput("result\n", 4)
    )
    if mode == "decode-error":
        case.capture.result.return_value = (expected_stdout, CapturedOutput("detail"))
    result = _launch(case, tmp_path)
    assert result.stdout == expected_stdout
    assert result.exit_code == (None if mode == "timeout" else 7 if mode == "nonzero" else 0)
    assert result.timed_out is (mode == "timeout")
    assert result.encoding == "utf-8"
    assert case.request.admitted
    assert case.config["env"] == {"HTTP_PROXY": "private-token"}
    assert case.config["separate_group"] is True
    assert case.admission == f"admit:{case.config['token']}".encode()
    argv, env, descriptors = case.spawn.call_args.args
    assert argv[:3] == [sys.executable, "-P", "-c"]
    assert "private-command" not in argv and "private-token" not in str(argv)
    assert env == {"PATH": "/trusted"} and len(descriptors) == 1
    assert case.events == (
        [("tree", 713260), ("group", 713260), ("wait", 713260)]
        if mode in {"timeout", "decode-error"}
        else [("wait", 713260)]
    )
    if mode in {"complete", "nonzero"}:
        assert case.completion == f"complete:{case.config['token']}".encode()
        assert case.abort is None
    else:
        assert case.completion is None
        assert case.abort == f"abort:{case.config['token']}".encode()
        assert case.abort_refreshes >= 2
    case.process.poll.assert_not_called()
    case.capture_factory.assert_called_once_with(
        case.process.stdout,
        case.process.stderr,
        encoding="utf-8",
        max_chars=17,
    )
    case.capture.close.assert_called_once_with()


@pytest.mark.parametrize("failure", ["spawn", "cancel-before-run"])
def test_failure_before_launcher_attachment_closes_resources_without_admission(
    monkeypatch: pytest.MonkeyPatch,
    launch_case: SimpleNamespace,
    tmp_path: Path,
    failure: str,
) -> None:
    case = launch_case
    pairs = []
    selectors = []
    socketpair = socket.socketpair
    selector_factory = shell_request.selectors.DefaultSelector

    def allocate_pair():
        pair = socketpair()
        pairs.extend(pair)
        return pair

    def allocate_selector():
        selector = selector_factory()
        selectors.append(selector)
        return selector

    monkeypatch.setattr(shell_request.socket, "socketpair", allocate_pair)
    monkeypatch.setattr(shell_request.selectors, "DefaultSelector", allocate_selector)
    case.spawn.side_effect = OSError("launcher creation failed")
    if failure == "cancel-before-run":
        case.request.cancel()
    with pytest.raises(RequestCancelled if failure == "cancel-before-run" else OSError):
        _launch(case, tmp_path)
    assert not case.request.admitted and not case.command_started
    assert case.config is case.admission is case.peer is case.thread is None
    case.capture_factory.assert_not_called()
    shell_request.remember_process_group.assert_not_called()
    shell_request.refresh_process_tree.assert_not_called()
    case.process.wait.assert_not_called()
    assert case.events == []
    if failure == "cancel-before-run":
        case.spawn.assert_not_called()
        assert not pairs and not selectors
    else:
        case.spawn.assert_called_once()
        assert len(pairs) == 2 and all(stream.fileno() == -1 for stream in pairs)
        assert len(selectors) == 1 and selectors[0].get_map() is None


@pytest.mark.parametrize(
    "mode,admitted,error",
    [
        ("ready-lost", False, OSError),
        ("startup-error", False, OSError),
        ("token", False, OSError),
        ("encoding", False, OSError),
        ("exit-lost", True, OSError),
        ("exit-invalid", True, OSError),
        ("cancel-ready", False, RequestCancelled),
        ("cancel-admitted", True, RequestCancelled),
        ("startup-expiry", False, TimeoutError),
        ("partial-admission", True, TimeoutError),
    ],
)
def test_standalone_faults_never_replay_and_always_retire_the_owned_launcher(
    monkeypatch: pytest.MonkeyPatch,
    launch_case: SimpleNamespace,
    tmp_path: Path,
    mode: str,
    admitted: bool,
    error: type[Exception],
) -> None:
    case = launch_case
    case.mode = mode
    if mode == "startup-expiry":
        monkeypatch.setattr(shell_request, "_STARTUP_TIMEOUT_S", 0.05)
    if mode == "partial-admission":
        send = case.request._send

        def interrupted_send(control, frame, deadline, **kwargs):
            if frame.startswith(b"admit:"):
                send(control, frame[:12], deadline)
                raise TimeoutError("Admission ended mid-frame")
            send(control, frame, deadline, **kwargs)

        monkeypatch.setattr(case.request, "_send", interrupted_send)
    with pytest.raises(error) as failure:
        _launch(case, tmp_path)
    assert case.request.admitted is admitted
    assert case.spawn.call_count == 1
    if mode == "startup-error":
        message = str(failure.value)
        assert "egress relay setup" in message and "EADDRINUSE" in message
        assert "private-token" not in message and "private-command" not in message
        assert len(message) < 256
        assert not case.command_started
    if mode in {"startup-expiry", "partial-admission"}:
        assert not case.command_started
    if mode == "cancel-admitted":
        assert case.abort == f"abort:{case.config['token']}".encode()
        assert case.abort_refreshes >= 2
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
    # One census records the gated child before admission; output remains throttled.
    assert shell_request.refresh_process_tree.call_count <= 4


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
@pytest.mark.parametrize(
    "mode", ["persistent", "fork", "scratch", "copy-on-write", "backend", "group-observation"]
)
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
    elif mode == "group-observation":
        monkeypatch.setattr(bootstrap, "_CAN_PIN_COMMAND", False)
    else:
        monkeypatch.setattr(shell_request, "supports_standalone_shell", lambda _: False)
    legacy = Mock(return_value={"stdout": "legacy", "exit_code": 0})
    standalone = Mock(side_effect=AssertionError("special environment used standalone launch"))
    monkeypatch.setattr(environment._helper, "cancellable_shell", legacy)
    monkeypatch.setattr(environment._helper, "standalone_shell", standalone)
    try:
        assert await environment.shell("true", timeout=7) == {"stdout": "legacy", "exit_code": 0}
        legacy.assert_called_once_with({"op": "shell", "command": "true", "timeout": 7}, ANY)
        standalone.assert_not_called()
    finally:
        environment.close()
