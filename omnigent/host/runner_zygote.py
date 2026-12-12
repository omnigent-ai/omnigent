"""Host-side client for the runner zygote forkserver.

The host daemon talks to a single long-lived zygote process
(:mod:`omnigent.runner._zygote`) over an ``AF_UNIX`` socketpair. The zygote
imports the runner graph once and ``os.fork()``s a child per session, so the
~120MB import floor is shared copy-on-write instead of paid per runner.

This module owns:

* :class:`ZygoteManager` — lazily spawns the zygote (a plain ``Popen`` of a
  fresh interpreter, so it never inherits the daemon's asyncio loop / threads),
  and exposes ``fork_runner`` plus the poll/terminate/kill primitives the
  daemon needs.
* :class:`ZygoteRunnerProc` — a minimal stand-in for ``subprocess.Popen`` that
  ``_RunnerHandle`` and the daemon's watch/stop/cleanup paths use unchanged. The
  daemon is NOT the forked runner's OS parent, so ``poll``/``returncode``/
  ``wait`` round-trip to the zygote (the real parent) for exit status, while
  ``terminate``/``kill`` signal the captured process identity directly.

This code runs on any POSIX host (the gate is ``IS_POSIX``); the copy-on-write
*savings* are Linux-specific, but the fork/protocol path executes on macOS too.
On by default; set ``OMNIGENT_RUNNER_ZYGOTE=0`` to opt out. The daemon falls
back to direct ``Popen`` on any failure, so the zygote is never a hard
dependency.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import BinaryIO

import psutil

from omnigent._platform import IS_POSIX
from omnigent.inner import _proc
from omnigent.process_logging import child_logging_popen_kwargs, env_truthy
from omnigent.runner._zygote import ZYGOTE_CONTROL_FD_ENV_VAR, ZYGOTE_ENABLED_ENV_VAR

logger = logging.getLogger(__name__)

# Bound each control round-trip so a wedged zygote can never hang the daemon;
# fork + reply is sub-millisecond locally, so this is purely a safety net.
_CONTROL_TIMEOUT_S = 30.0

# A gone runner whose exit status is unavailable from its zygote's control
# channel still needs a nonzero result, even while that parent remains alive.
_ZYGOTE_LOST_EXIT_CODE = 254


class ZygoteUnavailable(RuntimeError):
    """The zygote could not be started or stopped responding.

    The daemon catches this and falls back to a direct ``Popen`` launch.
    """


class ZygoteRunnerProc:
    """A ``subprocess.Popen``-shaped handle for a zygote-forked runner.

    Implements only the surface the daemon uses on a runner handle: ``pid``,
    ``poll()``, ``returncode``, ``wait()``, ``terminate()``, ``kill()``, ``stop()``. Exit
    status comes from the zygote (the real parent); signals use the captured
    process identity.

    :param pid: The forked runner's process id.
    :param manager: The owning :class:`ZygoteManager`, used to poll exit status.
    :param zygote_generation: The forkserver generation that owns this child.
    """

    def __init__(
        self, pid: int, manager: ZygoteManager, *, zygote_generation: int | None = None
    ) -> None:
        self.pid = pid
        self._manager = manager
        self._zygote_generation = (
            manager._generation if zygote_generation is None else zygote_generation
        )
        self.returncode: int | None = None
        self._poll_lock = threading.Lock()
        try:
            self._process: psutil.Process | None = psutil.Process(pid)
        except psutil.NoSuchProcess:
            self._process = None

    def poll(self) -> int | None:
        """Return the exit code if the runner has exited, else ``None``.

        Caches the first observed exit code in :attr:`returncode`, matching
        ``subprocess.Popen.poll`` semantics the daemon relies on.
        """
        # Publish a consumed exit status before another poll can replace it.
        with self._poll_lock:
            if self.returncode is not None:
                return self.returncode
            code = self._manager.poll(self.pid, zygote_generation=self._zygote_generation)
            if code is not None:
                self.returncode = code
            return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        """Block until the runner exits or *timeout* elapses.

        :param timeout: Max seconds to wait; ``None`` waits indefinitely.
        :returns: The runner exit code.
        :raises subprocess.TimeoutExpired: If *timeout* elapses first.
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            code = self.poll()
            if code is not None:
                return code
            if timeout is not None and deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(cmd="omnigent.runner._zygote", timeout=timeout)
            time.sleep(0.05)

    def terminate(self) -> None:
        """Send ``SIGTERM`` to the runner (best-effort)."""
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        """Send ``SIGKILL`` to the runner (best-effort)."""
        self._signal(getattr(signal, "SIGKILL", signal.SIGTERM))

    def stop(self, timeout: float = 5.0) -> None:
        """Terminate without waiting for forkserver IPC, then escalate after *timeout*.

        The captured process identity protects against PID reuse. Only the
        forkserver poller may consume and cache this child's actual exit code.
        """
        process = self._process
        if self.returncode is not None or process is None:
            return
        with contextlib.suppress(psutil.NoSuchProcess):
            for send_signal in (process.terminate, process.kill):
                if not process.is_running() or not _proc.process_alive(self.pid):
                    return
                send_signal()
                deadline = time.monotonic() + timeout
                while process.is_running() and _proc.process_alive(self.pid):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(0.05, remaining))
                else:
                    return

    def _signal(self, sig: int) -> None:
        """Signal the captured runner, ignoring an exited or inaccessible process.

        :param sig: POSIX signal number.
        """
        process = self._process
        if self.returncode is not None or process is None:
            return
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            process.send_signal(sig)


