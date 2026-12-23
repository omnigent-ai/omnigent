"""Cross-platform child-process spawning and tree teardown.

Historically omnigent terminated child agent processes by killing their POSIX
process group (``os.killpg``), which only works because children are spawned
with ``start_new_session=True`` so ``pid == pgid``. Neither process groups nor
``os.killpg`` exist on Windows, so this module centralizes the portable
equivalents:

* :func:`spawn_kwargs` — the ``Popen``/``create_subprocess_exec`` keyword args
  that put a child in its own group/session (so signals don't leak to the
  parent and the whole tree can be torn down).
* :func:`terminate_tree` / :func:`kill_tree` — recursively stop a process and
  all of its descendants, using the process-group fast path on POSIX and
  :mod:`psutil` walking on every platform.
* :func:`process_alive` — liveness check that doesn't rely on ``os.kill(pid, 0)``.
* :func:`run_isolated` — ``subprocess.run`` built on the above, so a timeout
  kills the child's whole tree instead of only the direct child.

:mod:`psutil` is already a core dependency, so the descendant walk needs no new
package.
"""

from __future__ import annotations

import functools
import logging
import os
import signal
import subprocess
import sys
import time
import weakref
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, Protocol, TypedDict

import psutil  # type: ignore[import-untyped]

from omnigent._platform import IS_LINUX, IS_POSIX

logger = logging.getLogger(__name__)

# glibc allocator defaults for spawned children. glibc creates up to 8*ncpu
# malloc arenas by default; on a many-core host a threaded child (the runner
# uses asyncio.to_thread heavily) multiplies RSS across arenas that never
# return to the OS. Capping arenas and setting a trim threshold bounds that
# growth. Both are read by the C runtime at startup, so the parent must set
# them in the child env before exec.
_DEFAULT_MALLOC_ARENA_MAX = "2"
_DEFAULT_MALLOC_TRIM_THRESHOLD = "134217728"  # 128 MiB


def malloc_tuning_env() -> dict[str, str]:
    """Env vars that bound glibc allocator RSS for a spawned child.

    Arena multiplication is specific to glibc's allocator. macOS libmalloc uses
    per-CPU magazines with madvise-based reclaim and exposes no equivalent knob
    (``MALLOC_ARENA_MAX`` is simply ignored there), so macOS hosts get their
    reduction from the threadpool cap instead — see ``_entry`` — not from here.

    Returns an empty dict off Linux (macOS has no ``mallopt``; Windows and musl
    ignore these), so callers can merge unconditionally without a platform
    branch. Honors operator overrides ``OMNIGENT_RUNNER_MALLOC_ARENA_MAX``
    (default ``"2"``; ``"0"`` disables the cap) and
    ``OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD`` (default 128 MiB).

    :returns: Mapping to merge into a child ``env`` dict, e.g.
        ``{"MALLOC_ARENA_MAX": "2", "MALLOC_TRIM_THRESHOLD_": "134217728"}``.
    """
    if not IS_LINUX:
        return {}
    out: dict[str, str] = {}
    arena_max = os.environ.get(
        "OMNIGENT_RUNNER_MALLOC_ARENA_MAX", _DEFAULT_MALLOC_ARENA_MAX
    ).strip()
    if arena_max and arena_max != "0":
        out["MALLOC_ARENA_MAX"] = arena_max
    trim = os.environ.get(
        "OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD", _DEFAULT_MALLOC_TRIM_THRESHOLD
    ).strip()
    if trim:
        out["MALLOC_TRIM_THRESHOLD_"] = trim
    return out


# Resolved via getattr so this module type-checks and imports on Windows, where
# process groups and SIGKILL do not exist. None on non-POSIX hosts.
_killpg_fn = getattr(os, "killpg", None)
_getpgid_fn = getattr(os, "getpgid", None)
_SIGKILL = getattr(signal, "SIGKILL", signal.SIGTERM)
_CREATE_NEW_PROCESS_GROUP = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
_owned_process_groups: weakref.WeakKeyDictionary[object, int] = weakref.WeakKeyDictionary()
_owned_process_identities: weakref.WeakKeyDictionary[object, dict[int, float]] = (
    weakref.WeakKeyDictionary()
)
_CENSUS_MAX_ITERATIONS = 3
_CENSUS_MAX_SECONDS = 0.05
_RUN_ISOLATED_REAP_TIMEOUT_S = 2.0


