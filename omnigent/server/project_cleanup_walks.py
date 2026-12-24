"""Request budgets and conservative, replica-local cleanup continuation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.errors import ErrorCode, OmnigentError

# Both descendant and runner-sharing consumers fit in one fresh request budget.
CLEANUP_WALK_MEMBER_CAP = 16
CLEANUP_WALK_PAYLOAD_BYTES = 16 * 1024
CLEANUP_CONSUMER_STATEMENTS_PER_MEMBER = 24


class CleanupCollectionTooLarge(OmnigentError):
    """A cleanup-only walk cannot safely consume this collection."""

    def __init__(self) -> None:
        super().__init__(
            "Session cleanup collection exceeds its safety cap; archive and unfile "
            "the related sessions individually before retrying project cleanup.",
            code=ErrorCode.CONFLICT,
            fields={"cleanup_code": "cleanup_collection_too_large", "retryable": False},
        )


def require_cleanup_collection_size(count: int, payload_bytes: int) -> None:
    if count > CLEANUP_WALK_MEMBER_CAP or payload_bytes > CLEANUP_WALK_PAYLOAD_BYTES:
        raise CleanupCollectionTooLarge


class CleanupPending(Exception):
    """A bounded cleanup walk needs another request."""


@dataclass
class CleanupBudget:
    keys_left: int = 500
    statements_left: int = 1024
    progressed: bool = False
    descendant_snapshots: dict[str, DescendantWalk] = field(default_factory=dict)
    runner_snapshots: dict[str, RunnerStatusWalk] = field(default_factory=dict)

    def reserve_consumer(self, count: int) -> None:
        statements = count * CLEANUP_CONSUMER_STATEMENTS_PER_MEMBER
        if count > self.keys_left or statements > self.statements_left:
            raise CleanupPending
        self.keys_left -= count
        self.statements_left -= statements

    def take(self, maximum: int = 128) -> int:
        if self.keys_left <= 0 or self.statements_left <= 0:
            raise CleanupPending
        self.statements_left -= 1
        limit = min(maximum, self.keys_left)
        self.keys_left -= limit
        return limit

    def read(self, count: int, limit: int) -> None:
        self.keys_left += limit - count
        self.progressed = True


@dataclass
class DescendantWalk:
    pending: list[tuple[str, tuple[int, str] | None]]
    seen: set[str]
    descendants: list[str] = field(default_factory=list)
    complete: bool = False
    payload_bytes: int = 0
    runner_ids: set[str] = field(default_factory=set)


@dataclass
class RunnerStatusWalk:
    after: str | None = None
    statuses: dict[str, str | None] = field(default_factory=dict)
    complete: bool = False
    payload_bytes: int = 0


# Eviction or replica replacement restarts the read; it never certifies teardown.
descendant_walks: WorkspaceScopedCache[str, DescendantWalk] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=1024)
)
runner_status_walks: WorkspaceScopedCache[str, RunnerStatusWalk] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=1024)
)
_cleanup_budget: ContextVar[CleanupBudget | None] = ContextVar("cleanup_budget", default=None)


def discard_cleanup_walks(session_id: str, runner_id: str | None = None) -> None:
    """Invalidate continuation when an archive attempt fails or is undone."""
    walk = descendant_walks.pop(session_id, None)
    if walk is not None:
        for descendant_id in walk.descendants:
            descendant_walks.pop(descendant_id, None)
        for related_runner_id in walk.runner_ids:
            runner_status_walks.pop(related_runner_id, None)
    if runner_id is not None:
        runner_status_walks.pop(runner_id, None)


def current_cleanup_budget() -> CleanupBudget | None:
    return _cleanup_budget.get()


@contextmanager
def cleanup_walk_scope() -> Iterator[CleanupBudget]:
    budget = CleanupBudget()
    token = _cleanup_budget.set(budget)
    try:
        yield budget
    finally:
        # Completed snapshots belong to one attempt, including pauses after preflight.
        for key, walk in budget.descendant_snapshots.items():
            if walk.complete and descendant_walks.get(key) is walk:
                descendant_walks.pop(key, None)
        for key, walk in budget.runner_snapshots.items():
            if walk.complete and runner_status_walks.get(key) is walk:
                runner_status_walks.pop(key, None)
        _cleanup_budget.reset(token)
