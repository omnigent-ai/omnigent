"""Request budgets and conservative, replica-local cleanup continuation."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache


class CleanupPending(Exception):
    """A bounded cleanup walk needs another request."""


@dataclass
class CleanupBudget:
    keys_left: int = 500
    statements_left: int = 1024
    progressed: bool = False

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


@dataclass
class RunnerStatusWalk:
    after: str | None = None
    statuses: dict[str, str | None] = field(default_factory=dict)
    complete: bool = False


# Eviction or replica replacement restarts the read; it never certifies teardown.
descendant_walks: WorkspaceScopedCache[str, DescendantWalk] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=1024)
)
runner_status_walks: WorkspaceScopedCache[str, RunnerStatusWalk] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=1024)
)
_cleanup_budget: ContextVar[CleanupBudget | None] = ContextVar("cleanup_budget", default=None)


def current_cleanup_budget() -> CleanupBudget | None:
    return _cleanup_budget.get()


@contextmanager
def cleanup_walk_scope() -> Iterator[CleanupBudget]:
    budget = CleanupBudget()
    token = _cleanup_budget.set(budget)
    try:
        yield budget
    finally:
        _cleanup_budget.reset(token)