class SpawnKwargs(TypedDict, total=False):
    """Platform-specific process-group arguments accepted by subprocess APIs."""

    start_new_session: bool
    creationflags: int


class _ProcessLike(Protocol):
    """The subset of ``subprocess.Popen`` / ``asyncio.subprocess.Process`` used here."""

    @property
    def pid(self) -> int | None:
        pass

    @property
    def returncode(self) -> int | None:
        pass

    def terminate(self) -> None:
        pass

    def kill(self) -> None:
        pass


def spawn_kwargs() -> SpawnKwargs:
    """
    Keyword args that isolate a child process into its own group/session.

    On POSIX returns ``{"start_new_session": True}`` (new session, so the child
    becomes a process-group leader and ``os.killpg(pid, ...)`` reaps the whole
    tree). On Windows returns ``{"creationflags": CREATE_NEW_PROCESS_GROUP}``
    so the child is in its own Ctrl-C group and can be torn down independently
    of the parent console.

    Pass via ``**spawn_kwargs()`` to :class:`subprocess.Popen` or
    :func:`asyncio.create_subprocess_exec`.
    """
    if IS_POSIX:
        return {"start_new_session": True}
    return {"creationflags": _CREATE_NEW_PROCESS_GROUP}


def pipe_supervised_command(
    command: str,
    *args: str,
    discard_stderr: bool = False,
) -> tuple[str, ...]:
    """Retain a POSIX group leader while descendants hold captured output pipes.

    Use with ``spawn_kwargs()`` and captured stdout/stderr. Pass
    ``discard_stderr=True`` when the outer process sets ``stderr=DEVNULL`` so
    background children that inherit stderr cannot keep the supervisor alive
    after stdout reaches EOF. The supervisor inherits stdin, cwd and env, and
    buffers output until EOF, like communicate. Windows retains direct execution
    and its existing tree-cleanup behavior.
    """
    if not IS_POSIX:
        return (command, *args)
    flags = ("--discard-stderr", "--") if discard_stderr else ("--",)
    return (
        sys.executable,
        "-I",
        str(Path(__file__).with_name("_pipe_supervisor.py")),
        *flags,
        command,
        *args,
    )


def remember_process_group(process: _ProcessLike) -> None:
    """Remember the isolated group while its leader is still observable."""
    pid = process.pid
    if not IS_POSIX or pid is None or pid <= 1 or _getpgid_fn is None:
        return
    try:
        pgid = _getpgid_fn(pid)
        if pgid == pid and pgid != _getpgid_fn(0):
            _owned_process_groups[process] = pgid
    except (ProcessLookupError, PermissionError, OSError, TypeError):
        return
    identities = _snapshot_identities(pid)
    if identities:
        with suppress(TypeError):
            _owned_process_identities[process] = identities


def refresh_process_tree(process: _ProcessLike | None) -> None:
    """Add currently observable descendants without adopting a reused root PID."""
    if process is None or process.pid is None or process.returncode is not None:
        return
    pid = process.pid
    remembered = _remember_identities(process, {})
    current = _snapshot_identities(pid)
    expected_root = remembered.get(pid)
    if expected_root is not None and current.get(pid) != expected_root:
        return
    _remember_identities(process, current)


def _owned_process_group(process: _ProcessLike, *, remove: bool = False) -> int | None:
    try:
        if remove:
            return _owned_process_groups.pop(process, None)
        return _owned_process_groups.get(process)
    except TypeError:
        return None


