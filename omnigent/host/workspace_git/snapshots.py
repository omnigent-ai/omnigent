"""This host process's working-copy snapshots, when the ``working_copy_snapshot`` flag is on.

The flag is read from the host's own ``OMNIGENT_FEATURES``, once per process. The store
instance is made on first use, after sweeping instances left by hosts that died, and removed
when the host shuts down.
"""

from __future__ import annotations

import functools
import logging

from omnigent.host.workspace_git.snapshot_capture import WorkingCopySnapshots
from omnigent.host.workspace_git.snapshot_store import (
    SnapshotInstance,
    SnapshotStores,
    StoreUnavailable,
    sweep_stale_instances,
)

_logger = logging.getLogger(__name__)

FEATURE = "comparison.working_copy_snapshot"


@functools.cache
def enabled() -> bool:
    """Whether this host captures working-copy snapshots."""
    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    try:
        return resolve_feature_flags().enabled(Feature.WORKING_COPY_SNAPSHOT)
    except ValueError:
        return False  # an unreadable OMNIGENT_FEATURES leaves the feature off


class _Host:
    """The instance and snapshots, made on first use."""

    def __init__(self) -> None:
        self.instance: SnapshotInstance | None = None
        self.snapshots: WorkingCopySnapshots | None = None
        self.unavailable = False


_host = _Host()


def working_copy_snapshots() -> WorkingCopySnapshots | None:
    """This host's snapshots, or ``None`` when the flag is off or stores can't be kept."""
    if not enabled() or _host.unavailable:
        return None
    if _host.snapshots is None:
        try:
            sweep_stale_instances(None)
            _host.instance = SnapshotInstance.create()
        except (StoreUnavailable, OSError) as exc:
            _host.unavailable = True
            _logger.warning("Working-copy snapshots are off on this host: %s", exc)
            return None
        _host.snapshots = WorkingCopySnapshots(SnapshotStores(_host.instance))
    return _host.snapshots


def sweep() -> int:
    """Remove instances no live host holds; a live host runs this periodically."""
    if _host.instance is None:
        return 0
    return sweep_stale_instances(_host.instance)


def close() -> None:
    """Delete this host's stores, e.g. when it shuts down."""
    if _host.instance is not None:
        _host.instance.close()
    _host.instance = None
    _host.snapshots = None
