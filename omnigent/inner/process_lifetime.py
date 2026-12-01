"""Protect terminal inputs without inferring completion from an opaque wrapper."""

from __future__ import annotations

import base64
import contextlib
import ctypes
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

_MANIFEST = "process-lifetime.json"
_COMPLETION_CLAIM = re.compile(r"(claude-settings-[0-9a-f]{32})\.terminal-[0-9a-f]{32}\.owner")
_MESSAGE = struct.Struct("!ci")
_WAIT_ALL = 0x40000000


@dataclass(frozen=True)
class ProcessLifetimeLease:
    """Immutable file identities supplied by an admitted resource owner."""

    path: Path
    identity: tuple[int, int]
    claim: Path
    claim_identity: tuple[int, int]
    ready: Path | None = None


def _completion_name(lease: ProcessLifetimeLease) -> str | None:
    match = _COMPLETION_CLAIM.fullmatch(lease.claim.name)
    if match is None or lease.path.name != match[1] + ".lease.lock":
        return None
    return lease.claim.with_suffix(".completion.json").name


def _completion_binding(
    lease: ProcessLifetimeLease, directory_fd: int, claim_fd: int
) -> dict[str, object]:
    directory = os.fstat(directory_fd)
    claim = os.fstat(claim_fd)
    content = os.pread(claim_fd, 4097, 0)
    if (
        not stat.S_ISDIR(directory.st_mode)
        or not stat.S_ISREG(claim.st_mode)
        or (claim.st_dev, claim.st_ino) != lease.claim_identity
        or len(content) > 4096
    ):
        raise ValueError("Invalid process completion ownership")
    return {
        "schema": 1,
        "observer": "linux-subreaper",
        "directory_identity": [directory.st_dev, directory.st_ino],
        "lease_identity": list(lease.identity),
        "claim_identity": list(lease.claim_identity),
        "claim_sha256": hashlib.sha256(content).hexdigest(),
    }


def process_lease_completion(lease: ProcessLifetimeLease) -> str | None:
    """Read a completion record bound to the original directory and owner inodes."""
    name = _completion_name(lease)
    if name is None:
        return None
    try:
        with contextlib.ExitStack() as resources:
            directory_fd = os.open(lease.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            resources.callback(os.close, directory_fd)
            claim_fd = None
            for path in (lease.claim, lease.claim.with_suffix(".unconfirmed.owner")):
                try:
                    fd = os.open(
                        path.name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=directory_fd,
                    )
                except FileNotFoundError:
                    continue
                resources.callback(os.close, fd)
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or (info.st_dev, info.st_ino) != lease.claim_identity
                ):
                    return None
                claim_fd = fd
            if claim_fd is None:
                return None
            lease_info = os.stat(lease.path.name, dir_fd=directory_fd, follow_symlinks=False)
            if (
                not stat.S_ISREG(lease_info.st_mode)
                or (lease_info.st_dev, lease_info.st_ino) != lease.identity
            ):
                return None
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
            resources.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return None
            raw = os.read(fd, 8193)
            payload = json.loads(raw)
            if (
                not isinstance(payload, dict)
                or not isinstance(payload.get("state"), str)
                or payload["state"] not in {"supervising", "complete"}
            ):
                return None
            binding = _completion_binding(lease, directory_fd, claim_fd)
            if raw != json.dumps(binding | {"state": payload["state"]}, sort_keys=True).encode(
                "ascii"
            ):
                return None
            return payload["state"]
    except (OSError, ValueError, UnicodeError, RecursionError):
        return None


def _write_completions(targets: Sequence[tuple[int, str, dict[str, object]]], state: str) -> None:
    for directory_fd, name, binding in targets:
        temporary = ".process-completion-" + secrets.token_hex(16)
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        try:
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                json.dump(binding | {"state": state}, stream, sort_keys=True)
            os.replace(temporary, name, src_dir_fd=directory_fd, dst_dir_fd=directory_fd)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory_fd)


def retire_completed_process_lease(lease: ProcessLifetimeLease) -> bool:
    """Withdraw certified owners while the caller holds their exclusive lease lock."""
    if process_lease_completion(lease) != "complete":
        return False
    for path in (lease.claim, lease.claim.with_suffix(".unconfirmed.owner")):
        try:
            info = path.stat(follow_symlinks=False)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != lease.claim_identity:
            return False
        path.unlink()
    lease.claim.with_suffix(".completion.json").unlink(missing_ok=True)
    return True


