"""Kernel completion and private owner records with processes and signals replaced."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from omnigent.inner import process_lifetime

pytestmark = pytest.mark.posix_only


@pytest.fixture
def owned_lease(tmp_path: Path) -> process_lifetime.ProcessLifetimeLease:
    prefix = "claude-settings-" + "a" * 32
    path = tmp_path / (prefix + ".lease.lock")
    claim = tmp_path / (prefix + ".terminal-" + "b" * 32 + ".owner")
    path.write_bytes(b"")
    claim.write_bytes(b"admitted owner")
    return process_lifetime.ProcessLifetimeLease(
        path,
        (path.stat().st_dev, path.stat().st_ino),
        claim,
        (claim.stat().st_dev, claim.stat().st_ino),
        tmp_path / "ready",
    )


@pytest.mark.parametrize(
    "ending,exit_status",
    [
        ("normal", 0),
        ("normal", 7 << 8),
        ("normal", 9),
        ("descendant", 0),
        ("owner-lost", 0),
        ("observation-error", 0),
        ("missing-target", 0),
    ],
)
def test_supervisor_requires_kernel_family_exhaustion_before_completion(
    owned_lease: process_lifetime.ProcessLifetimeLease,
    monkeypatch: pytest.MonkeyPatch,
    ending: str,
    exit_status: int,
) -> None:
    encoded = process_lifetime.encode_process_leases([owned_lease])
    assert encoded is not None
    process = Mock(pid=12001)
    spawn = Mock(return_value=process)
    control = Mock()
    control.recv.side_effect = [b""] if ending == "owner-lost" else TimeoutError()
    observations = (
        [ChildProcessError()]
        if ending == "missing-target"
        else [(12001, exit_status), OSError("inert observation failure")]
        if ending == "observation-error"
        else [(12001, exit_status), (0, 0), (0, 0), (12002, 0), ChildProcessError()]
        if ending == "owner-lost"
        else [(12001, exit_status), (0, 0), (12002, 0), ChildProcessError()]
        if ending == "descendant"
        else [InterruptedError(), (12001, exit_status), ChildProcessError()]
    )
    events = []
    observations = iter(observations)
    family_empty = []

    def observe(*_args):
        result = next(observations)
        if isinstance(result, BaseException):
            if isinstance(result, ChildProcessError):
                family_empty.append(True)
            raise result
        return result

    wait = Mock(side_effect=observe)
    writing = process_lifetime._write_completions

    def publish(targets, state):
        events.append(state)
        if state == "complete":
            assert family_empty == [True]
            assert process.returncode == os.waitstatus_to_exitcode(exit_status)
        writing(targets, state)

    def report(message):
        kind, status = process_lifetime._MESSAGE.unpack(message)
        assert kind == b"E" and status == os.waitstatus_to_exitcode(exit_status)
        events.append("reported")
        assert process_lifetime.process_lease_completion(owned_lease) == (
            "supervising" if ending in {"descendant", "owner-lost"} else "complete"
        )

    control.sendall.side_effect = report
    monkeypatch.setattr(process_lifetime, "_become_subreaper", lambda: True)
    monkeypatch.setattr(process_lifetime, "_write_completions", publish)
    monkeypatch.setattr(process_lifetime, "subprocess", SimpleNamespace(Popen=spawn))
    os_names = (
        "open",
        "close",
        "fstat",
        "read",
        "pread",
        "stat",
        "fdopen",
        "replace",
        "unlink",
        "waitstatus_to_exitcode",
        "O_RDONLY",
        "O_RDWR",
        "O_DIRECTORY",
        "O_NOFOLLOW",
        "O_NONBLOCK",
        "O_CREAT",
        "O_EXCL",
        "O_WRONLY",
        "WNOHANG",
        "devnull",
        "path",
    )
    monkeypatch.setattr(
        process_lifetime,
        "os",
        SimpleNamespace(
            **{name: getattr(os, name) for name in os_names},
            waitpid=wait,
            dup2=Mock(),
            kill=Mock(),
        ),
    )
    monkeypatch.setattr(
        process_lifetime,
        "signal",
        SimpleNamespace(
            SIGINT=signal.SIGINT,
            SIGTERM=signal.SIGTERM,
            SIGHUP=signal.SIGHUP,
            SIGCHLD=signal.SIGCHLD,
            SIG_IGN=signal.SIG_IGN,
            SIG_DFL=signal.SIG_DFL,
            signal=Mock(),
            getsignal=lambda _: signal.SIG_DFL,
        ),
    )
    monkeypatch.setattr(process_lifetime, "time", SimpleNamespace(sleep=Mock()))
    expected_failure = ending in {"observation-error", "missing-target"}
    with pytest.raises(OSError) if expected_failure else contextlib.nullcontext():
        process_lifetime._supervise_command(encoded, ["inert-command"], control)
    spawn.assert_called_once()
    assert spawn.call_args.args == (["inert-command"],)
    assert len(spawn.call_args.kwargs["pass_fds"]) == 2
    assert all(
        args == (-1, process_lifetime._WAIT_ALL | os.WNOHANG) for args, _ in wait.call_args_list
    )
    process.wait.assert_not_called()
    process.poll.assert_not_called()
    assert process_lifetime.process_lease_completion(owned_lease) == (
        "supervising" if expected_failure else "complete"
    )
    assert events == (
        ["supervising"]
        if expected_failure
        else ["supervising", "reported", "complete"]
        if ending in {"descendant", "owner-lost"}
        else ["supervising", "complete", "reported"]
    )


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "directory",
        "lease",
        "claim",
        "claim-content",
        "schema",
        "state",
        "extra",
        "oversized",
        "symlink",
    ],
)
def test_completion_records_require_the_exact_admitted_owner(
    owned_lease: process_lifetime.ProcessLifetimeLease, fault: str | None
) -> None:
    encoded = process_lifetime.encode_process_leases([owned_lease])
    assert encoded is not None
    with process_lifetime.hold_process_leases(encoded) as descriptors:
        directory_fd = os.open(owned_lease.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            binding = process_lifetime._completion_binding(
                owned_lease, directory_fd, descriptors[1]
            )
            name = process_lifetime._completion_name(owned_lease)
            assert name is not None
            process_lifetime._write_completions([(directory_fd, name, binding)], "complete")
        finally:
            os.close(directory_fd)
    path = owned_lease.claim.with_suffix(".completion.json")
    payload = json.loads(path.read_text())
    if fault in {"directory", "lease", "claim"}:
        payload[fault + "_identity"][1] += 1
    elif fault == "claim-content":
        owned_lease.claim.write_bytes(b"different owner")
    elif fault == "schema":
        payload["schema"] = True
    elif fault == "state":
        payload["state"] = []
    elif fault == "extra":
        payload["unrecognized"] = True
    if fault in {"directory", "lease", "claim", "schema", "state", "extra"}:
        path.write_text(json.dumps(payload, sort_keys=True))
    elif fault == "oversized":
        path.write_bytes(path.read_bytes() + b" " * 9000)
    elif fault == "symlink":
        original = path.with_suffix(".original")
        path.rename(original)
        path.symlink_to(original)
    assert process_lifetime.process_lease_completion(owned_lease) == (
        "complete" if fault is None else None
    )
    assert process_lifetime.retire_completed_process_lease(owned_lease) is (fault is None)
    assert owned_lease.claim.exists() is (fault is not None)


def test_completed_claims_sharing_a_generation_retire_together(
    owned_lease: process_lifetime.ProcessLifetimeLease, tmp_path: Path
) -> None:
    other_claim = owned_lease.claim.with_name(owned_lease.claim.name.replace("b" * 32, "c" * 32))
    other_claim.write_bytes(b"second admitted owner")
    other = replace(
        owned_lease,
        claim=other_claim,
        claim_identity=(other_claim.stat().st_dev, other_claim.stat().st_ino),
        ready=tmp_path / "other-ready",
    )
    leases = [owned_lease, other]
    encoded = process_lifetime.encode_process_leases(leases)
    assert encoded is not None
    private = tmp_path / "private"
    private.mkdir()
    process_lifetime.write_process_lease_manifest(private, encoded)
    with process_lifetime.hold_process_leases(encoded) as descriptors:
        directory_fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            targets = []
            for index, lease in enumerate(leases):
                name = process_lifetime._completion_name(lease)
                assert name is not None
                binding = process_lifetime._completion_binding(
                    lease, directory_fd, descriptors[index * 2 + 1]
                )
                targets.append((directory_fd, name, binding))
            process_lifetime._write_completions(targets, "complete")
        finally:
            os.close(directory_fd)
        with process_lifetime.finish_process_leases(private) as unused:
            assert unused is False
    with process_lifetime.finish_process_leases(private) as unused:
        assert unused is True
        assert not owned_lease.claim.exists() and not other_claim.exists()
    with pytest.raises(FileNotFoundError), process_lifetime.hold_process_leases(encoded):
        pytest.fail("A completed activation was admitted again")


@pytest.mark.parametrize("status", [0, 7, -9, None])
def test_supervisor_reply_preserves_status_without_waiting_for_background_consumers(
    monkeypatch: pytest.MonkeyPatch, status: int | None
) -> None:
    handlers = {}

    def set_handler(number, handler):
        handlers[number] = handler
        return signal.SIG_DFL

    reads = []

    def receive(_size):
        if not reads:
            reads.append(True)
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            raise TimeoutError()
        return b"" if status is None else process_lifetime._MESSAGE.pack(b"E", status)

    control = Mock(recv=Mock(side_effect=receive))
    supervisor = Mock()
    monkeypatch.setattr(
        process_lifetime,
        "signal",
        SimpleNamespace(
            SIGINT=signal.SIGINT,
            SIGTERM=signal.SIGTERM,
            SIGHUP=signal.SIGHUP,
            SIG_IGN=signal.SIG_IGN,
            signal=set_handler,
        ),
    )
    assert process_lifetime._wait_supervisor(control, supervisor) == (
        125 if status is None else status if status >= 0 else 128 - status
    )
    control.sendall.assert_called_once_with(process_lifetime._MESSAGE.pack(b"S", signal.SIGTERM))
    supervisor.poll.assert_called_once_with()
    supervisor.wait.assert_not_called()
    assert all(value == signal.SIG_DFL for value in handlers.values())


@pytest.mark.parametrize("mode", ["supported", "unavailable", "legacy-lease"])
def test_guard_uses_an_isolated_supervisor_and_preserves_legacy_fallback(
    owned_lease: process_lifetime.ProcessLifetimeLease,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    lease = replace(owned_lease, ready=None) if mode == "legacy-lease" else owned_lease
    encoded = process_lifetime.encode_process_leases([lease])
    assert encoded is not None
    legacy = Mock(return_value=13)
    supported = Mock(return_value=mode != "unavailable")
    process = Mock()
    descriptors = []

    def create(command, *, pass_fds):
        assert command == [
            process_lifetime.sys.executable,
            "-I",
            process_lifetime.__file__,
            "--supervise",
            encoded,
            str(pass_fds[0]),
            "--",
            "inert-command",
        ]
        os.fstat(pass_fds[0])
        descriptors.extend(pass_fds)
        return process

    spawn = Mock(side_effect=create)
    wait = Mock(return_value=7)
    monkeypatch.setattr(process_lifetime, "_become_subreaper", supported)
    monkeypatch.setattr(process_lifetime, "_run_legacy_guard", legacy)
    monkeypatch.setattr(process_lifetime, "_wait_supervisor", wait)
    monkeypatch.setattr(process_lifetime, "subprocess", SimpleNamespace(Popen=spawn))
    monkeypatch.setattr(
        process_lifetime,
        "socket",
        SimpleNamespace(
            AF_UNIX=socket.AF_UNIX,
            SOCK_SEQPACKET=5,
            socketpair=lambda *_args: socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM),
        ),
    )
    assert process_lifetime.run_guard(encoded, ["inert-command"]) == (
        7 if mode == "supported" else 13
    )
    if mode == "supported":
        spawn.assert_called_once()
        legacy.assert_not_called()
        wait.assert_called_once()
        for fd in descriptors:
            with pytest.raises(OSError):
                os.fstat(fd)
    else:
        spawn.assert_not_called()
        wait.assert_not_called()
        legacy.assert_called_once_with(encoded, ["inert-command"])


@pytest.mark.parametrize(
    "set_result,get_result,enabled,verify,expected",
    [
        (0, 0, 1, True, True),
        (1, 0, 1, True, False),
        (0, 1, 1, True, False),
        (0, 0, 0, True, False),
        (0, 0, 0, False, True),
    ],
)
def test_child_subreaper_installation_can_require_kernel_readback(
    monkeypatch: pytest.MonkeyPatch,
    set_result: int,
    get_result: int,
    enabled: int,
    verify: bool,
    expected: bool,
) -> None:
    def prctl(option, value, *_unused):
        if option == 36:
            assert value == 1
            return set_result
        assert option == 37
        value._obj.value = enabled
        return get_result

    library = Mock(prctl=Mock(side_effect=prctl))
    monkeypatch.setattr(process_lifetime, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(process_lifetime.ctypes, "CDLL", Mock(return_value=library))
    assert process_lifetime.install_child_subreaper(verify=verify) is expected
    assert library.prctl.call_count == (2 if verify and set_result == 0 else 1)
