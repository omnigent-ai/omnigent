"""
Process CPU accounting for E2E CPU-budget tests, read from ``/proc`` (Linux).

A budget test drives a real server and asserts the CPU one operation costs: the
``utime + stime`` of every thread of the server process, of children it reaped and of
its live descendants, net of what it burns while idle over the same wall time.

CPU time depends on the machine. Core speed, cache sharing with SMT siblings, and a
memory-bound share such as cyclic GC traversing the heap all move it, so a budget
calibrated on one host does not transfer to shared CI runners. Budget assertions
therefore run only when ``OMNIGENT_CPU_BUDGETS=1`` (mark them with
:data:`requires_cpu_budgets`); the same tests' correctness assertions always run.
Budgets are constants, identical on every branch.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TypeVar

import pytest

CPU_BUDGETS_ENV = "OMNIGENT_CPU_BUDGETS"

_CLOCK_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
_T = TypeVar("_T")


def cpu_budgets_enabled() -> bool:
    """Whether CPU-budget assertions run: ``OMNIGENT_CPU_BUDGETS`` is exactly ``"1"``."""
    return os.environ.get(CPU_BUDGETS_ENV) == "1"


requires_cpu_budgets = pytest.mark.skipif(
    not cpu_budgets_enabled(),
    reason=f"CPU budgets run in the CPU lane ({CPU_BUDGETS_ENV}=1)",
)


def _stat_fields(stat_path: Path) -> list[str]:
    """Fields of a ``/proc/.../stat`` line after the command name (which may hold spaces)."""
    stat = stat_path.read_text()
    return stat[stat.rindex(")") + 2 :].split()


def server_pid(db_path: Path) -> int:
    """
    The pid of the ``omnigent server`` process serving the SQLite database at *db_path*.

    For servers started by a helper that only yields their URL, such as
    :func:`tests._helpers.live_server.isolated_local_server`.

    :param db_path: The server's database file, e.g. ``tmp_path / "chat.db"``.
    :returns: The process id.
    :raises AssertionError: If no single server process matches.
    """
    wanted = (b"server", f"sqlite:///{db_path}".encode())
    matches = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            argv = (entry / "cmdline").read_bytes().split(b"\0")
        except OSError:
            continue
        if all(argument in argv for argument in wanted):
            matches.append(int(entry.name))
    assert len(matches) == 1, f"expected one server process for {db_path}, found {matches}"
    return matches[0]


def process_tree_cpu_s(pid: int) -> float:
    """
    CPU seconds of *pid*'s threads, the children it reaped and its live descendants.

    :param pid: The root process, e.g. a server's pid.
    :returns: Cumulative user plus system CPU seconds.
    """
    fields = _stat_fields(Path(f"/proc/{pid}/stat"))
    ticks = sum(int(value) for value in fields[11:15])  # utime, stime, cutime, cstime
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                parent = int(_stat_fields(entry / "stat")[1])
            except (OSError, ValueError, IndexError):
                continue
            children.setdefault(parent, []).append(int(entry.name))
    pending = list(children.get(pid, []))
    while pending:
        child = pending.pop()
        try:
            ticks += sum(int(value) for value in _stat_fields(Path(f"/proc/{child}/stat"))[11:13])
        except OSError:
            continue
        pending.extend(children.get(child, []))
    return ticks / _CLOCK_TICKS


def main_thread_cpu_s(pid: int) -> float:
    """CPU seconds of *pid*'s main thread, e.g. a Python server's event-loop thread."""
    fields = _stat_fields(Path(f"/proc/{pid}/task/{pid}/stat"))
    return (int(fields[11]) + int(fields[12])) / _CLOCK_TICKS


def idle_cpu_rate(pid: int, window_s: float = 2.0) -> float:
    """
    CPU seconds per wall second *pid*'s tree spends while the test sends it nothing.

    :param pid: The root process.
    :param window_s: How long to sample.
    :returns: Cores used while idle, e.g. ``0.004``.
    """
    cpu, started = process_tree_cpu_s(pid), time.monotonic()
    time.sleep(window_s)
    return (process_tree_cpu_s(pid) - cpu) / (time.monotonic() - started)


@dataclass(frozen=True)
class CpuWindow:
    """What *pid* spent while one measured callable ran.

    :param cpu_s: Process-tree CPU seconds, net of the idle rate over the window.
    :param main_thread_cpu_s: The main thread's CPU seconds (not net of idle).
    :param wall_s: Wall seconds the callable took.
    """

    cpu_s: float
    main_thread_cpu_s: float
    wall_s: float


def measure_cpu(
    pid: int, run: Callable[[], _T], *, idle_rate: float = 0.0
) -> tuple[CpuWindow, _T]:
    """
    Run *run* and return the CPU *pid*'s tree spent meanwhile, with *run*'s result.

    :param pid: The process under measurement, e.g. a server's pid.
    :param run: The workload, e.g. a closure sending N requests.
    :param idle_rate: Cores the tree uses while idle (:func:`idle_cpu_rate`),
        subtracted over the window's wall time.
    :returns: ``(window, result)``.
    """
    cpu, main, started = process_tree_cpu_s(pid), main_thread_cpu_s(pid), time.monotonic()
    result = run()
    wall = time.monotonic() - started
    window = CpuWindow(
        cpu_s=process_tree_cpu_s(pid) - cpu - idle_rate * wall,
        main_thread_cpu_s=main_thread_cpu_s(pid) - main,
        wall_s=wall,
    )
    return window, result