def _killpg(pid: int, sig: int, *, owned_pgid: int | None = None) -> bool:
    """
    POSIX fast path: signal the child's whole process group.

    Refuses to signal our OWN process group. A child spawned without
    ``start_new_session`` never becomes a group leader, so ``getpgid(pid)``
    resolves to the group we *share* with our parent — pytest, the
    harness/runner supervisor, the CI job step. ``killpg`` on that group would
    take down this process and everything around it (observed in CI as a
    job-wide "runner received shutdown signal" cancelling e2e at ~96%). The old
    code passed ``pid`` itself as the pgid, which failed safe for a non-leader
    (no group is numbered ``pid`` → ``ProcessLookupError`` → caller falls back);
    resolving the real group removed that accidental safety. Returning False
    here makes :func:`terminate_tree` / :func:`kill_tree` fall back to the
    psutil per-descendant walk, which signals only the real target subtree.

    :returns: True if the group signal was delivered, False if process groups
        are unavailable (Windows), the lookup failed, or the target group is
        our own.
    """
    if not IS_POSIX or _killpg_fn is None or _getpgid_fn is None:
        return False
    try:
        target_pgid = owned_pgid if owned_pgid is not None else _getpgid_fn(pid)
        # pgid <= 1 is never a real agent group: killpg(1, sig) is kill(-1,
        # sig) - a broadcast to every process this user may signal (it took
        # down the CI runner when a mocked pid coerced to 1) - and 0/negative
        # would re-target our own group.
        if target_pgid <= 1 or target_pgid == _getpgid_fn(0):
            return False
        _killpg_fn(target_pgid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def _walk_descendants(pid: int) -> list[psutil.Process]:
    """Return the process plus all live descendants, innermost-last is not guaranteed."""
    try:
        root = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return []
    procs = [root]
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        descendants = _proc_children_descendants(root)
        if descendants is None:
            descendants = root.children(recursive=True)
        procs.extend(descendants)
    return procs


def _proc_children_descendants(root: psutil.Process) -> list[psutil.Process] | None:
    """Walk ``root``'s subtree through Linux ``/proc/<pid>/task/<tid>/children``.

    ``psutil.Process.children(recursive=True)`` reads every ``/proc/<pid>/stat``
    on the machine, so its cost grows with the machine's process count. The
    kernel's per-thread children lists visit only the subtree. Returns ``None``
    when they can't be used (non-Linux, a kernel without
    ``CONFIG_PROC_CHILDREN``, or a read error) so the caller falls back to
    psutil. Like psutil, a descendant that exits mid-walk is skipped and a
    "child" older than ``root`` (a reused PID) is dropped with its subtree.
    """
    procfs = _proc_children_root()
    if procfs is None:
        return None
    child_pids = _proc_child_pids(procfs, root.pid)
    if child_pids is None:
        return None
    root_create_time = root.create_time()
    found: list[psutil.Process] = []
    seen = {root.pid}
    pending = child_pids
    while pending:
        child_pid = pending.pop()
        if child_pid in seen:
            continue
        seen.add(child_pid)
        try:
            child = psutil.Process(child_pid)
            if child.create_time() < root_create_time:
                continue
        except psutil.NoSuchProcess:
            continue
        grandchildren = _proc_child_pids(procfs, child_pid)
        if grandchildren is None:
            return None
        found.append(child)
        pending.extend(grandchildren)
    return found


@functools.cache
def _proc_children_root() -> str | None:
    """The procfs mount when it has per-thread children lists, else ``None``."""
    if not IS_LINUX:
        return None
    procfs = getattr(psutil, "PROCFS_PATH", "/proc")
    own_pid = os.getpid()
    if not os.path.exists(f"{procfs}/{own_pid}/task/{own_pid}/children"):
        return None
    return procfs


def _proc_child_pids(procfs: str, pid: int) -> list[int] | None:
    """Direct children of every thread of ``pid``: ``[]`` once it has exited.

    ``None`` means a children list could not be read for another reason.
    """
    try:
        thread_ids = os.listdir(f"{procfs}/{pid}/task")
    except (FileNotFoundError, ProcessLookupError):
        return []
    except OSError:
        return None
    child_pids: list[int] = []
    for thread_id in thread_ids:
        try:
            with open(f"{procfs}/{pid}/task/{thread_id}/children", "rb") as children_file:
                child_pids.extend(int(field) for field in children_file.read().split())
        except (FileNotFoundError, ProcessLookupError):
            continue  # The thread exited after it was listed.
        except (OSError, ValueError):
            return None
    return child_pids


def process_age_ms() -> int | None:
    """Milliseconds since this process was created, or ``None`` if unknown.

    On Linux both readings come from the kernel's boot-relative clock, so the
    age is exact to a clock tick. psutil's creation time there is built on a
    whole-second boot timestamp, which can be off by up to a second.
    """
    linux_age = linux_process_age_ms()
    if linux_age is not None:
        return linux_age
    try:
        created_at = psutil.Process().create_time()
    except psutil.Error:
        return None
    return round((time.time() - created_at) * 1000)


def linux_process_age_ms(proc_root: str = "/proc") -> int | None:
    """Process age from ``/proc/uptime`` and ``/proc/self/stat``; ``None`` off Linux.

    :param proc_root: The procfs mount, e.g. ``"/proc"``; tests point it elsewhere.
    """
    try:
        with open(f"{proc_root}/uptime", encoding="ascii") as uptime_file:
            uptime_s = float(uptime_file.read().split()[0])
        with open(f"{proc_root}/self/stat", encoding="ascii") as stat_file:
            # Field 22 (starttime), counted after the parenthesized command name.
            start_ticks = int(stat_file.read().rsplit(")", 1)[1].split()[19])
        ticks_per_s = os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None
    return round((uptime_s - start_ticks / ticks_per_s) * 1000)


def process_create_time(pid: int) -> float | None:
    """Return the OS start time identifying the process at *pid*, or ``None``.

    Pairs with the PID to detect reuse: a recycled PID reports a different
    start time, letting a caller reject a stale PID before acting on it.
    """
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        return _process_start_stamp(psutil.Process(pid))
    return None


def _process_start_stamp(proc: psutil.Process) -> float:
    """Return ``proc``'s creation time on a clock that wall-clock steps can't move.

    Linux ``create_time()`` adds ``/proc/stat`` btime, which shifts when NTP or a
    hypervisor steps the clock; psutil 7 exposes the boot-relative start instead.
    """
    platform_create_time = getattr(getattr(proc, "_proc", None), "create_time", None)
    if callable(platform_create_time):
        with suppress(TypeError):  # psutil < 7 and non-Linux take no monotonic flag
            stamp = platform_create_time(monotonic=True)
            if isinstance(stamp, float):
                return stamp
    return proc.create_time()


def _snapshot_identities(pid: int) -> dict[int, float]:
    """Snapshot a process tree using PID plus creation time identity."""
    identities: dict[int, float] = {}
    for proc in _walk_descendants(pid):
        if proc.pid <= 1 or proc.pid == os.getpid():
            continue
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            identities[proc.pid] = _process_start_stamp(proc)
    return identities


def _remember_identities(
    process: _ProcessLike,
    identities: dict[int, float],
    *,
    remove: bool = False,
) -> dict[int, float]:
    try:
        if remove:
            remembered = _owned_process_identities.pop(process, {})
            remembered.update(identities)
        else:
            remembered = _owned_process_identities.get(process, {})
            remembered.update(identities)
            _owned_process_identities[process] = remembered
        return dict(remembered)
    except TypeError:
        return dict(identities)


def _signal_identities(identities: dict[int, float], *, force: bool) -> None:
    """Signal only PIDs whose current creation time matches the snapshot."""
    for pid, create_time in identities.items():
        if pid <= 1 or pid == os.getpid():
            continue
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) != create_time:
                continue
            if force:
                proc.kill()
            else:
                proc.terminate()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def _identity_in_group(identities: dict[int, float], pgid: int) -> bool:
    """Whether the group still contains at least one identity we observed."""
    if _getpgid_fn is None:
        return False
    for pid, create_time in identities.items():
        try:
            proc = psutil.Process(pid)
            if _process_start_stamp(proc) == create_time and _getpgid_fn(pid) == pgid:
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return False


