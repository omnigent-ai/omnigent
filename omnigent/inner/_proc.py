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

import logging
import os
import signal
import subprocess
import sys
import time
import weakref
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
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
_process_tree_owners: weakref.WeakKeyDictionary[object, ProcessTreeOwner] = (
    weakref.WeakKeyDictionary()
)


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


@dataclass(frozen=True)
class ProcessTreeSnapshot:
    """A read-only observation, not proof that an entire process tree is gone."""

    pid: int
    root_birth: float | None
    identities: tuple[tuple[int, float], ...]
    root_unchanged: bool
    complete: bool


@dataclass(eq=False)
class ProcessTreeOwner:
    """One lifecycle generation; the registry must not retain its process handle."""

    pid: int | None
    root_birth: float | None
    pgid: int | None
    identities: dict[int, float] = field(default_factory=dict)
    closing: bool = False
    closed: bool = False
    tracked: bool = False
    census_complete: bool = False
    lifecycle_owned: bool = False
    identity_seeded: bool = False


def process_tree_owner_current(
    process: _ProcessLike, owner: ProcessTreeOwner, *, allow_untracked: bool = False
) -> bool:
    """Reject a late observation or cleanup for an invalidated generation."""
    if owner.closed or process.pid != owner.pid:
        return False
    if not owner.tracked:
        return allow_untracked
    with suppress(TypeError):
        return _process_tree_owners.get(process) is owner
    return False


def claim_process_tree(process: _ProcessLike, *, lifecycle: bool = False) -> ProcessTreeOwner:
    """Claim without process-table reads; active lifecycles cannot be replaced."""
    pid = process.pid
    with suppress(TypeError):
        previous = _process_tree_owners.get(process)
        if previous is not None and not previous.closed:
            if previous.pid != pid:
                raise RuntimeError("An owned subprocess handle changed PID")
            if lifecycle and previous.lifecycle_owned:
                raise RuntimeError("Subprocess lifecycle is already owned")
            previous.lifecycle_owned |= lifecycle
            return previous
    identities = _remember_identities(process, {})
    root_birth = identities.get(pid) if pid is not None else None
    pgid = _owned_process_group(process)
    valid_pid = pid is None or (pid > 1 and pid != os.getpid())
    owner = ProcessTreeOwner(
        pid, root_birth, pgid, identities, closed=not valid_pid, lifecycle_owned=lifecycle
    )
    if not owner.closed:
        with suppress(TypeError):
            _process_tree_owners[process] = owner
            owner.tracked = True
    return owner


def seed_process_tree(process: _ProcessLike, owner: ProcessTreeOwner) -> None:
    """Seed original birth/group on the loop before the first census await."""
    if not process_tree_owner_current(process, owner, allow_untracked=True):
        return
    if owner.identity_seeded:
        return
    # A failed initial read must not adopt an unknown root after a later await.
    owner.identity_seeded = True
    pid = owner.pid
    if pid is not None and process.returncode is None:
        if owner.root_birth is None:
            owner.root_birth = process_create_time(pid)
        if owner.root_birth is not None:
            owner.identities[pid] = owner.root_birth
        if owner.pgid is None and IS_POSIX and _getpgid_fn is not None:
            with suppress(ProcessLookupError, PermissionError, OSError, TypeError):
                candidate = _getpgid_fn(pid)
                if candidate == pid and candidate > 1 and candidate != _getpgid_fn(0):
                    owner.pgid = candidate
    with suppress(TypeError):
        if owner.pgid is not None:
            _owned_process_groups[process] = owner.pgid
        if owner.identities and not owner.closing:
            _remember_identities(process, owner.identities)


def begin_process_tree(process: _ProcessLike) -> ProcessTreeOwner:
    """Reuse active ownership and seed identity before any census await."""
    owner = claim_process_tree(process)
    seed_process_tree(process, owner)
    return owner


