"""Approximate daily Factory spend per project, in integer micro-dollars.

Each server adds up its Factory sessions' costs in memory, per project, UTC day and
root session. About every :data:`FLUSH_SECONDS`, a flush adds each total to its
``cost_day`` document in place: a locked read of the document, an addition and a
write, in one short transaction per project
(:meth:`~omnigent.factory.beta.store.SqlAlchemyBetaFactoryStore.add_to_totals`).
Shutdown runs a last flush. The spend view reads only ``cost_day`` documents.

The totals are approximate while Factory is in beta, and the spend view says so:

- A crash loses what the server hadn't flushed yet, about the last 30 seconds.
- A normal shutdown can lose totals too. Its last flush writes what the store's write
  rate allows, and drops the totals the rate defers, because no flush comes after it.
  A server whose projects are busier than the write rate can build up a backlog of
  deferred totals, so this can be more than one flush's worth of spend.
- In the rare case that the database applies a commit but reports it as failed, and
  the transaction is retried, its amounts count twice.
- Only each day's totals are kept; there is no record of each turn's cost.
- A full buffer, a refused write or a failed flush drops amounts. This server counts
  them in :attr:`CostBuffer.dropped` and logs them at a bounded rate.

A total that can't be read is never written over: the flush leaves its document as
it is and drops that key's amount, and the spend view reports that it left totals
out.

Only Factory sessions' costs reach the buffer. Before a flush reads anything, it
checks that the live Factory deployment flag is on and that beta storage is
ready, and then asks the project's gate, which checks the project owner's
``factory`` flag and the project's opt-in. The session's own owner isn't asked, so
the costs of a member the project is shared with count toward its total. With
Factory off for the project, nothing is written or read.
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
#: Most totals one server holds, counting those a running flush is writing; a cost
#: for a further total is dropped.
BUFFER_MAX = 10_000
#: Least time between two warnings about dropped amounts.
DROP_LOG_SECONDS = 60.0
#: Seconds to join the timer; shutdown still waits for any running flush.
CLOSE_WAIT_SECONDS = 5.0
#: Most days one spend read covers: as long as a day's totals are kept.
SPEND_DAYS_MAX = 400

_KIND = "cost_day"
_FIELD = "micros"


def total_key(day: int, root: str) -> str:
    """The ``cost_day`` key of root session *root*'s total for *day*.

    The day comes first, as six digits, so the keys sort by day.
    """
    return f"{day:06d}:{root}"


class _Total(NamedTuple):
    """Where a buffered amount goes: one ``cost_day`` document."""

    workspace: int
    project: str
    day: int
    root: str

    @property
    def key(self) -> str:
        return total_key(self.day, self.root)


class CostBuffer:
    """This server's cost totals that aren't written yet, flushed every :data:`FLUSH_SECONDS`.

    A flush takes everything in the buffer at once, so two flushes never write the same
    amount, and flushes run one at a time. The totals a running flush took still count
    toward the buffer's capacity until it ends, so costs that arrive during a flush
    can't take the buffer past its limit. :meth:`close` stops the timer and runs a last
    flush.

    :param runtime: The runtime whose beta store and gates the flushes use.
    :param capacity: Most totals the buffer holds, counting those a running flush took.
    :param clock: Seconds since the epoch. A cost is dated when it's added.
    :param start: Whether accepted costs start the flush timer.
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
        #: The totals a running flush took. They count toward the capacity until it ends.
        self._in_flight: dict[_Total, int] = {}
        #: How many different totals are buffered or in flight, at most the capacity.
        self._held = 0
        self._lock = threading.Lock()
        self._flush_lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        #: Costs refused by the buffer, and totals that flushes couldn't write.
        self.dropped = 0
        #: Totals that flushes left untouched because their documents couldn't be read.
        self.unreadable = 0
        self._last_log = float("-inf")
        self._automatic = start
        self._thread: threading.Thread | None = None
        self._revision = 0

    def add(self, event: "SessionCostDelta") -> None:
        """Add a priced turn's cost to its total. The caller has already passed the gate."""
        project = event.conversation.project_id
        if project is None:
            return
        day = event.day if event.day is not None else day_of(self._clock())
        root = event.conversation.root_conversation_id
        if not math.isfinite(event.delta_usd) or not DOC_KINDS[_KIND].key.matches(
            total_key(day, root)
        ):
            self._drop(1)
            return
        try:
            micros = (
                event.micro_usd
                if event.micro_usd is not None
                else round(event.delta_usd * 1_000_000)
            )
        except OverflowError:
            self._drop(1)
            return
        if not micros:
            return
        total = _Total(current_workspace_id(), project, day, root)
        with self._lock:
            # A cost for a total the buffer or a running flush already holds is always
            # added. A cost for a new total needs room under the capacity.
            held = total in self._totals or total in self._in_flight
            accepted = not self._closed and (held or self._held < self._capacity)
            if accepted:
                if not held:
                    self._held += 1
                self._totals[total] = self._totals.get(total, 0) + micros
                self._revision += 1
        if accepted:
            self._start_timer(total.workspace)
        else:
            self._drop(1)

    def _start_timer(self, workspace: int) -> None:
        while True:
            with self._lock:
                if not self._automatic or self._closed or self._thread is not None:
                    return
                revision = self._revision
                workspaces = {total.workspace for total in (*self._totals, *self._in_flight)}
            if workspace not in workspaces:
                return
            enabled = self._workspace_enabled(workspace)
            with self._lock:
                if self._closed or self._thread is not None:
                    return
                if revision != self._revision:
                    continue
                if enabled:
                    thread = threading.Thread(target=self._run, name="factory-cost", daemon=True)
                    self._thread = thread
                    try:
                        thread.start()
                    except Exception:
                        self._thread = None
                        raise
                return

    def flush(self) -> int:
        """Write every buffered total, and return how many were written.

        Totals deferred by the store's write rate or a closed workspace gate go back
        into the buffer, except at shutdown. Other unwritten totals are dropped and counted.
        """
        with self._flush_lock:
            with self._lock:
                taken, self._totals = self._totals, {}
                self._in_flight = taken
                self._revision += 1
                final = self._closed
            groups: dict[tuple[int, str], list[_Total]] = {}
            for total in taken:
                groups.setdefault((total.workspace, total.project), []).append(total)
            written, retry = 0, dict[_Total, int]()
            try:
                for (workspace, project), totals in groups.items():
                    for start in range(0, len(totals), ADD_MAX):
                        chunk = {total.key: total for total in totals[start : start + ADD_MAX]}
                        result = self._write(
                            workspace, project, {key: taken[t] for key, t in chunk.items()}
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
                            retry.update(
                                (chunk[key], taken[chunk[key]]) for key in result.deferred
                            )
                        if lost:
                            self._drop(lost)
            finally:
                self._put_back(retry)
            return written

    def _put_back(self, retry: dict[_Total, int]) -> None:
        """End a flush: put the totals it deferred back into the buffer.

        The deferred totals go first, since they are the oldest. Then the costs that
        arrived during the flush are added, within the capacity: a cost for a total
        already kept is always added to it, and a new total past the capacity is
        dropped and counted.
        """
        lost = 0
        with self._lock:
            newer, self._totals = self._totals, retry
            for total, micros in newer.items():
                if total in self._totals or len(self._totals) < self._capacity:
                    self._totals[total] = self._totals.get(total, 0) + micros
                else:
                    lost += 1
            self._in_flight = {}
            self._held = len(self._totals)
            self._revision += 1
        if lost:
            self._drop(lost)

    def _write(self, workspace: int, project: str, amounts: dict[str, int]) -> Additions | None:
        """Add one project's amounts to their totals.

        :returns: What the store did with each key, or ``None`` when nothing was written
            because the gate is closed or the write failed.
        """
        runtime = self._runtime
        with workspace_scope(workspace):
            try:
                # The deployment checks run no query. The project's gate then asks the
                # project owner's flag, not the session owner's, so a shared member's
                # costs count toward the project they worked in.
                if not self._workspace_enabled(workspace):
                    return Additions(deferred=tuple(amounts))
                if not runtime.beta_ready():
                    return None
                result = (
                    runtime.beta.add_to_totals(project, _KIND, amounts, field=_FIELD)
                    if runtime.beta_open(project)
                    else None
                )
                if result is None and not self._workspace_enabled(workspace):
                    return Additions(deferred=tuple(amounts))
                return result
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

    def _workspace_enabled(self, workspace: int) -> bool:
        """Read only the captured workspace's live deployment gates, failing closed."""
        try:
            with workspace_scope(workspace):
                return self._runtime.may_be_enabled() and self._runtime.background_enabled()
        except Exception:
            _logger.warning("Couldn't read the Factory cost gate", exc_info=True)
            return False

    def _park_if_idle(self) -> bool:
        while True:
            with self._lock:
                closed = self._closed
                revision = self._revision
                workspaces = {total.workspace for total in (*self._totals, *self._in_flight)}
            enabled = not closed and any(
                self._workspace_enabled(workspace) for workspace in workspaces
            )
            with self._lock:
                if not self._closed:
                    if enabled:
                        return False
                    if revision != self._revision:
                        continue
                # A slow gate must not park over a record accepted during its read.
                self._thread = None
                return True

    def _run(self) -> None:
        thread = threading.current_thread()
        try:
            while not self._park_if_idle() and not self._stop.wait(FLUSH_SECONDS):
                if self._park_if_idle():
                    return
                try:
                    self.flush()
                except Exception:
                    _logger.exception("A Factory cost flush failed")
        finally:
            with self._lock:
                if self._thread is thread:
                    self._thread = None

    def close(self) -> None:
        """Stop the timer and write what's left. Costs added after this are dropped."""
        with self._lock:
            self._closed = True
            thread = self._thread
        self._stop.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=CLOSE_WAIT_SECONDS)
        # Waits for a flush the timer may still be running, then writes the rest.
        self.flush()