def _signal_tree_census(
    process: _ProcessLike,
    pid: int,
    *,
    force: bool,
    remove: bool,
    snapshot_root: bool,
) -> dict[int, float]:
    """Signal a bounded union of remembered and currently observable descendants."""
    remembered = _remember_identities(process, {}, remove=False)
    current = _snapshot_identities(pid) if snapshot_root else {}
    expected_root = remembered.get(pid)
    if expected_root is not None and current.get(pid) != expected_root:
        # The direct child was already reaped and its PID was reused. Never
        # adopt the replacement process or its descendants into this tree.
        current = {}
        snapshot_root = False
    identities = _remember_identities(process, current, remove=remove)
    deadline = time.monotonic() + _CENSUS_MAX_SECONDS
    for _ in range(_CENSUS_MAX_ITERATIONS):
        current = _snapshot_identities(pid) if snapshot_root else {}
        if expected_root is not None and current.get(pid) != expected_root:
            current = {}
            snapshot_root = False
        before = len(identities)
        identities.update(current)
        _signal_identities(identities, force=force)
        if len(identities) == before or time.monotonic() >= deadline:
            break
        time.sleep(0.01)
    if not remove:
        _remember_identities(process, identities)
    return identities


def terminate_tree(process: _ProcessLike | None, *, grace: float = 0.0) -> None:
    """
    Gracefully stop ``process`` and all of its descendants.

    Sends ``SIGTERM`` (POSIX) / ``terminate()`` (Windows ``TerminateProcess``)
    to the whole tree. On POSIX the process-group fast path is tried first;
    otherwise (and on Windows) the tree is walked with :mod:`psutil`. Already
    exited processes are no-ops. All "process gone / not permitted" errors are
    swallowed — teardown is best-effort.

    :param process: A ``Popen``/``asyncio`` process handle, or ``None``.
    :param grace: Optional seconds to wait for the tree to exit after signaling.
    """
    if process is None:
        return
    pid = process.pid
    if pid is None:
        with suppress(Exception):
            process.terminate()
        return

    owned_pgid = _owned_process_group(process)
    if process.returncode is not None and owned_pgid is None:
        return
    leader_live = process.returncode is None
    observed = _remember_identities(process, {})
    current = _snapshot_identities(pid) if leader_live else {}
    if observed.get(pid) is not None and current.get(pid) != observed[pid]:
        current = {}
        leader_live = False
    observed = _remember_identities(process, current)
    group_is_owned = owned_pgid is None or _identity_in_group(observed, owned_pgid)
    identities = _signal_tree_census(
        process,
        pid,
        force=False,
        remove=False,
        snapshot_root=leader_live,
    )
    group_signaled = group_is_owned and _killpg(pid, signal.SIGTERM, owned_pgid=owned_pgid)
    if not group_signaled and not identities:
        with suppress(Exception):
            process.terminate()
    if grace:
        _wait_gone(pid, grace)


