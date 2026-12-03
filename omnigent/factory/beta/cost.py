"""Approximate daily Factory spend per project, in integer micro-dollars.

Each server adds up its Factory sessions' costs in memory, per project, UTC day and
root session. About every :data:`FLUSH_SECONDS`, a flush adds each total to its
``cost_day`` document in place: a locked read of the document, an addition and a
write, in one short transaction per project
(:meth:`~omnigent.factory.beta.store.SqlAlchemyBetaFactoryStore.add_to_totals`).
Shutdown runs a last flush. The spend view reads only ``cost_day`` documents.

The totals are approximate while Factory is in beta, and the spend view says so:

- A crash loses what the server hadn't flushed yet, about the last 30 seconds.
- In the rare case that the database applies a commit but reports it as failed, and
  the transaction is retried, its amounts count twice.
- Only each day's totals are kept; there is no record of each turn's cost.
- A full buffer, a refused write or a failed flush drops amounts. This server counts
  them in :attr:`CostBuffer.dropped` and logs them at a bounded rate.

A total that can't be read is never written over: the flush leaves its document as
it is and drops that key's amount, and the spend view reports that it left totals
out.

With the ``factory`` flag off for a session's owner, or its project not opted in,
nothing is buffered, written or read.
"""

# No ``from __future__ import annotations``: FastAPI reads the route's annotations.
import asyncio
import logging
import math
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, NamedTuple

from fastapi import APIRouter, Depends, Request

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.routes import BetaCaller, BetaGate
from omnigent.factory.beta.store import (
    ADD_MAX,
    PAGE_MAX,
    Additions,
    BetaStoreError,
    SqlAlchemyBetaFactoryStore,
    day_of,
)

if TYPE_CHECKING:
    from omnigent.factory.runtime import FactoryRuntime, SessionCostDelta

_logger = logging.getLogger(__name__)

#: Seconds between two flushes of a server's buffered totals.
FLUSH_SECONDS = 30.0
#: Most totals one server buffers; a cost for a further total is dropped.
BUFFER_MAX = 10_000
#: Least time between two warnings about dropped amounts.
DROP_LOG_SECONDS = 60.0
#: How long shutdown waits for a running flush to end before its last flush.
CLOSE_WAIT_SECONDS = 5.0
#: Most days one spend read covers: as long as a day's totals are kept.
SPEND_DAYS_MAX = 400

_KIND = "cost_day"
_FIELD = "micros"


class _Total(NamedTuple):
    """Where a buffered amount goes: one ``cost_day`` document.

    *owner* is the session's owner, whose ``factory`` flag the flush asks.
    """

    workspace: int
    project: str
    owner: str | None
    day: int
    root: str

    @property
    def key(self) -> str:
        return f"{self.day}:{self.root}"