def encode_process_leases(leases: Sequence[ProcessLifetimeLease]) -> str | None:
    if not leases:
        return None
    return base64.urlsafe_b64encode(
        json.dumps(
            [
                [
                    str(lease.path),
                    list(lease.identity),
                    str(lease.claim),
                    list(lease.claim_identity),
                    str(lease.ready) if lease.ready is not None else None,
                ]
                for lease in leases
            ],
            separators=(",", ":"),
        ).encode()
    ).decode("ascii")


def _decode(encoded: str) -> list[ProcessLifetimeLease]:
    if len(encoded) > 65536:
        raise ValueError("Process resource lease payload is too large")
    payload = json.loads(base64.b64decode(encoded, altchars=b"-_", validate=True))
    if not isinstance(payload, list) or not 1 <= len(payload) <= 16:
        raise ValueError("Invalid process resource leases")
    leases = []
    for entry in payload:
        if (
            not isinstance(entry, list)
            or len(entry) != 5
            or any(not isinstance(entry[index], str) for index in (0, 2))
            or any(
                not isinstance(entry[index], list)
                or len(entry[index]) != 2
                or any(type(value) is not int or value < 0 for value in entry[index])
                or entry[index][1] == 0
                for index in (1, 3)
            )
        ):
            raise ValueError("Invalid process resource lease identity")
        path, claim = Path(entry[0]), Path(entry[2])
        if not path.is_absolute() or not claim.is_absolute() or path.parent != claim.parent:
            raise ValueError("Invalid process resource lease paths")
        ready = Path(entry[4]) if isinstance(entry[4], str) else None
        if (entry[4] is not None and ready is None) or (
            ready is not None and not ready.is_absolute()
        ):
            raise ValueError("Invalid process resource handoff path")
        leases.append(ProcessLifetimeLease(path, tuple(entry[1]), claim, tuple(entry[3]), ready))
    return leases


