"""Destination-scoped completion evidence for optional HTTP traffic."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

from .grant_lifecycle import GrantAdmission

logger = logging.getLogger(__name__)


@dataclass
class _PendingReceipt:
    earliest_epoch: int
    transport: bool


class ProxyGrantTraffic:
    """Retain work until execution ends and each transport reports closure.

    Failed or cancelled close receipts stay ambiguous for this proxy lifetime.
    These are traffic receipts, independent of admission cancellation and expiry.
    Each receipt retains only its earliest epoch for each affected destination.
    """

    def __init__(self) -> None:
        self._pending: dict[tuple[str, int], dict[asyncio.Future, _PendingReceipt]] = {}
        self._unknown: dict[tuple[str, int], int] = {}

    def track_task(self, destination: tuple[str, int], task: asyncio.Task, epoch: int = 0) -> None:
        self._track(destination, epoch, task, transport=False)

    def track_admission_writer(
        self, admission: GrantAdmission, writer: asyncio.StreamWriter
    ) -> None:
        self.track_writer(admission.destination, writer, admission.access_epoch)

    def track_writer(
        self, destination: tuple[str, int], writer: asyncio.StreamWriter, epoch: int = 0
    ) -> None:
        try:
            # This is the connection_lost future awaited by StreamWriter.wait_closed.
            get_receipt = getattr(writer.transport.get_protocol(), "_get_close_waiter", None)
            receipt = get_receipt(writer) if callable(get_receipt) else None
            if not isinstance(receipt, asyncio.Future):
                raise TypeError("transport has no closure receipt")
            self._track(destination, epoch, receipt, transport=True)
        except Exception:
            logger.debug("Optional transport closure is unknown", exc_info=True)
            self._unknown[destination] = min(epoch, self._unknown.get(destination, epoch))

    def stopped(self, destination: tuple[str, int], before_epoch: int | None = None) -> bool:
        def affected(epoch: int) -> bool:
            return before_epoch is None or epoch < before_epoch

        unknown = self._unknown.get(destination)
        return not (
            (unknown is not None and affected(unknown))
            or any(
                affected(pending.earliest_epoch)
                for pending in self._pending.get(destination, {}).values()
            )
        )

    def _track(
        self, destination: tuple[str, int], epoch: int, receipt: asyncio.Future, *, transport: bool
    ) -> None:
        pending = self._pending.setdefault(destination, {})
        tracked = pending.get(receipt)
        if tracked is not None:
            tracked.earliest_epoch = min(tracked.earliest_epoch, epoch)
            tracked.transport |= transport
            return
        tracked = pending[receipt] = _PendingReceipt(epoch, transport)

        def completed(result: asyncio.Future) -> None:
            epoch = tracked.earliest_epoch
            if tracked.transport and (result.cancelled() or result.exception() is not None):
                self._unknown[destination] = min(epoch, self._unknown.get(destination, epoch))
            del pending[result]
            if not pending:
                self._pending.pop(destination, None)

        receipt.add_done_callback(completed)
