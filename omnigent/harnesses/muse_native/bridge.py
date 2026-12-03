"""Bridge state and tmux prompt injection for the ``muse-native`` TUI harness.

Each ``muse-native`` session stores its runner-owned tmux coordinates under
``~/.omnigent/muse-native/<session_id>/tmux.json`` so
:class:`omnigent.inner.muse_native_executor.MuseNativeExecutor` (a separate
process) can inject web-UI prompts and interrupts into the live ``muse`` TUI
pane.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from omnigent.native.native_bridge_common import (
    bridge_dir_preparation_lock,
    native_bridge_data_dir,
    prune_orphaned_dirs,
    write_owner_pid_marker,
)

logger = logging.getLogger(__name__)

BRIDGE_DIR_ENV_VAR = "MUSE_NATIVE_BRIDGE_DIR"
_TMUX_FILENAME = "tmux.json"
_BRIDGE_ROOT_NAME = "muse-native"
_TMUX_TIMEOUT_S = 10.0
_INJECT_POLL_INTERVAL_S = 0.2
_PASTE_COMMIT_TIMEOUT_S = 3.0
_PASTE_SETTLE_S = 0.1
_SUBMIT_VERIFY_TIMEOUT_S = 5.0
_ENTER_RETRY_INTERVAL_S = 0.35


@dataclass(frozen=True)
class MuseTmuxTarget:
    """Persisted tmux coordinates for one runner-owned Muse TUI pane."""

    socket: Path
    target: str


def bridge_root() -> Path:
    """Return the root directory holding per-session muse-native bridge dirs."""
    return native_bridge_data_dir() / _BRIDGE_ROOT_NAME


def bridge_dir_for_session_id(session_id: str) -> Path:
    """Return the per-session bridge directory for *session_id*."""
    return bridge_root() / session_id


def prepare_bridge_dir(session_id: str) -> Path:
    """Create and mark the per-session bridge directory for *session_id*."""
    bridge_dir = bridge_dir_for_session_id(session_id)
    with bridge_dir_preparation_lock(bridge_dir):
        bridge_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_owner_pid_marker(bridge_dir)
    return bridge_dir


def prune_orphaned_bridge_dirs() -> int:
    """Reap orphaned muse-native bridge dirs whose owning runner exited."""
    return prune_orphaned_dirs(bridge_root())


def tmux_target_path(bridge_dir: Path) -> Path:
    """Return the path to the persisted tmux target file under *bridge_dir*."""
    return Path(bridge_dir) / _TMUX_FILENAME


def write_tmux_target(bridge_dir: Path, *, socket: Path | str, target: str) -> None:
    """Persist the runner-owned tmux socket and pane target atomically."""
    path = tmux_target_path(bridge_dir)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"socket": str(socket), "target": target}),
        encoding="utf-8",
    )
    tmp.replace(path)
    write_owner_pid_marker(Path(bridge_dir))


def read_tmux_target(bridge_dir: Path) -> MuseTmuxTarget | None:
    """Load persisted tmux coordinates, returning ``None`` when absent or invalid."""
    try:
        raw = json.loads(tmux_target_path(bridge_dir).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    socket = raw.get("socket")
    target = raw.get("target")
    if not isinstance(socket, str) or not socket or not isinstance(target, str) or not target:
        return None
    return MuseTmuxTarget(socket=Path(socket), target=target)


def build_muse_native_spawn_env(
    session_id: str,
    *,
    provider: str | None = None,
    model: str | None = None,
) -> dict[str, str]:
    """Build the ``MUSE_NATIVE_*`` env read by :class:`MuseNativeExecutor`."""
    del provider, model
    return {BRIDGE_DIR_ENV_VAR: str(bridge_dir_for_session_id(session_id))}


def native_input_ready(session_id: str, instance: object) -> bool:
    """Provider ``input_ready_probe``: the tmux pane is advertised and reachable."""
    del instance
    coords = read_tmux_target(bridge_dir_for_session_id(session_id))
    return coords is not None and coords.socket.exists()


def _tmux_base_cmd(coords: MuseTmuxTarget) -> list[str]:
    return ["tmux", "-S", str(coords.socket), "-f", os.devnull]


def _run_tmux(
    coords: MuseTmuxTarget,
    *args: str,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env.pop("TMUX", None)
    return subprocess.run(
        [*_tmux_base_cmd(coords), *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=_TMUX_TIMEOUT_S,
        env=env,
        check=False,
    )


def _capture_pane(coords: MuseTmuxTarget) -> str:
    """Return the visible pane text, or an empty string when capture fails."""
    result = _run_tmux(coords, "capture-pane", "-p", "-t", coords.target)
    if result.returncode != 0:
        return ""
    return result.stdout


def _submit_needle(content: str) -> str:
    """Return a short tail-line marker used to recognize the composed draft."""
    for line in reversed(content.splitlines()):
        stripped = line.strip()
        if len(stripped) >= 2:
            return stripped[:20]
    stripped = content.strip()
    return stripped[:20] if len(stripped) >= 2 else ""


def _is_horizontal_rule(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 10 and set(stripped) == {"─"}


def _composer_has_needle(pane: str, needle: str) -> bool:
    """Return whether *needle* is inside Muse's bottom composer, not transcript output."""
    if not needle:
        return False
    lines = pane.splitlines()
    rules = [index for index, line in enumerate(lines) if _is_horizontal_rule(line)]
    if len(rules) < 2:
        return False
    composer = lines[rules[-2] + 1 : rules[-1]]
    return any(needle in line for line in composer)


