"""Split the UI suite into CI shards of similar recorded duration."""

from __future__ import annotations

import heapq
import json
import statistics
from collections.abc import Sequence
from pathlib import Path
from typing import TypeVar

import pytest

DURATIONS_PATH = Path(__file__).resolve().parents[1] / "e2e_ui" / "shard_durations.json"

ItemT = TypeVar("ItemT", bound=pytest.Item)


def load_durations(path: Path = DURATIONS_PATH) -> dict[str, float]:
    """
    Read recorded per-test seconds keyed by node ID.

    :param path: JSON object mapping node IDs to seconds.
    :returns: The recorded durations, or an empty mapping when the file is missing.
    """
    if not path.is_file():
        return {}
    return json.loads(path.read_text())


def balanced_shard(
    items: Sequence[ItemT], splits: int, group: int, durations: dict[str, float]
) -> list[ItemT]:
    """
    Select one shard of a longest-first greedy split by recorded duration.

    Tests without a recorded duration count as the median recorded test. Every
    shard computes the same split from the same collection, and the selected
    tests keep their collection order.

    :param items: Collected tests, in the same order on every shard.
    :param splits: Total number of shards.
    :param group: 1-indexed shard to select.
    :param durations: Recorded seconds keyed by node ID.
    :returns: The tests assigned to ``group``.
    """
    default = statistics.median(durations.values()) if durations else 1.0
    costs = [durations.get(item.nodeid, default) for item in items]
    loads = [(0.0, shard) for shard in range(splits)]
    selected: set[int] = set()
    for index in sorted(range(len(items)), key=lambda index: -costs[index]):
        load, shard = heapq.heappop(loads)
        if shard == group - 1:
            selected.add(index)
        heapq.heappush(loads, (load + costs[index], shard))
    return [item for index, item in enumerate(items) if index in selected]
