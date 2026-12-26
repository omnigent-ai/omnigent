"""The UI shard split runs every test once and balances recorded durations."""

from __future__ import annotations

from types import SimpleNamespace

from tests.helpers.ui_shards import balanced_shard


def test_shards_cover_every_test_once_in_collection_order_with_balanced_totals() -> None:
    durations = {"heavy_a": 100.0, "heavy_b": 90.0, "mid": 50.0, "light_a": 10.0, "light_b": 10.0}
    items = [SimpleNamespace(nodeid=nodeid) for nodeid in [*durations, "unrecorded"]]

    shards = [balanced_shard(items, 3, group, durations) for group in (1, 2, 3)]

    assert sorted(item.nodeid for shard in shards for item in shard) == sorted(
        item.nodeid for item in items
    )
    for shard in shards:
        assert shard == [item for item in items if item in shard]
    totals = [sum(durations.get(item.nodeid, 50.0) for item in shard) for shard in shards]
    assert max(totals) - min(totals) <= 30.0