def record(runtime: "FactoryRuntime", event: "SessionCostDelta") -> None:
    """The cost callback: add a priced turn's cost to this server's buffer.

    It runs only after the event passed its gate. The buffer starts with the first cost
    and never after the runtime has started closing.
    """
    if (
        not runtime.may_be_enabled()
        or not runtime.background_enabled()
        or runtime._cost_buffer_closed
    ):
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

    Days count days since the Unix epoch, and the window ends today. The window's
    ``cost_day`` documents are read as one range of keys, from the first day's to the
    last day's, a page at a time, so the number of queries grows with the number of
    totals and not with the number of days. Totals that can't be read are left out,
    and the result says so.

    :raises BetaStoreError: When *days* isn't between 1 and :data:`SPEND_DAYS_MAX`.
    """
    if not 1 <= days <= SPEND_DAYS_MAX:
        raise BetaStoreError(f"days must be between 1 and {SPEND_DAYS_MAX}")
    today = day_of(time.time() if now is None else now)
    first = today - days + 1
    by_day = dict.fromkeys(range(first, today + 1), 0)
    key_format = DOC_KINDS[_KIND].key
    unreadable, after = 0, None
    # The keys run from the first day's key prefix through the last day's. Each page
    # starts past the last one's final key, and the project holds at most the kind's
    # cap of documents, so this ends.
    while True:
        page = store.list_docs(
            project_id,
            _KIND,
            first_prefix=total_key(first, ""),
            last_prefix=total_key(today, ""),
            after=after,
            limit=PAGE_MAX,
        )
        unreadable += page.unreadable
        for doc in page.items:
            day = int(doc.key.partition(":")[0]) if key_format.matches(doc.key) else None
            micros = doc.payload.get(_FIELD)
            if day in by_day and doc.payload["v"] == 1 and type(micros) is int:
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