def kill_tree(process: _ProcessLike | None) -> None:
    """
    Forcibly kill ``process`` and all of its descendants.

    Like :func:`terminate_tree` but with ``SIGKILL`` (POSIX) /
    ``TerminateProcess`` (Windows). Use after a grace period when a graceful
    terminate did not take.

    After the leader exits, unobserved descendants may survive: signaling
    their former group requires a remembered live identity to avoid PID reuse.
    """
    if process is None:
        return
    pid = process.pid
    if pid is None:
        with suppress(Exception):
            process.kill()
        return

    owned_pgid = _owned_process_group(process, remove=True)
    if process.returncode is not None and owned_pgid is None:
        return
    leader_live = process.returncode is None
    observed = _remember_identities(process, {})
    current = _snapshot_identities(pid) if leader_live else {}
    if observed.get(pid) is not None and current.get(pid) != observed[pid]:
        current = {}
        leader_live = False
    observed = _remember_identities(process, current)
    group_is_owned = owned_pgid is None or _identity_in_group(observed, owned_pgid)
    identities = _signal_tree_census(
        process,
        pid,
        force=True,
        remove=True,
        snapshot_root=leader_live,
    )
    group_signaled = group_is_owned and _killpg(pid, _SIGKILL, owned_pgid=owned_pgid)
    if not group_signaled and not identities:
        with suppress(Exception):
            process.kill()


