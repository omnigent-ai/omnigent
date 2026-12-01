"""Run a disposable shell without importing the application dependency tree.

The owner passes this stdlib-only source to Python inside the request sandbox.
The bootstrap retains the group leader until its owner acknowledges completion.
"""

from __future__ import annotations

import json
import locale
import logging
import os
import runpy
import signal
import socket
import subprocess
import sys
import threading
from collections.abc import Sequence
from typing import TextIO

_MAX_CONFIG_BYTES = 8 * 1024 * 1024
_STARTUP_TIMEOUT_S = 10.0
_RELAY_MODULE = "_omnigent_shell_request_relay"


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
    os.chdir(cwd)
    relay = config.get("relay")
    if relay is not None:
        relay_logger = logging.getLogger(_RELAY_MODULE)
        relay_logger.handlers = [logging.NullHandler()]
        relay_logger.propagate = False
        start_relay = runpy.run_path(relay["source"], run_name=_RELAY_MODULE)["start_relay"]
        if not start_relay(relay["port"], relay["socket_path"]).wait(_STARTUP_TIMEOUT_S):
            raise TimeoutError("Shell request relay did not become ready")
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
    control.sendall(f"ready:{token}:{encoding}\n".encode("ascii"))
    if _read_frame(control, 128) != f"admit:{token}".encode("ascii"):
        raise ConnectionError("Shell request was not admitted")
    control.settimeout(None)
    command_exited = threading.Event()

    def watch_owner() -> None:
        try:
            completion = _read_frame(control, 128)
            if completion == f"complete:{token}".encode("ascii") and command_exited.is_set():
                return
        except (OSError, ValueError):
            pass
        _abort_group()

    watcher = threading.Thread(target=watch_owner, name="shell-owner", daemon=True)
    watcher.start()
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, close_fds=True)
    exit_code = process.wait()
    command_exited.set()
    # Only command descendants can retain output after its direct child exits.
    _release_output(sys.stdout, sys.stderr)
    control.sendall(f"exit:{token}:{exit_code}\n".encode("ascii"))
    watcher.join()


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
