"""Shared owner-pid marker + orphan prune for native-harness bridge dirs.

Each native coding-agent harness (claude / codex / antigravity / opencode /
pi) keeps a per-session bridge directory under its own bridge root holding the
``bridge.json`` token, MCP/policy config, and hook state. Some harnesses also
co-locate persistent resume state there. When a launcher crashes or a session
is abandoned, disposable bridge material must be reclaimed without deleting
state the native runtime needs to resume.

Every bridge dir carries an ``owner.pid`` claim naming the process that
prepared it, its PID namespace and the boot (:mod:`omnigent.native.owner_claim`).
The claim is refreshed on every turn's bridge prep. The sweep considers dirs
whose owner is provably dead in the sweeper's own namespace and boot, so a
sweep from a sandbox with its own PID namespace, where every host process
looks gone, leaves them alone. Harnesses may apply an additional retention
policy, which also decides whether an unmarked dir is reclaimable.

This module factors the marker write and the per-root sweep so all five
harnesses share one implementation (the per-harness modules only supply their
own bridge root), plus a dynamic cross-harness reaper for host maintenance or
standalone runner startup. It mirrors the terminal orphan sweep
(``inner/terminal.py:reap_orphaned_terminals``) and reuses that module's
canonical process-liveness predicate.
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import json
import logging
import os
import shutil
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from omnigent.native import owner_claim
from omnigent.process_logging import data_dir

_logger = logging.getLogger(__name__)

OWNER_PID_FILENAME = "owner.pid"
_LOCK_DIR_NAME = ".locks"


def native_bridge_data_dir() -> Path:
    """
    Return the configured data dir as an absolute path for native bridge roots.

    Native harness children run in the session's workspace, not the host's
    launch directory, so a relative ``OMNIGENT_DATA_DIR`` must be anchored in
    the originating process before bridge paths or the relay's pinned data dir
    cross that boundary. Like the relay's bridge-dir validation, this only
    normalizes syntactically and never follows symlinks.

    :returns: Absolute data dir, e.g. ``Path("/home/me/.omnigent")``.
    """
    return Path(os.path.abspath(os.fspath(data_dir())))


def _bridge_dir_lock(bridge_dir: Path) -> FileLock:
    """Return the stable cross-process lock for one bridge directory."""
    lock_dir = bridge_dir.parent / _LOCK_DIR_NAME
    lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return FileLock(str(lock_dir / f"{bridge_dir.name}.lock"), mode=0o600)


@contextmanager
def bridge_dir_preparation_lock(bridge_dir: Path) -> Iterator[None]:
    """Prevent orphan cleanup while a runner prepares a bridge directory."""
    with _bridge_dir_lock(bridge_dir):
        yield


@contextmanager
def _try_bridge_dir_cleanup_lock(bridge_dir: Path) -> Iterator[bool]:
    """Try to exclude bridge preparation without ever blocking cleanup."""
    lock = _bridge_dir_lock(bridge_dir)
    try:
        lock.acquire(timeout=0)
    except FileLockTimeout:
        yield False
        return
    try:
        yield True
    finally:
        lock.release()


def write_owner_pid_marker(bridge_dir: Path) -> None:
    """
    Record the current process as the owner of *bridge_dir*.

    Written on every bridge prep so the claim always names the live
    runner, with its PID namespace and boot; :func:`prune_orphaned_dirs`
    reaps only dirs whose owner is provably dead where the sweep runs.
    Older sweeps read only an integer and skip this format. Best-effort:
    a failed write (e.g. the dir vanished mid-crash) never raises.

    :param bridge_dir: Per-session bridge directory to mark.
    """
    with contextlib.suppress(OSError):
        owner_claim.write_owner_claim(bridge_dir, filename=OWNER_PID_FILENAME)


def read_bridge_session_id(bridge_dir: Path) -> str | None:
    """Read session identity from config or state, preserving Claude's active owner."""
    for record, keys in (
        ("bridge.json", ("active_session_id", "conversation_id")),
        ("state.json", ("session_id",)),
    ):
        try:
            payload = json.loads((bridge_dir / record).read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict):
            continue
        session_id = next(
            (payload[key] for key in keys if isinstance(payload.get(key), str) and payload[key]),
            None,
        )
        if session_id is not None:
            return session_id
    return None


