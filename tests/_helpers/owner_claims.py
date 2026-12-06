"""Owner claims for native bridge and terminal dirs, as their sweeps read them."""

from __future__ import annotations

from pathlib import Path

from omnigent.native import owner_claim


def owner_claim_text(pid: int, *, pid_ns: str | None = None, boot_id: str | None = None) -> str:
    """``owner.pid`` text naming *pid*, in this process's PID namespace and boot by default."""
    lines = [str(pid), f"pid_ns={pid_ns or owner_claim.current_pid_namespace()}"]
    boot = boot_id or owner_claim.current_boot_id()
    if boot:
        lines.append(f"boot={boot}")
    return "\n".join(lines) + "\n"


def claimed_pid(directory: Path) -> int | None:
    """The pid *directory*'s owner claim names, or ``None`` for a legacy or missing one."""
    claim = owner_claim.read_owner_claim(directory)
    return None if claim is None else claim.pid
