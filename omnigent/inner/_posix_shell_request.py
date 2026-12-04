"""Own one disposable POSIX shell independently of the reusable file helper."""

from __future__ import annotations

import codecs
import contextlib
import errno
import functools
import json
import os
import secrets
import selectors
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import _posix_shell_bootstrap
from ._bounded_output import BoundedPipeCapture
from ._proc import kill_tree, refresh_process_tree, remember_process_group
from ._shell_request import RequestCancelled, ShellRequestResult
from .sandbox import SandboxPolicy, get_backend

_POLL_S = 0.05
_STARTUP_TIMEOUT_S = 10.0
_DRAIN_TIMEOUT_S = 2.0


def supports_standalone_shell(policy: SandboxPolicy) -> bool:
    """Leave namespace, copy-on-write and other backend lifecycles unchanged."""
    return (
        os.name == "posix"
        and (
            (not policy.active and _posix_shell_bootstrap._CAN_PIN_COMMAND)
            or (sys.platform == "darwin" and policy.backend_type == "darwin_seatbelt")
        )
        and not policy.copy_on_write_roots
        and policy.copy_on_write_namespace is None
    )


@functools.lru_cache(maxsize=1)
def _bootstrap_source() -> str:
    return Path(_posix_shell_bootstrap.__file__).read_text(encoding="utf-8")


def _stop_launcher(process: subprocess.Popen[bytes]) -> None:
    """Signal the owned group before reaping its pinned leader."""
    try:
        kill_tree(process)
    finally:
        try:
            if process.pid > 1 and process.pid != os.getpgrp():
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except PermissionError:
                    # Darwin may reject signaling a group of zombies.
                    process.kill()
        finally:
            process.wait(timeout=_DRAIN_TIMEOUT_S)