def apply_process_tree_snapshot(
    process: _ProcessLike,
    owner: ProcessTreeOwner,
    snapshot: ProcessTreeSnapshot,
    *,
    allow_root_adoption: bool = False,
    allow_untracked: bool = False,
) -> bool:
    """Merge only observations of this generation's original root identity."""
    if (
        not process_tree_owner_current(process, owner, allow_untracked=allow_untracked)
        or snapshot.pid != owner.pid
    ):
        return False
    if (
        owner.root_birth is None
        and allow_root_adoption
        and not owner.lifecycle_owned
        and snapshot.root_unchanged
    ):
        owner.root_birth = snapshot.root_birth
    if (
        owner.root_birth is None
        or snapshot.root_birth != owner.root_birth
        or not snapshot.root_unchanged
        or process_create_time(snapshot.pid) not in (None, owner.root_birth)
    ):
        owner.census_complete = False
        return False
    owner.identities.update(snapshot.identities)
    owner.census_complete = snapshot.complete
    if not owner.closing:
        _remember_identities(process, owner.identities)
    return True


def finish_process_tree(
    process: _ProcessLike, owner: ProcessTreeOwner, *, release_lifecycle: bool = False
) -> None:
    """Disown only this generation after all observation and teardown have joined."""
    if owner.lifecycle_owned and not release_lifecycle:
        return
    with suppress(TypeError):
        if _process_tree_owners.get(process) is owner:
            _process_tree_owners.pop(process, None)
            _owned_process_groups.pop(process, None)
            _owned_process_identities.pop(process, None)
    owner.lifecycle_owned = False
    owner.closed = True


def process_handle_identity_current(process: _ProcessLike, owner: ProcessTreeOwner) -> bool:
    """Reject detected reuse without granting unknown births tree authority."""
    if not owner.lifecycle_owned or owner.closed or process.pid != owner.pid:
        return False
    if owner.pid is None:
        return True
    current_birth = process_create_time(owner.pid)
    return owner.root_birth is None or current_birth in (None, owner.root_birth)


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


def pipe_supervised_command(command: str, *args: str) -> tuple[str, ...]:
    """Retain a POSIX group leader while descendants hold captured output pipes.

    Use with ``spawn_kwargs()`` and captured stdout/stderr. The supervisor
    inherits stdin, cwd and env, and buffers output until EOF, like communicate.
    Windows retains direct execution and its existing tree-cleanup behavior.
    """
    if not IS_POSIX:
        return (command, *args)
    return (
        sys.executable,
        "-I",
        str(Path(__file__).with_name("_pipe_supervisor.py")),
        command,
        *args,
    )


def remember_process_group(process: _ProcessLike) -> None:
    """Remember the isolated group while its leader is still observable."""
    pid = process.pid
    if not IS_POSIX or pid is None or pid <= 1 or _getpgid_fn is None:
        return
    owner = begin_process_tree(process)
    if owner.closed or owner.pid is None:
        return
    apply_process_tree_snapshot(
        process,
        owner,
        capture_process_tree(owner.pid, owner.root_birth),
        allow_root_adoption=True,
        allow_untracked=True,
    )


def refresh_process_tree(process: _ProcessLike | None) -> None:
    """Add currently observable descendants without adopting a reused root PID."""
    if process is None or process.pid is None or process.returncode is not None:
        return
    owner = begin_process_tree(process)
    apply_process_tree_snapshot(
        process,
        owner,
        capture_process_tree(process.pid, owner.root_birth),
        allow_root_adoption=True,
        allow_untracked=True,
    )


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
    processes, _complete = _read_process_tree(pid)
    return processes