def _kill_surviving_leader(process: subprocess.Popen[Any]) -> None:
    # If the leader outlived group teardown (a denied killpg, or a kill still
    # pending), end it directly so Popen.__exit__'s unbounded wait() can't hang.
    if process.poll() is None:
        with suppress(Exception):
            process.kill()


def run_isolated(
    args: Sequence[str],
    *,
    timeout: float | None = None,
    capture_output: bool = False,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """
    Run ``args`` to completion like :func:`subprocess.run`, tearing down its
    process group and discoverable descendants on timeout.

    ``subprocess.run(timeout=...)`` kills only its direct child, so anything that
    child spawned (an updater, a ``git fetch``) survives the timeout and is
    re-parented to this process or to init. Here the child starts in its own
    session/process group (:func:`spawn_kwargs`) and a timeout runs
    :func:`kill_tree` over it before re-raising :class:`subprocess.TimeoutExpired`.

    :param args: The argv to execute, e.g. ``["claude", "--version"]``.
    :param timeout: Seconds to wait before killing the tree; ``None`` waits forever.
    :param capture_output: Capture stdout and stderr, as in :func:`subprocess.run`.
    :param popen_kwargs: Remaining :class:`subprocess.Popen` keyword arguments
        (``stdin``, ``text``, ``env``, ...).
    :returns: The completed process; a non-zero exit is returned, not raised.
    :raises ValueError: For ``capture_output`` conflicts or kwargs this helper owns.
    :raises subprocess.TimeoutExpired: After the tree has been killed.
    :raises OSError: When the child cannot be started.
    """
    if capture_output:
        if popen_kwargs.get("stdout") is not None or popen_kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        popen_kwargs["stdout"] = subprocess.PIPE
        popen_kwargs["stderr"] = subprocess.PIPE
    isolation = spawn_kwargs()
    conflicts = popen_kwargs.keys() & isolation.keys()
    if conflicts:
        raise ValueError(f"run_isolated manages process isolation; remove {sorted(conflicts)}")
    with subprocess.Popen(args, **popen_kwargs, **isolation) as process:
        try:
            # Inside the try: a Ctrl-C while the group is recorded must still kill the child.
            remember_process_group(process)
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                kill_tree(process)
            finally:
                # Run teardown even if kill_tree raised: reap the leader without
                # blocking on a surviving descendant holding the pipes, then end
                # the leader directly so Popen.__exit__'s wait() cannot hang.
                with suppress(Exception):
                    reaped: tuple[Any, Any] = process.communicate(
                        timeout=_RUN_ISOLATED_REAP_TIMEOUT_S
                    )
                    exc.stdout, exc.stderr = reaped
                _kill_surviving_leader(process)
            raise
        except BaseException:
            try:
                kill_tree(process)
            finally:
                with suppress(Exception):
                    process.communicate(timeout=_RUN_ISOLATED_REAP_TIMEOUT_S)
                _kill_surviving_leader(process)
            raise
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def _wait_gone(pid: int, timeout: float) -> None:
    with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        psutil.Process(pid).wait(timeout=timeout)


def process_alive(pid: int) -> bool:
    """
    Whether ``pid`` names a process that has not exited.

    Cross-platform replacement for the ``os.kill(pid, 0)`` liveness probe (which
    behaves differently on Windows). A process that has exited counts as not
    alive, whether it is a zombie or in Linux's dead state during reaping.

    :param pid: The process id to probe.
    :returns: True if the process exists and has not exited.
    """
    if pid <= 0:
        return False
    try:
        return psutil.Process(pid).status() not in (psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
    except psutil.NoSuchProcess:
        # Includes psutil.ZombieProcess (a NoSuchProcess subclass).
        return False
    except psutil.AccessDenied:
        # Exists but belongs to another user / can't introspect -> alive.
        return True