def process_lease_ready(lease: ProcessLifetimeLease) -> bool:
    if lease.ready is None:
        return False
    try:
        fd = os.open(lease.ready, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            return stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and stream.read(128) == (
                f"{lease.claim_identity[0]}:{lease.claim_identity[1]}".encode("ascii")
            )
    except OSError:
        return False


def write_process_lease_manifest(directory: Path, encoded: str) -> None:
    info = directory.stat(follow_symlinks=False)
    payload = {"schema": 1, "directory_identity": [info.st_dev, info.st_ino], "leases": encoded}
    fd, temporary = tempfile.mkstemp(prefix=".process-lifetime-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            json.dump(payload, stream, sort_keys=True)
        os.replace(temporary, directory / _MANIFEST)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def _unused_manifest_leases(directory: Path, descriptors: list[int]) -> bool:
    try:
        fd = os.open(directory / _MANIFEST, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return True
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Invalid process lease manifest")
        payload = json.loads(stream.read(131073))
        info = directory.stat(follow_symlinks=False)
        if (
            not isinstance(payload, dict)
            or set(payload) != {"schema", "directory_identity", "leases"}
            or type(payload["schema"]) is not int
            or payload["schema"] != 1
            or not isinstance(payload["directory_identity"], list)
            or len(payload["directory_identity"]) != 2
            or any(type(value) is not int for value in payload["directory_identity"])
            or payload["directory_identity"] != [info.st_dev, info.st_ino]
            or not isinstance(payload["leases"], str)
        ):
            raise ValueError("Invalid process lease manifest binding")
        leases = _decode(payload["leases"])
    import fcntl

    locked = set()
    for lease in leases:
        claimed = os.path.lexists(lease.claim) or os.path.lexists(
            lease.claim.with_suffix(".unconfirmed.owner")
        )
        if claimed and process_lease_completion(lease) is None:
            raise ValueError("Process resource consumer completion is unconfirmed")
        try:
            fd = os.open(lease.path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError as exc:
            if claimed:
                raise ValueError("Process resource lease disappeared before completion") from exc
            continue
        descriptors.append(fd)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != lease.identity:
            raise ValueError("Process resource lease was replaced")
        if lease.identity not in locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            locked.add(lease.identity)
        if claimed and not retire_completed_process_lease(lease):
            raise ValueError("Process resource supervision ended without completion")
    return True


@contextlib.contextmanager
def finish_process_leases(directory: Path) -> Iterator[bool | None]:
    """Fence late joins and preserve files with unconfirmed consumer completion."""
    descriptors: list[int] = []
    try:
        try:
            unused = _unused_manifest_leases(directory, descriptors)
        except (OSError, ValueError, UnicodeError, RecursionError):
            unused = None
        yield unused
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _publish_ready(
    leases: Sequence[ProcessLifetimeLease], *, before_publish: Callable[[], None] | None = None
) -> None:
    with contextlib.ExitStack() as resources:
        streams = []
        for lease in leases:
            if lease.ready is not None:
                fd = os.open(
                    lease.ready, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600
                )
                streams.append((lease, resources.enter_context(os.fdopen(fd, "wb"))))
        if before_publish is not None:
            before_publish()
        for lease, stream in streams:
            stream.write(f"{lease.claim_identity[0]}:{lease.claim_identity[1]}".encode("ascii"))


@contextlib.contextmanager
def hold_process_leases(
    encoded: str | None, *, publish_ready: bool = True
) -> Iterator[tuple[int, ...]]:
    """Join each exact inode before the target can read any resource operand."""
    if encoded is None:
        yield ()
        return
    import fcntl

    descriptors: list[int] = []
    try:
        leases = _decode(encoded)
        for lease in leases:
            for path, identity in (
                (lease.path, lease.identity),
                (lease.claim, lease.claim_identity),
            ):
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                descriptors.append(fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != identity:
                    raise ValueError("Process resource lease was replaced")
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                current = path.stat(follow_symlinks=False)
                if (current.st_dev, current.st_ino) != identity:
                    raise ValueError("Process resource lease was retired")
        if publish_ready:
            _publish_ready(leases)
        yield tuple(descriptors)
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def _run_legacy_guard(encoded: str, command: Sequence[str]) -> int:
    """Hold the guard's leases and pass them to the selected command."""
    with hold_process_leases(encoded) as descriptors:
        process = subprocess.Popen(command, pass_fds=descriptors)
        previous = {}
        try:
            # Interactive interrupts already reach the child's foreground process group.
            previous[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)
            for signum in (signal.SIGTERM, signal.SIGHUP):
                previous[signum] = signal.signal(
                    signum, lambda received, _frame: process.send_signal(received)
                )
            result = process.wait()
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
        return result if result >= 0 else 128 - result


def install_child_subreaper(*, verify: bool = False) -> bool:
    """Adopt orphaned descendants on Linux, optionally verifying kernel acceptance."""
    if sys.platform != "linux":
        return False
    try:
        library = ctypes.CDLL("libc.so.6", use_errno=True)
        if library.prctl(36, 1, 0, 0, 0) != 0:
            return False
        if not verify:
            return True
        enabled = ctypes.c_int()
        return library.prctl(37, ctypes.byref(enabled), 0, 0, 0) == 0 and enabled.value == 1
    except (OSError, AttributeError):
        return False


def _become_subreaper() -> bool:
    return signal.getsignal(signal.SIGCHLD) != signal.SIG_IGN and install_child_subreaper(
        verify=True
    )


def _send_exit(control: socket.socket, status: int) -> None:
    with contextlib.suppress(OSError):
        control.sendall(_MESSAGE.pack(b"E", status))


def _supervise_command(encoded: str, command: Sequence[str], control: socket.socket) -> None:
    """Certify completion only after the kernel exhausts the entire adopted family."""
    if not _become_subreaper():
        raise OSError("Process-family supervision is unavailable")
    # Caught handlers reset on exec, preserving the target's inherited dispositions.
    previous = {}
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            inherited = signal.getsignal(signum)
            previous[signum] = signal.signal(
                signum, signal.SIG_IGN if inherited == signal.SIG_IGN else lambda *_: None
            )
        previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        leases = _decode(encoded)
        with contextlib.ExitStack() as resources:
            descriptors = resources.enter_context(
                hold_process_leases(encoded, publish_ready=False)
            )
            targets = []
            for index, lease in enumerate(leases):
                name = _completion_name(lease)
                if name is None:
                    raise ValueError("Process completion requires managed settings ownership")
                directory_fd = os.open(
                    lease.path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                resources.callback(os.close, directory_fd)
                targets.append(
                    (
                        directory_fd,
                        name,
                        _completion_binding(lease, directory_fd, descriptors[index * 2 + 1]),
                    )
                )
            _publish_ready(
                leases, before_publish=lambda: _write_completions(targets, "supervising")
            )
            process = subprocess.Popen(command, pass_fds=descriptors)
            status = None
            reported = False
            connected = True
            control.settimeout(0.05)
            while True:
                try:
                    pid, result = os.waitpid(-1, _WAIT_ALL | os.WNOHANG)
                except InterruptedError:
                    continue
                except ChildProcessError as exc:
                    if status is None:
                        raise OSError("The supervised command status was not reported") from exc
                    _write_completions(targets, "complete")
                    if not reported:
                        _send_exit(control, status)
                    return
                if pid:
                    if pid == process.pid:
                        status = os.waitstatus_to_exitcode(result)
                        process.returncode = status
                    continue
                if status is not None and not reported:
                    # Descendants keep their own output; the supervisor must not hold EOF open.
                    with open(os.devnull, "r+b", buffering=0) as sink:
                        for descriptor in (0, 1, 2):
                            os.dup2(sink.fileno(), descriptor)
                    _send_exit(control, status)
                    reported = True
                if not connected:
                    time.sleep(0.05)
                    continue
                try:
                    message = control.recv(_MESSAGE.size)
                except TimeoutError:
                    continue
                except ConnectionError:
                    connected = False
                    continue
                if not message:
                    connected = False
                    continue
                if len(message) != _MESSAGE.size:
                    raise ValueError("Invalid process supervision message")
                kind, number = _MESSAGE.unpack(message)
                if kind != b"S" or number not in {signal.SIGTERM, signal.SIGHUP}:
                    raise ValueError("Invalid process supervision signal")
                if status is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(process.pid, number)
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _wait_supervisor(control: socket.socket, supervisor: subprocess.Popen[bytes]) -> int:
    pending: set[int] = set()
    previous = {}
    try:
        previous[signal.SIGINT] = signal.signal(signal.SIGINT, signal.SIG_IGN)
        for signum in (signal.SIGTERM, signal.SIGHUP):
            previous[signum] = signal.signal(
                signum, lambda received, _frame: pending.add(received)
            )
        control.settimeout(0.05)
        while True:
            for number in tuple(pending):
                try:
                    control.sendall(_MESSAGE.pack(b"S", number))
                except TimeoutError:
                    break
                else:
                    pending.discard(number)
            try:
                message = control.recv(_MESSAGE.size)
            except TimeoutError:
                continue
            if not message:
                return 125
            if len(message) != _MESSAGE.size:
                raise ValueError("Invalid supervised command result")
            kind, status = _MESSAGE.unpack(message)
            if kind != b"E":
                raise ValueError("Invalid supervised command result")
            return status if status >= 0 else 128 - status
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        supervisor.poll()


def run_guard(encoded: str, command: Sequence[str]) -> int:
    """Preserve command status while supported supervisors retain and retire its inputs."""
    leases = _decode(encoded)
    if (
        not all(
            lease.ready is not None and _completion_name(lease) is not None for lease in leases
        )
        or not _become_subreaper()
    ):
        return _run_legacy_guard(encoded, command)
    try:
        parent, child = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    except (OSError, AttributeError):
        return _run_legacy_guard(encoded, command)
    with parent, child:
        supervisor = subprocess.Popen(
            [
                sys.executable,
                "-I",
                str(Path(__file__)),
                "--supervise",
                encoded,
                str(child.fileno()),
                "--",
                *command,
            ],
            pass_fds=(child.fileno(),),
        )
        child.close()
        return _wait_supervisor(parent, supervisor)


if __name__ == "__main__":
    if len(sys.argv) >= 6 and sys.argv[1] == "--supervise" and sys.argv[4] == "--":
        result = 0
        with socket.socket(fileno=int(sys.argv[3])) as control:
            try:
                _supervise_command(sys.argv[2], sys.argv[5:], control)
            except (OSError, ValueError, UnicodeError, RecursionError):
                _send_exit(control, 125)
                result = 125
        raise SystemExit(result)
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        raise SystemExit("Invalid terminal resource guard invocation")
    raise SystemExit(run_guard(sys.argv[1], sys.argv[3:]))
