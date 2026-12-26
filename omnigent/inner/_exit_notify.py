"""Kernel notification that one process exited, for a watcher that is not its parent.

The runner zygote is the OS parent of every runner and harness, so the host
daemon (for its runners) and each runner (for its harness) cannot ``waitpid``
the process they care about. Asking the zygote on a timer costs a control-socket
round trip per child per tick on the one thread that also serves new forks. An
:class:`ExitNotifier` instead lets the kernel say when the process is gone:

* Linux 5.3+: a pidfd, readable once the process has exited. Opened with
  ``os.pidfd_open`` where Python exposes it, else the raw syscall: CPython
  builds compiled against an older libc (such as the standalone builds ``uv``
  installs) omit the wrapper although the kernel has the call.
* macOS / BSD: a kqueue with an ``EVFILT_PROC`` / ``NOTE_EXIT`` filter.

Either one refers to the process itself, not to its number, so a recycled pid
cannot fire it. Callers still ask the parent for the exit code, once, after the
notifier fires. A notifier only exists when the platform offers one; callers
keep their timed fallback otherwise.

Arm the notifier *before* confirming with the parent that the pid is still the
child it forked: a child that exited and was reaped before the notifier opened
would leave it pointing at whatever process reused the number.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import os
import select
import sys

# pidfd_open's number is the same on every Linux architecture (added after the
# syscall tables were unified).
_SYS_PIDFD_OPEN = 434


def _pidfd_open(pid: int) -> int:
    """Open a pidfd for *pid*.

    :param pid: The process to refer to.
    :returns: The new descriptor (close-on-exec).
    :raises ProcessLookupError: If no such process exists.
    :raises OSError: If the kernel or platform has no pidfds.
    """
    opener = getattr(os, "pidfd_open", None)
    if opener is not None:
        return opener(pid)
    if not sys.platform.startswith("linux"):
        raise OSError(errno.ENOSYS, "pidfd_open is Linux-only")
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(ctypes.c_long(_SYS_PIDFD_OPEN), ctypes.c_long(pid), ctypes.c_long(0))
    if fd < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))  # ESRCH becomes ProcessLookupError
    return fd


class ExitNotifier:
    """One process's exit, as a pollable descriptor.

    Build with :meth:`open`; close with :meth:`close` (idempotent).

    :param fd: The descriptor that becomes readable when the process exits.
    :param kqueue: The owning kqueue on macOS / BSD, else ``None``.
    :param fired: Whether the exit is already known (a kqueue that could not
        register because the process had already exited).
    """

    def __init__(
        self,
        fd: int,
        *,
        kqueue: select.kqueue | None = None,  # pyrefly: ignore[missing-attribute]
        fired: bool = False,
    ) -> None:
        self._fd: int | None = fd
        self._kqueue = kqueue
        self._fired = fired

    @classmethod
    def open(cls, pid: int) -> ExitNotifier | None:
        """Arm a notifier for *pid*, or return ``None`` when none is available.

        Never raises ``OSError``: when no notifier can be set up (the platform
        has none, a sandbox refuses the call, no descriptor is left), callers
        get ``None`` and keep their timed polling.

        :param pid: The process to watch; it need not be a child of this one.
        :returns: A notifier, or ``None``. A process that is already gone gives
            a notifier that has already fired.
        """
        try:
            return cls._open(pid)
        except OSError:
            return None

    @classmethod
    def _open(cls, pid: int) -> ExitNotifier | None:
        """Body of :meth:`open`; any ``OSError`` means no notifier."""
        if sys.platform.startswith("linux"):
            try:
                return cls(_pidfd_open(pid))
            except ProcessLookupError:
                return cls._already_exited()
            except OSError:
                pass  # ENOSYS on an old kernel, EPERM under seccomp: try the next one
        if not hasattr(select, "kqueue"):
            return None
        # pyrefly: ignore[missing-attribute]  # macOS and BSD only
        queue = select.kqueue()
        try:
            # pyrefly: ignore[missing-attribute]
            event = select.kevent(
                pid,
                select.KQ_FILTER_PROC,  # pyrefly: ignore[missing-attribute]
                select.KQ_EV_ADD | select.KQ_EV_ONESHOT,  # pyrefly: ignore[missing-attribute]
                select.KQ_NOTE_EXIT,  # pyrefly: ignore[missing-attribute]
            )
            queue.control([event], 0)
        except ProcessLookupError:
            return cls(queue.fileno(), kqueue=queue, fired=True)
        except BaseException:
            queue.close()
            raise
        return cls(queue.fileno(), kqueue=queue)

    @classmethod
    def _already_exited(cls) -> ExitNotifier:
        """A notifier for a process that was gone before it could be watched."""
        read_end, write_end = os.pipe()
        os.close(write_end)  # EOF: always readable
        return cls(read_end, fired=True)

    def exited(self) -> bool:
        """Whether the process has exited. Never blocks.

        :returns: ``True`` once the process is gone (a zombie counts).
        """
        if self._fired:
            return True
        fd = self._fd
        if fd is None:
            return True
        if self._kqueue is not None:
            if self._kqueue.control(None, 1, 0):
                self._fired = True
        else:
            # poll, not select: a busy host daemon holds descriptors past
            # select's 1024 limit.
            poller = select.poll()
            poller.register(fd, select.POLLIN)
            self._fired = bool(poller.poll(0))
        return self._fired

    async def wait(self) -> None:
        """Return once the process has exited, without blocking the event loop."""
        if self.exited():
            return
        fd = self._fd
        if fd is None:
            return
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[None] = loop.create_future()

        def _on_readable() -> None:
            if not ready.done():
                ready.set_result(None)

        loop.add_reader(fd, _on_readable)
        try:
            await ready
        finally:
            loop.remove_reader(fd)
        self.exited()  # consume the kqueue event; a pidfd stays readable
        self._fired = True

    def close(self) -> None:
        """Release the descriptor. Safe to call more than once."""
        fd, self._fd = self._fd, None
        if self._kqueue is not None:
            with contextlib.suppress(OSError):
                self._kqueue.close()
            self._kqueue = None
        elif fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