class ZygoteManager:
    """Owns the daemon's connection to the runner zygote forkserver.

    Thread-safe: all fork and poll control exchanges are synchronous and
    serialized under one lock.

    :param python_executable: Interpreter to launch the zygote with; defaults
        to ``sys.executable``.
    :param log_path: Optional file for the zygote's own stdout/stderr.
    """

    def __init__(
        self,
        *,
        python_executable: str | None = None,
        log_path: Path | None = None,
    ) -> None:
        self._python = python_executable or sys.executable
        self._log_path = log_path
        self._proc: subprocess.Popen[bytes] | None = None
        self._sock: socket.socket | None = None
        self._control_failed = False
        self._generation = 0
        self._lock = threading.RLock()

    @property
    def pid(self) -> int | None:
        """The zygote process pid, or ``None`` if not started."""
        return self._proc.pid if self._proc is not None else None

    @property
    def unreaped_pid(self) -> int | None:
        """Return the zygote pid only while its exit status is still pending.

        Poll the local Popen without the control lock or a socket round-trip,
        retaining any exit code for the manager's other lifecycle operations.
        """
        proc = self._proc
        return proc.pid if proc is not None and proc.poll() is None else None

    def is_running(self) -> bool:
        """Whether the zygote process is started and has not exited."""
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> None:
        """Spawn the zygote if it is not already running.

        The zygote is a fresh ``Popen`` interpreter (never a fork of this
        multithreaded async daemon). One end of an ``AF_UNIX`` socketpair is
        passed to it via ``pass_fds``; the daemon keeps the other end.

        :raises ZygoteUnavailable: If the process could not be spawned or does
            not answer an initial ping.
        """
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                if self._control_failed:
                    raise ZygoteUnavailable("runner zygote control channel is unusable")
                return
            if self._sock is not None:
                self._sock.close()
                self._sock = None
            parent_sock, child_sock = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                proc = self._spawn_zygote_process(child_sock.fileno())
            except OSError as exc:
                parent_sock.close()
                child_sock.close()
                raise ZygoteUnavailable(f"failed to spawn runner zygote: {exc}") from exc
            # The child owns its copy of child_fd now; close ours.
            child_sock.close()
            parent_sock.settimeout(_CONTROL_TIMEOUT_S)
            self._generation += 1
            self._proc = proc
            self._sock = parent_sock
            self._control_failed = False

            # Prewarming and session launch can race. Keep the readiness check
            # and failed-start cleanup locked so neither caller can use an
            # unverified parent that the other caller is about to terminate.
            try:
                reply = self._exchange({"cmd": "ping"})
                answered = bool(reply.get("pong"))
            except ZygoteUnavailable:
                self.stop()
                raise
            if not answered:
                self.stop()
                raise ZygoteUnavailable("runner zygote did not answer ping")

    def _spawn_zygote_process(self, child_fd: int) -> subprocess.Popen[bytes]:
        """Popen the zygote interpreter, handing it *child_fd* as its control fd.

        :param child_fd: The child end of the control socketpair to pass through.
        :returns: The spawned zygote process.
        :raises OSError: If the interpreter could not be spawned.
        """
        env = {**os.environ, ZYGOTE_CONTROL_FD_ENV_VAR: str(child_fd)}
        # glibc reads these once, when its allocator initializes at exec. This is
        # the only exec on the zygote path — forked runners just replace
        # os.environ, far too late to matter — so the cap must be applied here to
        # reach every child. setdefault keeps an operator override winning.
        for key, value in _proc.malloc_tuning_env().items():
            env.setdefault(key, value)
        with contextlib.ExitStack() as stack:
            # The zygote's own stdout/stderr go to its log file when configured,
            # else inherit the daemon's; stdin is always /dev/null.
            log_fh: BinaryIO | None = None
            if self._log_path is not None:
                log_fh = stack.enter_context(open(self._log_path, "ab", buffering=0))
            # Forward the --log-to-stderr terminal fd so runners forked by the
            # zygote can mirror to the daemon's TTY exactly like the direct-Popen
            # path. The helper dups the fd, rewrites env[LOG_TTY_FD] to the duped
            # number, and yields it in pass_fds; the zygote then propagates that
            # (zygote-local) number into each forked child's env.
            tty_kwargs = stack.enter_context(child_logging_popen_kwargs(env))
            pass_fds = (child_fd, *tty_kwargs.get("pass_fds", ()))
            return subprocess.Popen(
                # -P keeps the daemon's cwd off sys.path, so a daemon started
                # inside an omnigent checkout can't hand forked runners a
                # different omnigent than the installed one.
                [self._python, "-P", "-m", "omnigent.runner._zygote"],
                env=env,
                pass_fds=pass_fds,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                # Avoid pinning the daemon's potentially transient cwd.
                cwd="/",
                # Own session, inherited by every fork: a hangup of the daemon's
                # terminal must not reach runners or harnesses mid-turn.
                **_proc.spawn_kwargs(),
            )

    def fork_runner(self, env: dict[str, str], log_path: str, workspace: str) -> ZygoteRunnerProc:
        """Ask the zygote to fork a runner with *env*, returning its handle.

        :param env: Full runner environment (the child replaces ``os.environ``
            with it). Must already carry ``RUNNER_PARENT_PID`` set to the
            zygote's pid so the runner's orphan watchdog stays correct.
        :param log_path: Session log path the child points stdout/stderr at.
        :param workspace: Existing session workspace to use as the child's cwd.
            Required: a daemon may outlive the checkout it started from, so
            inheriting its cwd would make every ``Path.cwd()`` in the runner
            raise ``FileNotFoundError``.
        :returns: A :class:`ZygoteRunnerProc` for the forked runner.
        :raises ZygoteUnavailable: If the zygote is down or reports a fork error.
        """
        generation = self._generation
        reply = self._exchange(
            {
                "cmd": "fork",
                "env": env,
                "log_path": log_path,
                "cwd": workspace,
            },
            zygote_generation=generation,
        )
        if "error" in reply:
            raise ZygoteUnavailable(f"zygote fork failed: {reply['error']}")
        pid = reply.get("pid")
        if not isinstance(pid, int):
            raise ZygoteUnavailable(f"zygote returned no pid: {reply!r}")
        return ZygoteRunnerProc(pid, self, zygote_generation=generation)

    def poll(self, pid: int, *, zygote_generation: int | None = None) -> int | None:
        """Return the exit code for a forked runner, or ``None`` if still live.

        :param pid: The forked runner pid.
        :param zygote_generation: The child's forkserver generation, if pinned.
        :returns: Exit code once the zygote has reaped it, else ``None``.
        """
        try:
            reply = self._exchange(
                {"cmd": "poll", "pid": pid}, zygote_generation=zygote_generation
            )
        except ZygoteUnavailable:
            # An unavailable control channel cannot supply exit status. Probe
            # the PID directly, reporting a sentinel only once it is gone.
            return None if _proc.process_alive(pid) else _ZYGOTE_LOST_EXIT_CODE
        code = reply.get("returncode")
        return code if isinstance(code, int) else None

    def stop(self) -> None:
        """Terminate the zygote and close the control socket.

        Its forked runner children reparent and self-terminate via their orphan
        watchdog, so no runner is left stranded.
        """
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                finally:
                    self._sock = None
            if self._proc is not None:
                if self._proc.poll() is None:
                    self._proc.terminate()
                    try:
                        self._proc.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        self._proc.kill()
                        # Reap after SIGKILL so the zygote doesn't linger as a
                        # zombie until the daemon exits / the Popen is GC'd.
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            self._proc.wait(timeout=5.0)
                self._proc = None

    def _exchange(
        self, request: dict[str, object], *, zygote_generation: int | None = None
    ) -> dict[str, object]:
        """Send one request and read one JSON reply under the control lock.

        :param request: The protocol request (``ping`` / ``fork`` / ``poll``).
        :param zygote_generation: Refuse exchanges with a replacement forkserver.
        :returns: The decoded reply.
        :raises ZygoteUnavailable: On any socket error or if the zygote closed.
        """
        with self._lock:
            if zygote_generation is not None and zygote_generation != self._generation:
                raise ZygoteUnavailable("runner belongs to a previous zygote generation")
            if self._control_failed:
                raise ZygoteUnavailable("runner zygote control channel is unusable")
            sock = self._sock
            if sock is None:
                raise ZygoteUnavailable("runner zygote is not running")
            try:
                sock.sendall(json.dumps(request).encode("utf-8") + b"\n")
                return self._read_reply(sock)
            except (OSError, ValueError, ZygoteUnavailable) as exc:
                # A late or partial reply cannot be assigned to the next request.
                # Keep the socket open: daemon EOF would kill healthy children.
                self._control_failed = True
                raise ZygoteUnavailable(f"runner zygote control error: {exc}") from exc

    @staticmethod
    def _read_reply(sock: socket.socket) -> dict[str, object]:
        """Read one newline-delimited JSON reply from *sock*.

        :param sock: The connected control socket.
        :returns: The decoded reply mapping.
        :raises ZygoteUnavailable: On EOF (zygote exited) before a full line.
        :raises OSError: On a socket-level failure (surfaced by the caller).
        """
        buf = bytearray()
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise ZygoteUnavailable("runner zygote closed the control socket")
            buf.extend(chunk)
        line, _, _ = bytes(buf).partition(b"\n")
        decoded = json.loads(line)
        if not isinstance(decoded, dict):
            raise ZygoteUnavailable(f"runner zygote sent a non-object reply: {decoded!r}")
        return decoded


