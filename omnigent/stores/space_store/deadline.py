"""The time bound on one Space write, checked before each file it creates.

A write runs under a fence: a monotonic deadline and, when the owner cache is on, a check that this
process still owns the space. Before each file create the fence is checked, and a write past its
deadline, or one whose ownership has moved, stops with :class:`WriteDeadlineExceeded` without
creating more files. Files already created stay, as with any partial write.

The owner's grace period must be longer than the deadline plus a margin, so a write accepted by a
former owner has finished or stopped before a new owner trusts its cache.

The check runs before the commit (the replace or link), not inside the storage call. A call already
past that check is not fenced across processes: the guarantee is time-bounded, not a fence.

Together with the owner cache's max age (a cached entry is refilled from the store once it is older
than that), this bounds staleness: a write from another process, or a former owner's write that
paused past the grace, is seen by the owner within the max age, not indefinitely.
"""

from __future__ import annotations

import contextlib
import contextvars
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Final

from omnigent.stores.space_store import StoreError

__all__ = [
    "WRITE_DEADLINE_MARGIN_SECONDS",
    "WriteDeadlineExceeded",
    "check_write_fence",
    "fences_another_space",
    "now",
    "unfenced",
    "write_fence",
]

# The time a grace period must exceed the write deadline by, for scheduling slack.
WRITE_DEADLINE_MARGIN_SECONDS: Final = 5.0


class WriteDeadlineExceeded(StoreError):
    """A write stopped before creating another file: its deadline passed, or ownership moved or
    is not known.

    The write may be retried. Files it already created stay in place. :attr:`reason` is
    ``"deadline"``, ``"moved"`` or ``"ownership_unknown"``.
    """

    def __init__(self, message: str, *, reason: str = "deadline") -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class _Fence:
    deadline: float
    # Only True (current ownership confirmed) lets the write go on; False and None refuse it.
    still_owned: Callable[[], bool | None] | None
    # The one space the request was admitted for, or None for a request admitted for none.
    space_id: str | None = None


_fence: contextvars.ContextVar[_Fence | None] = contextvars.ContextVar(
    "space_write_fence", default=None
)


def now() -> float:
    """The monotonic time a write's deadline is measured on; a request takes it when admitted."""
    return time.monotonic()


@contextlib.contextmanager
def write_fence(
    seconds: float,
    still_owned: Callable[[], bool | None] | None = None,
    *,
    admitted_at: float | None = None,
    space_id: str | None = None,
) -> Iterator[None]:
    """Run the enclosed write under a deadline *seconds* after *admitted_at* (now, if omitted),
    and the ownership check of *space_id*, the space the request was admitted for."""
    start = now() if admitted_at is None else admitted_at
    token = _fence.set(_Fence(start + seconds, still_owned, space_id))
    try:
        yield
    finally:
        _fence.reset(token)


@contextlib.contextmanager
def unfenced() -> Iterator[None]:
    """Run the enclosed work with no deadline or ownership check: deletions that undo a failed
    write, and owner-index bookkeeping that is not one space's data."""
    token = _fence.set(None)
    try:
        yield
    finally:
        _fence.reset(token)


def fences_another_space(space_id: str) -> bool:
    """Whether a fence is in force that was admitted for a space other than *space_id*. Its
    ownership check is that other space's, so a write to *space_id* under it would bypass
    *space_id*'s own owner: the caller leaves that write to a request admitted for it."""
    fence = _fence.get()
    return fence is not None and fence.space_id != space_id


def check_write_fence() -> None:
    """Raise :class:`WriteDeadlineExceeded` if the enclosing write is past its deadline, or its
    ownership is not confirmed current. Does nothing outside a fence."""
    fence = _fence.get()
    if fence is None:
        return
    if time.monotonic() > fence.deadline:
        raise WriteDeadlineExceeded("The write passed its time limit; retry it")
    if fence.still_owned is None:
        return
    owned = fence.still_owned()
    if owned is None:
        raise WriteDeadlineExceeded(
            "Ownership of this space is not known right now; retry shortly",
            reason="ownership_unknown",
        )
    if owned is not True:
        raise WriteDeadlineExceeded(
            "This space moved to another replica; retry the write", reason="moved"
        )