def bridge_serves_session(
    bridge_dir: Path,
    session_id: str,
    *,
    record: str,
    session_keys: Sequence[str] = ("session_id",),
    own_dirs: Collection[Path],
) -> bool:
    """Whether *bridge_dir*'s own record names *session_id*, so removing it harms no other.

    A session's bridge id label can name any session's dir, and after a ``/clear`` the
    replacement session keeps using its predecessor's. Without a record, only the
    session's own dirs count; an unreadable record is kept.

    :param bridge_dir: Bridge dir a session's teardown would remove.
    :param session_id: The session being torn down, e.g. ``"conv_abc123"``.
    :param record: The bridge's JSON record file, e.g. ``"state.json"``.
    :param session_keys: Record fields naming the serving session; the first set wins.
    :param own_dirs: The dirs the session's own id keys.
    """
    try:
        raw = json.loads((bridge_dir / record).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return bridge_dir in own_dirs
    except (OSError, ValueError):
        return False
    if not isinstance(raw, dict):
        return False
    serving = next(
        (raw[key] for key in session_keys if isinstance(raw.get(key), str) and raw[key]), None
    )
    return serving == session_id


def prune_orphaned_dirs(
    bridge_root: Path,
    *,
    should_prune: Callable[[Path], bool] | None = None,
) -> int:
    """
    Remove per-session bridge dirs under *bridge_root* whose owner is dead.

    The in-run analog of the terminal/process orphan sweeps: scans
    *bridge_root* and removes each immediate child dir whose ``owner.pid``
    claim names a process that no longer exists in this sweep's PID namespace
    and boot. A claim from another namespace or boot proves nothing here, so
    its dir is left. An older version's bare-PID marker is checked only from the
    host's own namespace (see ``owner_claim.legacy_owner_is_gone``). A harness may
    provide an additional eligibility predicate, such as a minimum inactivity
    period. Conservative in the dangerous direction — a reused/foreign pid
    reads as alive and is left.
    Cleanup holds the bridge directory's stable lock while checking the owner
    marker, liveness, and harness-specific eligibility and while removing the
    directory. A replacement runner holds the same lock throughout bridge
    preparation, so cleanup either finishes before preparation begins or skips
    the actively prepared directory. The final marker reread remains as a
    conservative guard against uncoordinated marker writers.
    A dir with no marker predates the marker or never had a bridge prepared,
    so there is no owner to prove dead: it is removed only when *should_prune*
    accepts it, and kept when the harness has no retention policy. A dir with
    an unparseable marker is always kept.

    Reuses ``inner/terminal.py:_process_alive`` as the liveness predicate.

    :param bridge_root: The harness's bridge root, e.g.
        ``~/.omnigent/codex-native``.
    :param should_prune: Optional harness-specific eligibility predicate called
        once the owner is proven dead or the marker is missing. ``None`` removes
        every dead-owner directory and keeps every unmarked one.
    :returns: The number of orphaned bridge dirs removed.
    """
    if not bridge_root.exists():
        return 0
    from omnigent.inner.native_attachments import attachment_cache_dir, attachment_cache_owner_path
    from omnigent.inner.terminal import _process_alive

    pruned = 0
    # One /proc scan per sweep, and only when an older version's marker needs it.
    nested_pids = functools.cache(owner_claim.nested_namespace_pids)

    def owner_gone(claim: owner_claim.OwnerClaim | None, legacy_pid: int | None) -> bool:
        if claim is not None:
            return owner_claim.owner_is_gone(claim, process_alive=_process_alive)
        return legacy_pid is not None and owner_claim.legacy_owner_is_gone(
            legacy_pid, process_alive=_process_alive, nested_pids=nested_pids
        )

    def read_owner(entry: Path) -> tuple[owner_claim.OwnerClaim | None, int | None]:
        claim = owner_claim.read_owner_claim(entry, filename=OWNER_PID_FILENAME)
        if claim is not None:
            return claim, None
        return None, owner_claim.read_legacy_owner_pid(entry, filename=OWNER_PID_FILENAME)

    for entry in bridge_root.iterdir():
        if not entry.is_dir() or entry.name == _LOCK_DIR_NAME:
            continue
        with _try_bridge_dir_cleanup_lock(entry) as acquired:
            if not acquired:
                continue
            marker = entry / OWNER_PID_FILENAME
            claim, legacy_pid = read_owner(entry)
            owned = claim is not None or legacy_pid is not None
            if not owned:
                # No owner to prove dead: an unreadable marker is kept, and an
                # unmarked dir follows the harness's retention policy.
                if should_prune is None or marker.exists():
                    continue
            elif not owner_gone(claim, legacy_pid):
                continue
            if should_prune is not None:
                try:
                    eligible = should_prune(entry)
                except Exception:
                    _logger.exception("Error checking orphaned bridge dir %s", entry)
                    continue
                if not eligible:
                    continue
            # A runner that reclaimed the dir meanwhile wrote a new claim.
            if read_owner(entry) != (claim, legacy_pid) or (not owned and marker.exists()):
                continue
            if owned and not owner_gone(claim, legacy_pid):
                continue
            cache_dir = attachment_cache_dir(entry)
            shutil.rmtree(entry, ignore_errors=True)
            if not entry.exists():
                shutil.rmtree(cache_dir, ignore_errors=True)
                if not cache_dir.exists():
                    with contextlib.suppress(OSError):
                        attachment_cache_owner_path(cache_dir).unlink(missing_ok=True)
            pruned += 1
    return pruned


def reap_orphaned_native_bridge_dirs() -> int:
    """
    Sweep orphaned bridge dirs across every native harness during maintenance.

    Iterates the registered native coding agents and invokes each one's
    module-level ``prune_orphaned_bridge_dirs`` (if it defines one), so
    adding a new native harness needs no edit here — it participates simply
    by exposing that function. The bridge module name is derived from the
    agent key (``omnigent.harnesses.<key>_native.bridge``). Each harness's prune is
    isolated: an import failure, a missing pruner, or a raising pruner
    never aborts the sweep of the others.

    Mirrors ``inner/terminal.py:reap_orphaned_terminals``; host maintenance and
    standalone runners call this to reclaim dirs leaked by a prior runner that
    died without running the explicit delete path.

    :returns: The total number of orphaned bridge dirs removed.
    """
    # Imported lazily to avoid an import cycle: the per-harness bridge
    # modules import this module for the marker/prune helpers.
    from omnigent.harness_plugins import native_agents

    pruned = 0
    for agent in native_agents():
        module_name = f"omnigent.harnesses.{agent.key}_native.bridge"
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            # The harness is simply not importable here — a stdlib module its
            # bridge needs was not built into this interpreter, an extra is not
            # installed. Skipping it is the documented behaviour, so it does not
            # rank as a session error.
            _logger.warning(
                "Skipping native bridge module %s in the orphan sweep: not importable",
                module_name,
                exc_info=True,
            )
            continue
        except Exception:
            # The module imported and then raised — a defect in the bridge, not
            # an absent harness. Still skipped, but worth an error.
            _logger.exception(
                "Error importing native bridge module %s for orphan sweep",
                module_name,
            )
            continue
        prune = getattr(module, "prune_orphaned_bridge_dirs", None)
        if prune is None:
            continue
        try:
            pruned += prune()
        except Exception:
            _logger.exception(
                "Error pruning orphaned bridge dirs for native agent %s",
                agent.key,
            )
    return pruned