def runner_zygote_enabled() -> bool:
    """Whether runners fork from the zygote: POSIX, unless the opt-out env var is falsy."""
    optout = os.environ.get(ZYGOTE_ENABLED_ENV_VAR)
    return IS_POSIX and not (optout is not None and not env_truthy(optout))


# The zygote a starting host process began early, until its HostProcess claims it.
_prestarted_zygote: ZygoteManager | None = None


def prestart_runner_zygote() -> None:
    """Begin starting this process's runner zygote on a background thread.

    Called as early as a host process knows it will serve, so the zygote's
    import of the runner graph overlaps the host's own imports and startup
    round trips. With one usable CPU that import would instead take the CPU
    from the host and bring it online later, so nothing starts here and the
    host starts its own zygote once it runs. A failed start is left for the
    host to retry at first launch. A zygote nobody claims exits with this
    process, when its socket closes.
    """
    global _prestarted_zygote
    if _prestarted_zygote is not None or not runner_zygote_enabled():
        return
    if _proc.usable_cpu_count() < 2:
        return
    zygote = _prestarted_zygote = ZygoteManager()

    def start() -> None:
        with contextlib.suppress(ZygoteUnavailable):
            zygote.start()

    threading.Thread(target=start, name="host-zygote-prestart", daemon=True).start()


def claim_prestarted_runner_zygote() -> ZygoteManager | None:
    """Hand over the zygote begun by :func:`prestart_runner_zygote`, starting one now if none.

    :returns: The manager for the host to adopt, or ``None`` when the zygote is
        disabled or one usable CPU leaves its start to the host.
    """
    global _prestarted_zygote
    prestart_runner_zygote()
    zygote, _prestarted_zygote = _prestarted_zygote, None
    return zygote


def discard_prestarted_runner_zygote() -> None:
    """Stop a prestarted zygote no host claimed, e.g. when startup failed first."""
    global _prestarted_zygote
    zygote, _prestarted_zygote = _prestarted_zygote, None
    if zygote is not None:
        with contextlib.suppress(Exception):
            zygote.stop()