def _await_draft_commit(coords: MuseTmuxTarget, needle: str) -> str:
    """Wait until the pasted draft is visible in the composer."""
    deadline = time.monotonic() + _PASTE_COMMIT_TIMEOUT_S
    pane = _capture_pane(coords)
    while needle and not _composer_has_needle(pane, needle) and time.monotonic() < deadline:
        time.sleep(_INJECT_POLL_INTERVAL_S)
        pane = _capture_pane(coords)
    return pane


def _send_enter(coords: MuseTmuxTarget) -> None:
    submitted = _run_tmux(coords, "send-keys", "-t", coords.target, "Enter")
    if submitted.returncode != 0:
        raise RuntimeError(f"tmux send-keys Enter failed: {submitted.stderr.strip()}")


def _verify_submit(coords: MuseTmuxTarget, needle: str) -> None:
    """Re-send Enter while the verified draft remains in the composer."""
    if not needle:
        return
    deadline = time.monotonic() + _SUBMIT_VERIFY_TIMEOUT_S
    while time.monotonic() < deadline:
        time.sleep(_INJECT_POLL_INTERVAL_S)
        if not _composer_has_needle(_capture_pane(coords), needle):
            return
        time.sleep(_ENTER_RETRY_INTERVAL_S)
        if not _composer_has_needle(_capture_pane(coords), needle):
            return
        _send_enter(coords)
    raise RuntimeError(
        "Muse did not accept the submitted message (the draft is still in the composer)"
    )


def inject_user_message(
    bridge_dir: Path,
    *,
    content: str,
    timeout_s: float = 30.0,
) -> None:
    """Inject *content* into the running Muse TUI pane via bracketed paste + verified Enter."""
    deadline = time.monotonic() + timeout_s
    coords = read_tmux_target(bridge_dir)
    while (coords is None or not coords.socket.exists()) and time.monotonic() < deadline:
        time.sleep(_INJECT_POLL_INTERVAL_S)
        coords = read_tmux_target(bridge_dir)
    if coords is None or not coords.socket.exists():
        raise RuntimeError("Muse native terminal is not ready (missing tmux target)")

    buffer_name = f"omnigent-muse-{os.getpid()}-{time.monotonic_ns()}"
    loaded = _run_tmux(coords, "load-buffer", "-b", buffer_name, "-", input_text=content)
    if loaded.returncode != 0:
        raise RuntimeError(f"tmux load-buffer failed: {loaded.stderr.strip()}")
    try:
        pasted = _run_tmux(
            coords,
            "paste-buffer",
            "-d",
            "-p",
            "-b",
            buffer_name,
            "-t",
            coords.target,
        )
        if pasted.returncode != 0:
            raise RuntimeError(f"tmux paste-buffer failed: {pasted.stderr.strip()}")
    except Exception:
        _run_tmux(coords, "delete-buffer", "-b", buffer_name)
        raise

    needle = _submit_needle(content)
    pane = _await_draft_commit(coords, needle)
    draft_seen = bool(needle) and _composer_has_needle(pane, needle)
    time.sleep(_PASTE_SETTLE_S)
    _send_enter(coords)
    if draft_seen:
        _verify_submit(coords, needle)


def inject_interrupt(bridge_dir: Path) -> None:
    """Send Escape to the running Muse TUI pane to cancel the active turn."""
    coords = read_tmux_target(bridge_dir)
    if coords is None or not coords.socket.exists():
        raise RuntimeError("Muse native terminal is not ready (missing tmux target)")
    result = _run_tmux(coords, "send-keys", "-t", coords.target, "Escape")
    if result.returncode != 0:
        raise RuntimeError(f"tmux send-keys Escape failed: {result.stderr.strip()}")


__all__ = [
    "BRIDGE_DIR_ENV_VAR",
    "MuseTmuxTarget",
    "bridge_dir_for_session_id",
    "bridge_root",
    "build_muse_native_spawn_env",
    "inject_interrupt",
    "inject_user_message",
    "native_input_ready",
    "prepare_bridge_dir",
    "prune_orphaned_bridge_dirs",
    "read_tmux_target",
    "tmux_target_path",
    "write_tmux_target",
]
