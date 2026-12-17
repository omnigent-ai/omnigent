"""Run a disposable shell without importing the application dependency tree.

The owner passes this stdlib-only source to Python inside the request sandbox.
The bootstrap retains the group leader until its owner acknowledges completion.
"""

from __future__ import annotations

import contextlib
import json
import locale
import logging
import os
import runpy
import select
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Sequence
from typing import Any, BinaryIO, TextIO

_MAX_CONFIG_BYTES = 8 * 1024 * 1024
_STARTUP_TIMEOUT_S = 10.0
_RELAY_MODULE = "_omnigent_shell_request_relay"
_STARTUP_PHASES = {
    "cwd": "working directory",
    "relay": "egress relay setup",
    "locale": "locale setup",
    "command": "command group setup",
}
_STARTUP_FAILURES = {
    "os": "operating system error",
    "timeout": "timeout",
    "configuration": "invalid configuration",
}
_DARWIN_NOTE_EXITSTATUS = 0x04000000
_CAN_PIN_COMMAND = all(
    hasattr(os, name) for name in ("waitid", "P_PID", "WEXITED", "WNOWAIT")
) or (sys.platform == "darwin" and hasattr(select, "kqueue"))
_COMMAND_GATE = """\
import json, os, signal, sys
configuration = json.load(sys.stdin.buffer)
for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_DFL)
sink = os.open(os.devnull, os.O_RDONLY)
os.dup2(sink, 0)
os.close(sink)
os.execvpe(configuration["argv"][0], configuration["argv"], configuration["env"])
"""


def _read_frame(control: socket.socket, limit: int) -> bytes:
    frame = bytearray()
    while b"\n" not in frame:
        chunk = control.recv(min(65536, limit + 1 - len(frame)))
        if not chunk:
            raise ConnectionError("Shell owner channel ended")
        frame.extend(chunk)
        if len(frame) > limit:
            raise ValueError("Shell owner frame is too large")
    if not frame.endswith(b"\n") or b"\n" in frame[:-1]:
        raise ValueError("Invalid shell owner frame")
    return bytes(frame[:-1])


def _release_output(stdout: TextIO, stderr: TextIO) -> None:
    stdout.flush()
    stderr.flush()
    with open(os.devnull, "wb", buffering=0) as sink:
        os.dup2(sink.fileno(), stdout.fileno())
        os.dup2(sink.fileno(), stderr.fileno())


def _handle_command_signal(_signum: int, _frame: object) -> None:
    pass


def _abort_group() -> None:
    try:
        os.killpg(os.getpid(), signal.SIGKILL)
    finally:
        os.kill(os.getpid(), signal.SIGKILL)


class _CommandGroup:
    """Keep a command's separate group pinned until its owner decides retirement."""

    def __init__(self, argv: list[str], cwd: str, env: dict[str, str], separate: bool) -> None:
        self.argv, self.cwd, self.env, self.separate = argv, cwd, env, separate
        self.process: subprocess.Popen[bytes] | None = None
        self.gate: BinaryIO | None = None
        self.exit_queue: Any = None
        self.lock = threading.Lock()
        self.aborted = False
        self.retired = False
        if separate:
            reader, writer = os.pipe()
            self.gate = os.fdopen(writer, "wb")
            try:
                with os.fdopen(reader, "rb", buffering=0) as admission:
                    self.process = subprocess.Popen(
                        [sys.executable, "-I", "-S", "-c", _COMMAND_GATE],
                        cwd=cwd,
                        env=env,
                        stdin=admission,
                        close_fds=True,
                        start_new_session=True,
                    )
                if sys.platform == "darwin":
                    self.exit_queue = select.kqueue()
                    event = select.kevent(
                        self.process.pid,
                        filter=select.KQ_FILTER_PROC,
                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                        fflags=select.KQ_NOTE_EXIT | _DARWIN_NOTE_EXITSTATUS,
                    )
                    self.exit_queue.control([event], 0, 0)
            except BaseException:
                self.close(normal=False)
                raise

    def start(self) -> None:
        with self.lock:
            if self.aborted:
                return
            gate = self.gate
            if gate is None:
                self.process = subprocess.Popen(
                    self.argv, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, close_fds=True
                )
                return
        # Aborting must be able to signal the pinned child while a pipe write stalls.
        gate.write(json.dumps({"argv": self.argv, "env": self.env}).encode("utf-8"))
        gate.close()

    def wait_status(self) -> int:
        assert self.process is not None
        if not self.separate:
            return self.process.wait()
        if sys.platform == "darwin":
            assert self.exit_queue is not None
            event = self.exit_queue.control(None, 1, None)[0]
            if (
                event.ident != self.process.pid
                or event.flags & select.KQ_EV_ERROR
                or not event.fflags & _DARWIN_NOTE_EXITSTATUS
            ):
                raise OSError("Command exit status was not reported")
            return os.waitstatus_to_exitcode(event.data)
        status = os.waitid(os.P_PID, self.process.pid, os.WEXITED | os.WNOWAIT)
        if status is None:
            raise OSError("Command exit status was not reported")
        return status.si_status if status.si_code == os.CLD_EXITED else -status.si_status

    def abort(self) -> None:
        if not self.separate:
            self.aborted = True
            return
        with self.lock:
            self.aborted = True
            if self.process is not None and not self.retired:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(self.process.pid, signal.SIGKILL)

    def close(self, *, normal: bool) -> None:
        try:
            if not normal:
                self.abort()
            with self.lock:
                self.retired = True
                if self.gate is not None:
                    self.gate.close()
                if self.process is not None:
                    self.process.wait(timeout=2)
        finally:
            if self.exit_queue is not None:
                self.exit_queue.close()