class CostBuffer:
    """This server's cost totals that aren't written yet, flushed every :data:`FLUSH_SECONDS`.

    A flush takes everything in the buffer at once, so two flushes never write the same
    amount, and flushes run one at a time. :meth:`close` stops the timer and runs a
    last flush.

    :param runtime: The runtime whose beta store and gates the flushes use.
    :param capacity: Most totals the buffer holds.
    :param clock: Seconds since the epoch. A cost is dated when it's added.
    :param start: Whether to start the flush timer now.
    """

    def __init__(
        self,
        runtime: "FactoryRuntime",
        *,
        capacity: int = BUFFER_MAX,
        clock: Callable[[], float] = time.time,
        start: bool = True,
    ) -> None:
        self._runtime, self._capacity, self._clock = runtime, capacity, clock
        self._totals: dict[_Total, int] = {}
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        #: Costs refused by the buffer, and totals that flushes couldn't write.
        self.dropped = 0
        #: Totals that flushes left untouched because their documents couldn't be read.
        self.unreadable = 0
        self._last_log = float("-inf")
        self._thread = threading.Thread(target=self._run, name="factory-cost", daemon=True)
        if start:
            self._thread.start()

    def add(self, event: "SessionCostDelta") -> None:
        """Add a priced turn's cost to its total. The caller has already passed the gate."""
        project = event.conversation.project_id
        if project is None:
            return
        day, root = day_of(self._clock()), event.conversation.root_conversation_id
        if not math.isfinite(event.delta_usd) or not DOC_KINDS[_KIND].key.matches(f"{day}:{root}"):
            self._drop(1)
            return
        micros = round(event.delta_usd * 1_000_000)
        if not micros:
            return
        total = _Total(current_workspace_id(), project, event.owner_id, day, root)
        with self._lock:
            accepted = not self._closed and (
                total in self._totals or len(self._totals) < self._capacity
            )
            if accepted:
                self._totals[total] = self._totals.get(total, 0) + micros
        if not accepted:
            self._drop(1)

    def flush(self) -> int:
        """Write every buffered total, and return how many were written.

        Totals past the store's write rate go back into the buffer for the next flush,
        except at shutdown. Any other total that isn't written is dropped and counted.
        """
        with self._flush_lock:
            with self._lock:
                taken, self._totals = self._totals, {}
                final = self._closed
            groups: dict[tuple[int, str, str | None], list[_Total]] = {}
            for total in taken:
                groups.setdefault((total.workspace, total.project, total.owner), []).append(total)
            written, retry = 0, dict[_Total, int]()
            for (workspace, project, owner), totals in groups.items():
                for start in range(0, len(totals), ADD_MAX):
                    chunk = {total.key: total for total in totals[start : start + ADD_MAX]}
                    result = self._write(
                        workspace, project, owner, {key: taken[t] for key, t in chunk.items()}
                    )
                    if result is None:
                        self._drop(len(chunk))
                        continue
                    written += len(result.added)
                    self.unreadable += len(result.unreadable)
                    if result.refused:
                        from omnigent.factory.beta import hooks

                        hooks.count_refused("BetaCapError", len(result.refused))
                    lost = len(result.unreadable) + len(result.refused)
                    if final:
                        lost += len(result.deferred)
                    else:
                        retry.update((chunk[key], taken[chunk[key]]) for key in result.deferred)
                    if lost:
                        self._drop(lost)
            if retry:
                with self._lock:
                    # The deferred totals go first, since they are the oldest.
                    newer, self._totals = self._totals, retry
                    for total, micros in newer.items():
                        self._totals[total] = self._totals.get(total, 0) + micros
            return written

    def _write(
        self, workspace: int, project: str, owner: str | None, amounts: dict[str, int]
    ) -> Additions | None:
        """Add one project's amounts to their totals.

        :returns: What the store did with each key, or ``None`` when nothing was written
            because the gate is closed or the write failed.
        """
        runtime = self._runtime
        with workspace_scope(workspace):
            try:
                # Flushes have no account in scope, so the session owner's flag is
                # asked before the project's gate can read the project.
                if not (
                    runtime.enabled_for(owner)
                    and runtime.beta_ready()
                    and runtime.beta_open(project)
                ):
                    return None
                return runtime.beta.add_to_totals(project, _KIND, amounts, field=_FIELD)
            except BetaStoreError as exc:
                from omnigent.factory.beta import hooks

                hooks.count_refused(type(exc).__name__)
                _logger.warning(
                    "A Factory cost flush was refused and dropped (%s): %s",
                    type(exc).__name__,
                    exc,
                )
                return None
            except Exception as exc:  # noqa: BLE001 - beta totals are lossy and counted.
                # No traceback: the bounded drop warning also covers a long outage.
                _logger.warning("A Factory cost flush failed (%s)", type(exc).__name__)
                return None

    def _drop(self, count: int) -> None:
        with self._lock:
            self.dropped += count
            now = time.monotonic()
            if now - self._last_log < DROP_LOG_SECONDS:
                return
            self._last_log = now
            dropped = self.dropped
        _logger.warning("Dropped Factory cost amounts; this server has dropped %d", dropped)

    def _run(self) -> None:
        while not self._stop.wait(FLUSH_SECONDS):
            try:
                self.flush()
            except Exception:
                _logger.exception("A Factory cost flush failed")

    def close(self) -> None:
        """Stop the timer and write what's left. Costs added after this are dropped."""
        with self._lock:
            self._closed = True
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=CLOSE_WAIT_SECONDS)
        # Waits for a flush the timer may still be running, then writes the rest.
        self.flush()


def record(runtime: "FactoryRuntime", event: "SessionCostDelta") -> None:
    """The cost callback: add a priced turn's cost to this server's buffer.

    It runs only after the event passed its gate. The buffer starts with the first cost
    and never after the runtime has started closing.
    """
    if runtime._cost_buffer_closed:
        return
    buffer = runtime._store(
        "cost_buffer", lambda: None if runtime._cost_buffer_closed else CostBuffer(runtime)
    )
    if buffer is not None:
        buffer.add(event)


def spend(
    store: SqlAlchemyBetaFactoryStore,
    project_id: str,
    *,
    days: int = 30,
    now: float | None = None,
) -> dict[str, Any]:
    """The project's integer micro-dollar totals for each UTC day of the last *days*.

    Days count days since the Unix epoch, and the window ends today. Only the window's
    ``cost_day`` documents are read, one day's key prefix at a time. Totals that can't
    be read are left out, and the result says so.

    :raises BetaStoreError: When *days* isn't between 1 and :data:`SPEND_DAYS_MAX`.
    """
    if not 1 <= days <= SPEND_DAYS_MAX:
        raise BetaStoreError(f"days must be between 1 and {SPEND_DAYS_MAX}")
    today = day_of(time.time() if now is None else now)
    first = today - days + 1
    by_day = dict.fromkeys(range(first, today + 1), 0)
    unreadable = 0
    for day in by_day:
        after = None
        # Each page starts past the last one's final key, and a day holds at most the
        # kind's cap of documents, so this ends.
        while True:
            page = store.list_docs(
                project_id, _KIND, prefix=f"{day}:", after=after, limit=PAGE_MAX
            )
            unreadable += page.unreadable
            for doc in page.items:
                micros = doc.payload.get(_FIELD)
                if doc.payload["v"] == 1 and type(micros) is int:
                    by_day[day] += micros
                else:
                    unreadable += 1
            if (after := page.next_cursor) is None:
                break
    reasons = ["lossy_collection"]
    if unreadable:
        reasons.append("unreadable_totals")
    return {
        "unit": "micro_usd",
        "first_day": first,
        "last_day": today,
        "by_day": [{"day": day, "micros": micros} for day, micros in by_day.items()],
        "total_micros": sum(by_day.values()),
        "approximate": True,
        "approximation_reasons": reasons,
    }


def add_routes(router: APIRouter, gate: BetaGate) -> None:
    """Mount the spend view, for anyone who can read the project."""

    @router.get("/v1/projects/{project_id}/factory/beta/spend")
    async def read_spend(
        request: Request,
        caller: Annotated[BetaCaller, Depends(gate.project())],
        days: int = 30,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            spend, request.app.state.factory.beta, caller.project.id, days=days
        )
