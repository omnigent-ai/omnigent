"""This host process's working-copy snapshots, when the ``working_copy_snapshot`` flag is on.

The host's own ``OMNIGENT_FEATURES`` turns the flag on for every call, read once per process;
a server's stamp on a tunnel call turns it on for that call (see :func:`server_scope`). The store
instance is made on first use, and instances left by hosts that died are then swept in a
worker thread. It's removed when the host shuts down.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import logging
from collections.abc import Iterator

from omnigent.host.workspace_git import snapshot_store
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

    if not snapshot_store.supported():
        return False  # e.g. native Windows, whatever the flag says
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

# The server's working_copy_snapshot stamp for the call being served, if it sent one.
_server_stamp: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "working_copy_snapshot_stamp", default=None
)


@contextlib.contextmanager
def server_scope(stamp: bool | None) -> Iterator[None]:
    """Serve the block's call as the server's ``working_copy_snapshot`` stamp says.

    ``True`` turns snapshots on for the call even where the host's own flag is off; ``False``
    or ``None`` (an older server, or a call that reads no snapshots) leaves the host's flag,
    so a host whose owner turned the feature on keeps it.
    """
    token = _server_stamp.set(stamp)
    try:
        yield
    finally:
        _server_stamp.reset(token)


def available() -> bool:
    """Whether this host may serve snapshots, without making its stores to find out."""
    on = enabled() or (_server_stamp.get() is True and snapshot_store.supported())
    return on and not _host.unavailable


def working_copy_snapshots() -> WorkingCopySnapshots | None:
    """This host's snapshots, or ``None`` when the flag is off or stores can't be kept."""
    if not available():
        return None
    if _host.snapshots is None:
        try:
            instance = SnapshotInstance.create()
        except (StoreUnavailable, OSError) as exc:
            _host.unavailable = True
            _logger.warning("Working-copy snapshots are off on this host: %s", exc)
            return None
        _host.instance = instance
        _host.snapshots = WorkingCopySnapshots(SnapshotStores(instance))
        # Removing dead hosts' stores can take long on a slow disk; never on the loop.
        with contextlib.suppress(RuntimeError):  # no running loop: maintenance sweeps later
            asyncio.get_running_loop().run_in_executor(None, sweep_stale_instances, instance)
    return _host.snapshots


def sweep() -> int:
    """Remove instances no live host holds; a live host runs this periodically."""
    if _host.instance is None:
        return 0
    return sweep_stale_instances(_host.instance)


async def close() -> None:
    """Stop capturing and delete this host's stores, e.g. when it shuts down.

    No request makes the stores again afterwards, and the captures still running are
    cancelled first, so none rebuilds a store into the removed directory.
    """
    _host.unavailable = True
    manager, instance = _host.snapshots, _host.instance
    _host.snapshots = None
    _host.instance = None
    if manager is not None:
        await manager.cancel_captures()
    if instance is not None:
        await asyncio.to_thread(instance.close)