def _read_process_tree(pid: int) -> tuple[list[psutil.Process], bool]:
    """Read the process table without changing ownership or sending signals."""
    try:
        root = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return [], False
    procs = [root]
    try:
        procs.extend(root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return procs, False
    return procs, True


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
    snapshot = capture_process_tree(pid)
    return dict(snapshot.identities) if snapshot.root_unchanged else {}


def capture_process_tree(
    pid: int, expected_root: float | None = None, *, deadline: float | None = None
) -> ProcessTreeSnapshot:
    """Return immutable census data; safe to run in an observation-only worker."""
    root_birth = process_create_time(pid)
    if (
        pid <= 1
        or pid == os.getpid()
        or root_birth is None
        or (expected_root is not None and root_birth != expected_root)
    ):
        return ProcessTreeSnapshot(pid, root_birth, (), False, False)
    processes, complete = _read_process_tree(pid)
    identities: dict[int, float] = {}
    for proc in processes:
        if proc.pid <= 1 or proc.pid == os.getpid():
            continue
        try:
            identities[proc.pid] = _process_start_stamp(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            complete = False
    root_unchanged = identities.get(pid) == root_birth and process_create_time(pid) == root_birth
    if deadline is not None and time.monotonic() >= deadline:
        complete = False
    return ProcessTreeSnapshot(
        pid, root_birth, tuple(identities.items()), root_unchanged, complete and root_unchanged
    )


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


def signal_process_tree_group(
    process: _ProcessLike,
    owner: ProcessTreeOwner,
    *,
    force: bool,
    allow_untracked: bool = False,
    identities: Sequence[tuple[int, float]] | None = None,
) -> int | None:
    """Signal an observed live group before individually checking known PIDs."""
    if not process_tree_owner_current(process, owner, allow_untracked=allow_untracked):
        return None
    pid = owner.pid
    if pid is None or not IS_POSIX or _getpgid_fn is None:
        return None
    pgid = owner.pgid
    if pgid is None and owner.root_birth is not None:
        if process_create_time(pid) == owner.root_birth:
            with suppress(ProcessLookupError, PermissionError, OSError):
                pgid = _getpgid_fn(pid)
    candidates = (
        owner.identities
        if identities is None
        else {pid: birth for pid, birth in identities if owner.identities.get(pid) == birth}
    )
    if pgid is None or not _identity_in_group(candidates, pgid):
        return None
    # No await separates the fresh live-identity check from the group signal.
    if _killpg(pid, _SIGKILL if force else signal.SIGTERM, owned_pgid=pgid):
        return pgid
    return None


def signal_process_tree_identities(
    process: _ProcessLike,
    owner: ProcessTreeOwner,
    identities: Sequence[tuple[int, float]],
    *,
    force: bool,
    allow_untracked: bool = False,
) -> None:
    """Apply one loop-owned batch with adjacent PID-birth checks and signals."""
    if process_tree_owner_current(process, owner, allow_untracked=allow_untracked):
        _signal_identities(
            {pid: birth for pid, birth in identities if owner.identities.get(pid) == birth},
            force=force,
        )


def signal_process_tree_fallback(
    process: _ProcessLike,
    owner: ProcessTreeOwner,
    *,
    force: bool,
    allow_untracked: bool = False,
    allow_unknown_root: bool = False,
) -> None:
    """Retain direct-handle fallback without acting on a replaced root PID."""
    if not process_tree_owner_current(process, owner, allow_untracked=allow_untracked):
        return
    if owner.pid is not None:
        if process.returncode is not None:
            return
        if owner.root_birth is None:
            if not allow_unknown_root:
                return
        elif process_create_time(owner.pid) != owner.root_birth:
            return
    with suppress(Exception):
        if force:
            process.kill()
        else:
            process.terminate()


def _signal_tree_census(
    process: _ProcessLike,
    pid: int,
    *,
    force: bool,
    remove: bool,
    snapshot_root: bool,
) -> dict[int, float]:
    """Signal a bounded union of remembered and currently observable descendants."""
    deadline = time.monotonic() + _CENSUS_MAX_SECONDS
    owner = begin_process_tree(process)
    owner.closing |= remove
    try:
        for iteration in range(_CENSUS_MAX_ITERATIONS):
            if iteration and time.monotonic() >= deadline:
                break
            before = len(owner.identities)
            if snapshot_root:
                apply_process_tree_snapshot(
                    process,
                    owner,
                    capture_process_tree(pid, owner.root_birth, deadline=deadline),
                    allow_root_adoption=True,
                    allow_untracked=True,
                )
            group = signal_process_tree_group(process, owner, force=force, allow_untracked=True)
            signal_process_tree_identities(
                process,
                owner,
                tuple(owner.identities.items()),
                force=force,
                allow_untracked=True,
            )
            if group is None and not owner.identities:
                signal_process_tree_fallback(
                    process,
                    owner,
                    force=force,
                    allow_untracked=True,
                    allow_unknown_root=True,
                )
            if len(owner.identities) == before or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        return dict(owner.identities)
    finally:
        if remove:
            finish_process_tree(process, owner)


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
    _signal_tree_census(
        process,
        pid,
        force=False,
        remove=False,
        snapshot_root=process.returncode is None,
    )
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

    owned_pgid = _owned_process_group(process)
    if process.returncode is not None and owned_pgid is None:
        return
    _signal_tree_census(
        process,
        pid,
        force=True,
        remove=True,
        snapshot_root=process.returncode is None,
    )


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
        remember_process_group(process)
        try:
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
