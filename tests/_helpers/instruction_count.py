"""
Count the instructions and cycles another process retires, per thread, with ``perf_event_open``.

Instructions retired are close to independent of box load: on a busy shared host,
repeated windows over the same work agree within a few percent, while CPU time swings
with cache and SMT contention. ``/proc`` CPU time also has 10 ms tick resolution, too
coarse for a millisecond-scale request. Cycles move with load and are reported only.

The counters are hardware events opened on every thread of the target process,
enabled exactly around the measured callable. ``perf_event_open`` needs Linux, a PMU
and a permissive ``kernel.perf_event_paranoid`` (counting another process's kernel
work needs ``<= 1``); :func:`instruction_counting_unavailable` says why it can't run.
"""

from __future__ import annotations

import ctypes
import fcntl
import os
import platform
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

_T = TypeVar("_T")

_SYSCALL_PERF_EVENT_OPEN = {"x86_64": 298, "aarch64": 241}
_PERF_TYPE_HARDWARE = 0
_PERF_COUNT_HW_CPU_CYCLES = 0
_PERF_COUNT_HW_INSTRUCTIONS = 1
_PERF_FORMAT_TOTAL_TIME_ENABLED = 1
_PERF_FORMAT_TOTAL_TIME_RUNNING = 2
_ATTR_FLAG_DISABLED = 1 << 0
_ATTR_FLAG_INHERIT = 1 << 1
_ATTR_FLAG_EXCLUDE_HV = 1 << 6
_PERF_FLAG_FD_CLOEXEC = 1 << 3
_PERF_EVENT_IOC_ENABLE = 0x2400
_PERF_EVENT_IOC_DISABLE = 0x2401
_ATTR_SIZE = 64  # PERF_ATTR_SIZE_VER0


def _open_counter(tid: int, config: int) -> int:
    """Open one disabled hardware counter on thread *tid*; return its fd."""
    attr = bytearray(_ATTR_SIZE)
    struct.pack_into(
        "<IIQQQQQ",
        attr,
        0,
        _PERF_TYPE_HARDWARE,
        _ATTR_SIZE,
        config,
        0,  # sample_period
        0,  # sample_type
        _PERF_FORMAT_TOTAL_TIME_ENABLED | _PERF_FORMAT_TOTAL_TIME_RUNNING,
        _ATTR_FLAG_DISABLED | _ATTR_FLAG_INHERIT | _ATTR_FLAG_EXCLUDE_HV,
    )
    buffer = ctypes.create_string_buffer(bytes(attr), _ATTR_SIZE)
    libc = ctypes.CDLL(None, use_errno=True)
    fd = libc.syscall(
        _SYSCALL_PERF_EVENT_OPEN[platform.machine()],
        buffer,
        ctypes.c_int(tid),
        ctypes.c_int(-1),
        ctypes.c_int(-1),
        ctypes.c_ulong(_PERF_FLAG_FD_CLOEXEC),
    )
    if fd < 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"perf_event_open on thread {tid}: {os.strerror(errno)}")
    return fd


def _read_scaled(fd: int) -> int:
    """A counter's value, scaled up if the kernel multiplexed it off the PMU."""
    value, enabled, running = struct.unpack("<QQQ", os.read(fd, 24))
    if running and running < enabled:
        return round(value * enabled / running)
    return value


def _thread_ids(pid: int) -> set[int]:
    return {int(entry.name) for entry in Path(f"/proc/{pid}/task").iterdir()}


def instruction_counting_unavailable(pid: int | None = None) -> str | None:
    """
    Why hardware instruction counting can't run here, or ``None`` when it can.

    :param pid: A process to probe, e.g. the server under test; defaults to this one.
    :returns: A human-readable reason, e.g. ``"perf_event_open: Permission denied
        (kernel.perf_event_paranoid=4)"``.
    """
    if platform.system() != "Linux" or platform.machine() not in _SYSCALL_PERF_EVENT_OPEN:
        return f"perf_event_open counting needs Linux on x86_64/aarch64, not {platform.platform()}"
    try:
        os.close(_open_counter(pid or os.getpid(), _PERF_COUNT_HW_INSTRUCTIONS))
    except OSError as exc:
        try:
            paranoid = Path("/proc/sys/kernel/perf_event_paranoid").read_text().strip()
        except OSError:
            paranoid = "unknown"
        return f"{exc} (kernel.perf_event_paranoid={paranoid})"
    return None


@dataclass(frozen=True)
class Counts:
    """What a process's threads retired during one window.

    :param instructions: Instructions retired, user plus kernel.
    :param cycles: CPU cycles, user plus kernel; moves with box load.
    """

    instructions: int
    cycles: int


def count_process(pid: int, run: Callable[[], _T]) -> tuple[Counts, _T]:
    """
    Run *run* and count what every thread of *pid* retired meanwhile.

    Counters open (disabled) on each thread that exists when this is called and are
    enabled only around *run*. They are inherited, so a thread one of them starts
    during the window (a new pool worker, say) is counted through its parent's
    counter, including while it is still running when the window ends.

    :param pid: The process under measurement, e.g. a server's pid.
    :param run: The workload, e.g. a closure sending N requests.
    :returns: ``(counts, result)``.
    """
    fds: list[tuple[int, int]] = []
    try:
        for tid in sorted(_thread_ids(pid)):
            try:
                instructions = _open_counter(tid, _PERF_COUNT_HW_INSTRUCTIONS)
            except OSError:
                if (Path(f"/proc/{pid}/task") / str(tid)).exists():
                    raise  # Not a thread that exited between listing and opening.
                continue
            try:
                fds.append((instructions, _open_counter(tid, _PERF_COUNT_HW_CPU_CYCLES)))
            except OSError:
                os.close(instructions)
                if (Path(f"/proc/{pid}/task") / str(tid)).exists():
                    raise
        for pair in fds:
            for fd in pair:
                fcntl.ioctl(fd, _PERF_EVENT_IOC_ENABLE, 0)
        result = run()
        for pair in fds:
            for fd in pair:
                fcntl.ioctl(fd, _PERF_EVENT_IOC_DISABLE, 0)
        counts = Counts(
            instructions=sum(_read_scaled(instructions) for instructions, _ in fds),
            cycles=sum(_read_scaled(cycles) for _, cycles in fds),
        )
        return counts, result
    finally:
        for pair in fds:
            for fd in pair:
                os.close(fd)
