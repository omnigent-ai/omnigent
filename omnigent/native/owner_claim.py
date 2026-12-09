"""Qualify process ownership before deleting shared native runtime state."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from omnigent._platform import IS_LINUX

OWNER_PID_FILENAME = "owner.pid"
# The kernel's fixed inode for the initial PID namespace (``PROC_PID_INIT_INO``).
INITIAL_PID_NAMESPACE = "pid:[4026531836]"
_LEGACY_MARKER = re.compile(r"[0-9]+")


@dataclass(frozen=True)
class OwnerClaim:
    """A process identifier qualified by its PID namespace and boot."""

    pid: int
    pid_ns: str
    boot_id: str | None


def current_pid_namespace() -> str | None:
    """Return a namespace identity, or None when Linux cannot identify it."""
    if not IS_LINUX:
        return "none"
    try:
        return os.readlink("/proc/self/ns/pid")
    except OSError:
        return None


def current_boot_id() -> str | None:
    """Return the kernel boot identity when available."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def write_owner_claim(directory: Path, *, filename: str = OWNER_PID_FILENAME) -> None:
    """Record the current owner; older integer-only readers skip this format."""
    lines = [str(os.getpid()), f"pid_ns={current_pid_namespace() or ''}"]
    boot_id = current_boot_id()
    if boot_id is not None:
        lines.append(f"boot={boot_id}")
    (directory / filename).write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_owner_claim(directory: Path, *, filename: str = OWNER_PID_FILENAME) -> OwnerClaim | None:
    """Read qualified ownership, conservatively skipping unknown or legacy claims."""
    try:
        raw = (directory / filename).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        pid = int(lines[0])
    except ValueError:
        return None
    fields = dict(line.split("=", 1) for line in lines[1:] if "=" in line)
    pid_ns = fields.get("pid_ns")
    if pid <= 0 or not pid_ns:
        return None
    return OwnerClaim(pid=pid, pid_ns=pid_ns, boot_id=fields.get("boot") or None)


def owner_is_gone(claim: OwnerClaim, *, process_alive: Callable[[int], bool]) -> bool:
    """Require a dead process in the same boot and known namespace."""
    boot_id = current_boot_id()
    # Different boot IDs can belong to live kernels sharing a filesystem.
    if claim.boot_id != boot_id or (IS_LINUX and boot_id is None):
        return False
    pid_ns = current_pid_namespace()
    if pid_ns is None or claim.pid_ns != pid_ns:
        return False
    return not process_alive(claim.pid)


def read_legacy_owner_pid(directory: Path, *, filename: str = OWNER_PID_FILENAME) -> int | None:
    """The bare PID an older version wrote as its marker; ``None`` for anything else."""
    try:
        raw = (directory / filename).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if not _LEGACY_MARKER.fullmatch(raw):
        return None
    try:
        pid = int(raw)
    except ValueError:
        return None
    return pid if pid > 0 else None


def nested_namespace_pids(proc: Path = Path("/proc")) -> frozenset[int] | None:
    """PID numbers that live processes hold inside nested PID namespaces.

    Read from each process's ``NSpid`` line, which lists its PID at every namespace
    level from this one down. Incomplete visibility returns ``None``: an unseen
    process could hold the PID we are looking for.
    """
    pids: set[int] = set()
    listed = False
    for status in proc.glob("[0-9]*/status"):
        try:
            text = status.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
        for line in text.splitlines():
            if line.startswith("NSpid:"):
                listed = True
                pids.update(int(f) for f in line.split()[2:] if _LEGACY_MARKER.fullmatch(f))
                break
        else:
            return None
    return frozenset(pids) if listed else None


def legacy_owner_is_gone(
    pid: int,
    *,
    process_alive: Callable[[int], bool],
    nested_pids: Callable[[], frozenset[int] | None],
) -> bool:
    """Whether an older version's bare-PID owner is provably gone.

    Hosts and runners wrote bare PIDs from the host's own namespace, so only a sweep
    there can check one: the initial PID namespace on Linux, or anywhere without PID
    namespaces. The PID is also kept while a process in a nested namespace holds that
    number, in case the marker came from a runner inside a sandbox.
    """
    pid_ns = current_pid_namespace()
    if pid_ns == "none":
        return not process_alive(pid)
    if pid_ns != INITIAL_PID_NAMESPACE or process_alive(pid):
        return False
    nested = nested_pids()
    return nested is not None and pid not in nested
