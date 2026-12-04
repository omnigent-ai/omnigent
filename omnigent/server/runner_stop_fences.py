"""Default-off, epoch-scoped acknowledgement fences for intentional runner Stops."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING
from uuid import uuid4

from omnigent.debug_logging import debug_event
from omnigent.runner_stop import RunnerStopFence, normalize_runner_stop_epoch
from omnigent.server import session_live_state

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore

RunnerStopFenceEpoch = str | Callable[[], str | None] | None
_logger = logging.getLogger(__name__)
_CAS_ATTEMPTS = 3


class RunnerStopFences:
    """Keep Stop acknowledgement separate from optional automatic recovery."""

    def __init__(self, store: ConversationStore, epoch: RunnerStopFenceEpoch = None) -> None:
        self.store = store
        self._epoch_provider = epoch

    @property
    def capable(self) -> bool:
        return getattr(self.store, "supports_runner_stop_fences", False) is True

    def set_epoch_provider(self, epoch: RunnerStopFenceEpoch) -> None:
        """Install a deployment's live gate; empty values keep fencing disabled."""
        self._epoch_provider = epoch

    def _epoch(self) -> str | None:
        if not self.capable:
            return None
        try:
            value = (
                self._epoch_provider() if callable(self._epoch_provider) else self._epoch_provider
            )
        except Exception as exc:  # noqa: BLE001 -- Deployment gate failures disable fencing.
            self._unavailable("gate", exc)
            return None
        return normalize_runner_stop_epoch(value)

    @staticmethod
    def _unavailable(operation: str, error: BaseException, session_id: str | None = None) -> None:
        _logger.warning(
            "Runner Stop fence operation unavailable",
            extra=debug_event(
                "runner_stop_fence",
                session_id=session_id,
                operation=operation,
                outcome="unavailable",
                error_type=type(error).__name__,
            ),
        )

    @staticmethod
    def _observed(session_id: str, outcome: str, fence: RunnerStopFence | None = None) -> None:
        if fence is None:
            event_extra = debug_event(
                "runner_stop_fence", session_id=session_id, outcome=outcome, fence_schema=1
            )
        else:
            event_extra = debug_event(
                "runner_stop_fence",
                session_id=session_id,
                outcome=outcome,
                fence_schema=1,
                runner_id=fence.runner_id,
                stop_generation_id=fence.stop_id,
                epoch_fingerprint=hashlib.sha256(fence.epoch.encode()).hexdigest()[:16],
            )
        _logger.info(
            "Runner Stop fence observation",
            extra=event_extra,
        )

    async def arm(self, session_id: str, runner_id: str) -> RunnerStopFence | None:
        """Arm before dispatch; pending metadata never attests a successful Stop."""
        epoch = self._epoch()
        if epoch is None:
            return None
        try:
            for _ in range(_CAS_ATTEMPTS):
                current = await asyncio.to_thread(self.store.get_runner_stop_fence, session_id)
                if self._epoch() != epoch:
                    return None
                if current is not None and (current.epoch, current.runner_id) == (
                    epoch,
                    runner_id,
                ):
                    return current
                pending = RunnerStopFence(epoch, runner_id, uuid4().hex)
                if await asyncio.to_thread(
                    self.store.replace_runner_stop_fence,
                    session_id,
                    current,
                    pending,
                    expected_runner_id=runner_id,
                ):
                    self._observed(session_id, "armed", pending)
                    return pending
        except Exception as exc:  # noqa: BLE001 -- Optional proof cannot prevent physical Stop.
            # Metadata failure must not prevent the existing physical Stop attempt.
            self._unavailable("arm", exc, session_id)
        return None

    async def acknowledge(self, session_id: str, pending: RunnerStopFence) -> bool:
        """After a positive host ACK, settle in this replica's live-status write order."""
        if not self.capable:
            return False
        settlement = asyncio.wrap_future(
            session_live_state.submit_required(
                "acknowledge_runner_stop", self._acknowledge, session_id, pending
            )
        )
        try:
            return await asyncio.shield(settlement)
        except asyncio.CancelledError:

            def observe_completion(done: asyncio.Future[bool]) -> None:
                if done.cancelled():
                    return
                error = done.exception()
                if error is not None:
                    self._unavailable("acknowledge_after_cancellation", error, session_id)

            settlement.add_done_callback(observe_completion)
            raise

    def _acknowledge(self, session_id: str, pending: RunnerStopFence) -> bool:
        """Run the complete guarded settlement on the serialized store worker."""
        for _ in range(_CAS_ATTEMPTS):
            current = self.store.get_runner_stop_fence(session_id)
            if current is None or (
                current.epoch,
                current.runner_id,
                current.stop_id,
            ) != (pending.epoch, pending.runner_id, pending.stop_id):
                return False
            active = self._epoch() == pending.epoch
            # A disabled gate may discard an in-flight fence after ACK; it cannot confirm it.
            updated = replace(current, confirmed=True) if active else None
            if self.store.replace_runner_stop_fence(
                session_id,
                current,
                updated,
                expected_runner_id=pending.runner_id,
                settle_idle=True,
            ):
                self._observed(
                    session_id, "confirmed" if active else "discarded_after_ack", updated
                )
                return True
        return False

    async def consume(self, session_id: str, runner_id: str) -> bool:
        """Conditionally settle a confirmed same-epoch Stop before old failure publication."""
        epoch = self._epoch()
        if epoch is None:
            return False
        try:
            current = await asyncio.to_thread(self.store.get_runner_stop_fence, session_id)
            if (
                current is None
                or not current.confirmed
                or (current.epoch, current.runner_id) != (epoch, runner_id)
                or self._epoch() != epoch
            ):
                return False
            if await asyncio.to_thread(
                self.store.replace_runner_stop_fence,
                session_id,
                current,
                current,
                expected_runner_id=runner_id,
                settle_idle=True,
            ):
                self._observed(session_id, "consumed", current)
                return True
        except Exception as exc:  # noqa: BLE001 -- Missing proof retains normal failure handling.
            # Missing proof retains the normal disconnect decision, never suppression.
            self._unavailable("consume", exc, session_id)
        return False

    async def invalidate_accepted_input(self, session_id: str) -> bool:
        """Invalidate existing raw fences even when this writer's gate is off or stale."""
        return await invalidate_accepted_runner_input(self.store, session_id)


async def invalidate_accepted_runner_input(store: ConversationStore, session_id: str) -> bool:
    """Protect accepted work on capable backends without consulting a rollout gate."""
    if getattr(store, "supports_runner_stop_fences", False) is not True:
        return False
    changed = await asyncio.to_thread(store.invalidate_runner_stop_fence, session_id)
    if changed:
        RunnerStopFences._observed(session_id, "invalidated")
    return changed