class StandaloneShellRequest:
    """Dispose of every shell's brokers and scratch state instead of sharing them."""

    def __init__(self) -> None:
        self.cancelled = threading.Event()
        self._admitted = False

    @property
    def admitted(self) -> bool:
        return self._admitted

    def cancel(self) -> None:
        self.cancelled.set()

    def _check(self, deadline: float) -> None:
        if self.cancelled.is_set():
            raise RequestCancelled("Shell request was cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Shell request startup timed out")

    def _send(
        self,
        control: socket.socket,
        frame: bytes,
        deadline: float,
        *,
        allow_cancelled: bool = False,
    ) -> None:
        pending = memoryview(frame)
        with selectors.DefaultSelector() as readiness:
            readiness.register(control, selectors.EVENT_WRITE)
            while pending:
                if not allow_cancelled:
                    self._check(deadline)
                elif time.monotonic() >= deadline:
                    raise TimeoutError("Shell request cleanup timed out")
                if not readiness.select(_POLL_S):
                    continue
                try:
                    sent = control.send(pending)
                except BlockingIOError:
                    continue
                if sent <= 0:
                    raise ConnectionError("Shell owner channel ended")
                pending = pending[sent:]

    def _read_frame(self, control: socket.socket, pending: bytearray) -> bytes | None:
        if b"\n" not in pending:
            try:
                chunk = control.recv(1025 - len(pending))
            except BlockingIOError:
                return None
            if not chunk:
                raise ConnectionError("Shell bootstrap channel ended")
            pending.extend(chunk)
        end = pending.find(b"\n")
        if end > 1024 or (end < 0 and len(pending) > 1024):
            raise OSError("Shell bootstrap returned an oversized frame")
        if b"\n" not in pending:
            return None
        frame = bytes(pending[:end])
        del pending[: end + 1]
        return frame

    def _abort_command(
        self,
        control: socket.socket,
        pending: bytearray,
        readiness: selectors.BaseSelector,
        token: str,
    ) -> None:
        """Let the bootstrap signal its unreaped child before retiring the owner."""
        deadline = time.monotonic() + _DRAIN_TIMEOUT_S
        try:
            self._send(control, f"abort:{token}\n".encode("ascii"), deadline, allow_cancelled=True)
            while time.monotonic() < deadline:
                frame = self._read_frame(control, pending)
                if frame == f"stopped:{token}".encode("ascii"):
                    return
                if frame is not None:
                    prefix = f"exit:{token}:".encode("ascii")
                    if not frame.startswith(prefix):
                        return
                    int(frame[len(prefix) :])
                    continue
                readiness.select(min(_POLL_S, max(0, deadline - time.monotonic())))
        except (OSError, ValueError):
            # Broken peers still receive the bounded process-tree cleanup.
            pass

    def run(
        self,
        *,
        argv: list[str],
        cwd: Path,
        policy: SandboxPolicy,
        launcher_env: dict[str, str],
        command_env: dict[str, str],
        timeout: int,
        max_output: int,
        spawn: Callable[[list[str], dict[str, str], tuple[int, ...]], subprocess.Popen[bytes]],
    ) -> ShellRequestResult:
        if not supports_standalone_shell(policy):
            raise OSError("Standalone shell support changed before launch")
        if self._admitted:
            raise RuntimeError("A shell request can only run once")
        deadline = time.monotonic() + _STARTUP_TIMEOUT_S
        self._check(deadline)
        token = secrets.token_hex(32)
        config: dict[str, object] = {
            "token": token,
            "argv": argv,
            "cwd": str(cwd),
            "env": command_env,
            "separate_group": not policy.active,
        }
        if policy.egress_relay_port is not None or policy.egress_socket_path is not None:
            if policy.egress_relay_port is None or policy.egress_socket_path is None:
                raise ValueError("Shell request needs complete egress relay configuration")
            config["relay"] = {
                "source": str(Path(__file__).resolve().with_name("egress") / "relay.py"),
                "port": policy.egress_relay_port,
                "socket_path": policy.egress_socket_path,
            }
        configuration = json.dumps(config).encode("utf-8") + b"\n"
        if len(configuration) > _posix_shell_bootstrap._MAX_CONFIG_BYTES:
            raise ValueError("Shell request configuration is too large")
        process = None
        capture = None
        encoding = None
        exit_code = None
        timed_out = False
        completed = False
        outputs = None
        with contextlib.ExitStack() as resources:
            parent, child = socket.socketpair()
            resources.enter_context(parent)
            resources.enter_context(child)
            parent.setblocking(False)
            pending = bytearray()
            readiness = resources.enter_context(selectors.DefaultSelector())
            readiness.register(parent, selectors.EVENT_READ)
            wrapped = [sys.executable, "-P", "-c", _bootstrap_source(), str(child.fileno())]
            if policy.active:
                backend = get_backend(policy.backend_type)
                backend.prepare_launcher_filesystem(policy, cwd)
                wrapped = backend.wrap_launcher_argv(wrapped, policy, cwd)
            try:
                process = spawn(wrapped, launcher_env, (child.fileno(),))
                child.close()
                remember_process_group(process)
                self._send(parent, configuration, deadline)
                ready = None
                while ready is None:
                    self._check(deadline)
                    if readiness.select(_POLL_S):
                        ready = self._read_frame(parent, pending)
                failure_prefix = f"failed:{token}:".encode("ascii")
                if ready.startswith(failure_prefix):
                    try:
                        phase, kind, number = (
                            ready[len(failure_prefix) :].decode("ascii").split(":")
                        )
                        phase = _posix_shell_bootstrap._STARTUP_PHASES[phase]
                        kind = _posix_shell_bootstrap._STARTUP_FAILURES[kind]
                        code = int(number)
                        if not 0 <= code <= 4095:
                            raise ValueError("Invalid startup error code")
                    except (KeyError, ValueError, UnicodeError) as exc:
                        raise OSError(
                            "Shell bootstrap returned an invalid startup diagnostic"
                        ) from exc
                    suffix = f" ({errno.errorcode.get(code, f'errno {code}')})" if code else ""
                    raise OSError(f"Shell bootstrap startup failed during {phase}: {kind}{suffix}")
                prefix = f"ready:{token}:".encode("ascii")
                if not ready.startswith(prefix):
                    raise OSError("Shell bootstrap did not identify this request")
                try:
                    encoding = ready[len(prefix) :].decode("ascii")
                    if not 1 <= len(encoding) <= 128:
                        raise ValueError("Invalid encoding length")
                    codecs.lookup(encoding)
                except (LookupError, UnicodeError, ValueError) as exc:
                    raise OSError("Shell bootstrap returned an invalid encoding") from exc
                # The separate command leader already exists behind its admission gate.
                refresh_process_tree(process)
                capture = BoundedPipeCapture(
                    process.stdout, process.stderr, encoding=encoding, max_chars=max_output
                )
                resources.callback(capture.close)
                # A partial admission may already have run; it is never replayable.
                self._check(deadline)
                self._admitted = True
                self._send(parent, f"admit:{token}\n".encode("ascii"), deadline)
                deadline = time.monotonic() + timeout
                next_refresh = time.monotonic()
                while True:
                    if self.cancelled.is_set():
                        raise RequestCancelled("Shell request was cancelled")
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    if time.monotonic() >= next_refresh:
                        refresh_process_tree(process)
                        next_refresh = time.monotonic() + _POLL_S
                    if exit_code is None:
                        frame = self._read_frame(parent, pending)
                        if frame is not None:
                            prefix = f"exit:{token}:".encode("ascii")
                            if not frame.startswith(prefix):
                                raise OSError("Shell bootstrap returned an invalid result")
                            try:
                                exit_code = int(frame[len(prefix) :])
                            except ValueError as exc:
                                raise OSError(
                                    "Shell bootstrap returned an invalid exit status"
                                ) from exc
                    if capture.poll(min(_POLL_S, max(0, deadline - time.monotonic()))):
                        if exit_code is None:
                            readiness.select(min(_POLL_S, max(0, deadline - time.monotonic())))
                            continue
                        outputs = capture.result()
                        if all(output.decoding_error is None for output in outputs):
                            self._send(
                                parent,
                                f"complete:{token}\n".encode("ascii"),
                                time.monotonic() + _DRAIN_TIMEOUT_S,
                            )
                            completed = True
                        break
            finally:
                if process is not None:
                    try:
                        if completed:
                            try:
                                process.wait(timeout=_DRAIN_TIMEOUT_S)
                            except BaseException:
                                _stop_launcher(process)
                                raise
                        else:
                            try:
                                if not policy.active:
                                    refresh_process_tree(process)
                                    if self._admitted:
                                        self._abort_command(parent, pending, readiness, token)
                            finally:
                                _stop_launcher(process)
                        if capture is not None:
                            drain_deadline = time.monotonic() + _DRAIN_TIMEOUT_S
                            while time.monotonic() < drain_deadline and not capture.poll(_POLL_S):
                                pass
                    finally:
                        for stream in (process.stdin, process.stdout, process.stderr):
                            if stream is not None:
                                stream.close()
        assert capture is not None and encoding is not None
        stdout, stderr = capture.partial_result() if outputs is None else outputs
        return ShellRequestResult(
            stdout, stderr, None if timed_out else exit_code, timed_out, encoding
        )
