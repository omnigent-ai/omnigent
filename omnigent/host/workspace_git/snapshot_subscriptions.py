"""Following a working-copy capture: its state as it runs, for each caller waiting on it.

A capture publishes each change of phase to every subscription on its checkout. A
subscription's queue keeps only the newest progress when its reader falls behind, never
dropping the final message, and :meth:`CaptureHandle.updates` ends within
:data:`STREAM_LIMIT_S` whatever the capture does. Closing a handle drops that subscription
and nothing else: the capture runs on for the background loop and any other caller.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import time
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Iterator
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from omnigent.host.workspace_git.snapshot_capture import WorkingCopySnapshot

# A message at least this often while a capture runs, under the tunnel's per-reply timeout.
HEARTBEAT_S = 10.0
# Every stream ends within this; a caller still waiting asks again, which joins.
STREAM_LIMIT_S = 300.0
# Subscriptions open at once on one checkout, and on the host.
MAX_SUBSCRIPTIONS_PER_CHECKOUT = 16
MAX_SUBSCRIPTIONS_PER_HOST = 64
# Capture streams one session may hold open on a route, so it can't fill the shared limits.
MAX_STREAMS_PER_SESSION = 4
# Messages a subscription holds for a slow reader; past this the oldest progress goes.
_QUEUE_SIZE = 8


class CapturePhase(enum.Enum):
    QUEUED = "queued"
    READING_HEAD = "reading_head"
    SCANNING = "scanning"
    RECORDING = "recording"
    PUBLISHING = "publishing"
    DONE = "done"
    FAILED = "failed"


class CaptureProblem(enum.Enum):
    UNAVAILABLE = "unavailable"  # snapshots off, or the store refused or gone at shutdown
    TIMED_OUT = "timed_out"  # the capture's budget ran out
    GIT_FAILED = "git_failed"
    BUSY = "busy"  # subscription or store limits reached; ask again later


_FINAL = frozenset({CapturePhase.DONE, CapturePhase.FAILED})


@dataclass(frozen=True)
class CaptureUpdate:
    """One message about a capture.

    :param capture_id: Opaque, per host; changes when a subscription follows a new capture.
    :param joined: The subscription joined a capture that was already running.
    :param started_at: Unix time the capture began; ``0`` when none ran.
    :param snapshot: On DONE, the latest published snapshot.
    :param problem: On FAILED, why.
    :param reused: DONE without a new capture of this request's state.
    :param still_running: The stream reached its limit while the capture runs on.
    :param retry_at: On TIMED_OUT, the Unix time the next capture may start.
    """

    capture_id: str
    phase: CapturePhase
    joined: bool = False
    started_at: float = 0.0
    snapshot: WorkingCopySnapshot | None = None
    problem: CaptureProblem | None = None
    reused: bool = False
    still_running: bool = False
    retry_at: float | None = None

    @property
    def final(self) -> bool:
        return self.phase in _FINAL


class Subscription:
    """One caller waiting on a checkout's captures.

    :param index_state: The checkout's index state when the caller asked.
    :param head: HEAD when the caller asked, or ``None`` without a first commit.
    :param joined: The capture it follows was already running when the caller asked.
    """

    def __init__(
        self, index_state: tuple[int, ...] | None, head: str | None, *, joined: bool
    ) -> None:
        self.index_state = index_state
        self.head = head
        self.joined = joined
        self.queue: asyncio.Queue[CaptureUpdate] = asyncio.Queue(maxsize=_QUEUE_SIZE)
        self.last: CaptureUpdate | None = None
        # The running capture started before a change this caller must see.
        self.needs_follow_up = False

    @property
    def finished(self) -> bool:
        return self.last is not None and self.last.final

    def put(self, update: CaptureUpdate) -> None:
        """Queue ``update``, dropping the oldest progress if the reader is behind."""
        if self.finished:
            return
        if self.queue.full():
            self.queue.get_nowait()  # only progress waits here: nothing follows a final one
        self.queue.put_nowait(update)
        self.last = update


class SessionStreams:
    """The capture streams each session holds open on one route."""

    def __init__(self) -> None:
        self._open: Counter[str] = Counter()

    @contextlib.contextmanager
    def hold(self, session_id: str | None) -> Iterator[bool]:
        """Count a stream for ``session_id`` while it's open; ``False`` when it's at its limit.

        A call with no session, e.g. one a route already counted, is never refused here.
        """
        if session_id is None:
            yield True
            return
        if self._open[session_id] >= MAX_STREAMS_PER_SESSION:
            yield False
            return
        self._open[session_id] += 1
        try:
            yield True
        finally:
            self._open[session_id] -= 1
            if not self._open[session_id]:
                del self._open[session_id]


class CaptureHandle:
    """A caller's view of a capture, from :meth:`WorkingCopySnapshots.request_capture`.

    :param subscription: The open subscription, or ``None`` for an answer given at once.
    :param release: Drops the subscription from its checkout.
    """

    def __init__(
        self,
        subscription: Subscription | None,
        release: Callable[[], None] = lambda: None,
        immediate: CaptureUpdate | None = None,
    ) -> None:
        self._subscription = subscription
        self._release = release
        self._immediate = immediate

    async def updates(self) -> AsyncGenerator[CaptureUpdate, None]:
        """The capture's messages until DONE or FAILED, ending within :data:`STREAM_LIMIT_S`.

        The first comes at once, then one per phase and a heartbeat every
        :data:`HEARTBEAT_S`. At the limit the last message repeats the state with
        ``still_running`` set.
        """
        if self._immediate is not None:
            yield self._immediate
            return
        subscription = self._subscription
        assert subscription is not None
        ends = time.monotonic() + STREAM_LIMIT_S
        try:
            while True:
                left = ends - time.monotonic()
                if left <= 0:
                    # What already arrived goes out as it is, the final message included.
                    while not subscription.queue.empty():
                        update = subscription.queue.get_nowait()
                        yield update
                        if update.final:
                            return
                    last = subscription.last
                    if last is not None and not last.final:
                        yield replace(last, still_running=True)
                    return
                try:
                    update = await asyncio.wait_for(
                        subscription.queue.get(), min(HEARTBEAT_S, left)
                    )
                except TimeoutError:
                    # A heartbeat only while nothing is queued: an update that arrived as the
                    # wait ran out is delivered once, from the queue.
                    if (
                        subscription.queue.empty()
                        and subscription.last is not None
                        and time.monotonic() < ends
                    ):
                        yield subscription.last
                    continue
                yield update
                if update.final:
                    return
        finally:
            self.close()

    def close(self) -> None:
        """Stop following; the capture itself runs on."""
        release, self._release = self._release, lambda: None
        release()