def _prepare_command(
    control: socket.socket,
    token: str,
    argv: list[str],
    cwd: str,
    env: dict[str, str],
    separate: bool,
    relay: Any,
) -> tuple[_CommandGroup, str]:
    phase = "cwd"
    try:
        os.chdir(cwd)
        phase = "relay"
        if relay is not None:
            relay_logger = logging.getLogger(_RELAY_MODULE)
            relay_logger.handlers = [logging.NullHandler()]
            relay_logger.propagate = False
            start_relay = runpy.run_path(relay["source"], run_name=_RELAY_MODULE)["start_relay"]
            if not start_relay(relay["port"], relay["socket_path"]).wait(_STARTUP_TIMEOUT_S):
                raise TimeoutError("Shell request relay did not become ready")
        phase = "locale"
        encoding = "utf-8" if sys.flags.utf8_mode else locale.getencoding()
        locale_env = {
            key: value
            for key, value in os.environ.items()
            if key in {"LANG", "LANGUAGE"} or key.startswith("LC_")
        }
        for key in list(env):
            if key in {"LANG", "LANGUAGE"} or key.startswith("LC_"):
                env.pop(key)
        env.update(locale_env)
        phase = "command"
        return _CommandGroup(argv, cwd, env, separate), encoding
    except (OSError, ValueError, KeyError, TypeError) as error:
        kind = (
            "timeout"
            if isinstance(error, TimeoutError)
            else "os"
            if isinstance(error, OSError)
            else "configuration"
        )
        number = 0
        cause: BaseException | None = error
        for _ in range(4):
            candidate = cause.errno if isinstance(cause, OSError) else None
            if type(candidate) is int and 0 < candidate <= 4095:
                number = candidate
                break
            if cause is None:
                break
            cause = cause.__cause__
        # Fixed codes preserve useful diagnostics without sending paths or exception text.
        with contextlib.suppress(OSError):
            control.sendall(f"failed:{token}:{phase}:{kind}:{number}\n".encode("ascii"))
        raise


def _run(control: socket.socket) -> None:
    if os.getpid() <= 1 or os.getpgrp() != os.getpid():
        raise ValueError("Shell bootstrap must own its process group")
    # Caught handlers reset on exec; SIG_IGN would also change the command.
    for signum in (
        signal.SIGHUP,
        signal.SIGINT,
        signal.SIGQUIT,
        signal.SIGTERM,
        signal.SIGUSR1,
        signal.SIGUSR2,
    ):
        signal.signal(signum, _handle_command_signal)
    control.set_inheritable(False)
    control.settimeout(_STARTUP_TIMEOUT_S)
    config = json.loads(_read_frame(control, _MAX_CONFIG_BYTES))
    token, argv, cwd, env = (config[key] for key in ("token", "argv", "cwd", "env"))
    if (
        not isinstance(token, str)
        or len(token) != 64
        or any(c not in "0123456789abcdef" for c in token)
    ):
        raise ValueError("Invalid shell admission token")
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise ValueError("Invalid shell command")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise ValueError("Invalid shell working directory")
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise ValueError("Invalid shell environment")
    separate = config.get("separate_group")
    if type(separate) is not bool or (separate and not _CAN_PIN_COMMAND):
        raise ValueError("Invalid command group configuration")
    command, encoding = _prepare_command(
        control, token, argv, cwd, env, separate, config.get("relay")
    )
    completed = False
    try:
        control.sendall(f"ready:{token}:{encoding}\n".encode("ascii"))
        if _read_frame(control, 128) != f"admit:{token}".encode("ascii"):
            raise ConnectionError("Shell request was not admitted")
        control.settimeout(None)
        command_exited = threading.Event()
        result_lock = threading.Lock()

        def watch_owner() -> None:
            try:
                while True:
                    completion = _read_frame(control, 128)
                    if (
                        completion == f"complete:{token}".encode("ascii")
                        and command_exited.is_set()
                        and not command.aborted
                    ):
                        return
                    if completion == f"abort:{token}".encode("ascii") and separate:
                        command.abort()
                        with result_lock:
                            control.sendall(f"stopped:{token}\n".encode("ascii"))
                        continue
                    break
            except (OSError, ValueError):
                pass
            command.abort()
            _abort_group()

        watcher = threading.Thread(target=watch_owner, name="shell-owner", daemon=True)
        watcher.start()
        command.start()
        exit_code = command.wait_status()
        command_exited.set()
        # Only command descendants can retain output after its direct child exits.
        _release_output(sys.stdout, sys.stderr)
        with result_lock:
            control.sendall(f"exit:{token}:{exit_code}\n".encode("ascii"))
        watcher.join()
        completed = True
    finally:
        command.close(normal=completed)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    try:
        if len(arguments) != 1 or not 3 <= int(arguments[0]) <= 2_147_483_647:
            raise ValueError("Shell bootstrap needs a control descriptor")
        with socket.socket(fileno=int(arguments[0])) as control:
            _run(control)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Shell bootstrap failed: {exc}", file=sys.stderr)
        return 125
    return 0


if __name__ == "__main__":
    sys.exit(main())
