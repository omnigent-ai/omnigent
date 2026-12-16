"""The snapshot page walk: short pages, deleted history and the walk's page budget.

The socket frames only carry these answers; the walk itself is the service-level
behavior, so its bounds are tested here against the real store and service.
"""

from __future__ import annotations

from dataclasses import replace as dataclass_replace

import pytest

from omnigent.server.spaces import _collection_records
from omnigent.spaces.service import SpaceService
from tests.spaces.conftest import ON_PRODUCTION_HANDLES, Fixture
from tests.spaces.test_space_service import publish_board, rpc


def _records(service: SpaceService, app: dict, name: str, limit: int) -> list[dict]:
    return _collection_records(
        service, app["id"], app["published_revision"], name, limit, lambda: True
    )


@ON_PRODUCTION_HANDLES
def test_short_pages_are_followed_up_to_the_requested_limit(spaces: Fixture) -> None:
    service = spaces.service()
    app = publish_board(service)
    bulk = "x" * 26_000  # two of these records exceed one list page's byte budget
    first = rpc(service, app, "create", value={"title": bulk}, operation_id="c1")
    second = rpc(service, app, "create", value={"title": bulk}, operation_id="c2")
    third = rpc(service, app, "create", value={"title": "small"}, operation_id="c3")

    records = _records(service, app, "cards", 2)

    # Each page asks for the remaining allowance, so the limit holds.
    assert records == [
        {"id": first["id"], "version": first["version"]},
        {"id": second["id"], "version": second["version"]},
    ]
    assert third["id"] not in {record["id"] for record in records}


def _board_after_deleted_history(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch, deleted: int
) -> tuple[SpaceService, dict, dict]:
    """A board whose live record follows *deleted* deleted entries, listed two entries per
    page by the scan budget, and that record."""
    from omnigent.spaces import service as service_module

    monkeypatch.setattr(
        service_module,
        "_DATA_STORE_LIMITS",
        dataclass_replace(service_module._DATA_STORE_LIMITS, max_scan_per_list=2),
    )
    service = spaces.service()
    app = publish_board(service)
    for number in range(deleted):
        record = rpc(
            service, app, "create", value={"title": f"Gone {number}"}, operation_id=f"g{number}"
        )
        rpc(
            service,
            app,
            "delete",
            id=record["id"],
            if_version=record["version"],
            operation_id=f"d{number}",
        )
    stays = rpc(service, app, "create", value={"title": "Stays"}, operation_id="c9")
    return service, app, stays


@ON_PRODUCTION_HANDLES
def test_deleted_history_is_walked_to_the_live_records(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, app, stays = _board_after_deleted_history(spaces, monkeypatch, deleted=6)

    # Six deleted entries span three scan-budget pages; the walk follows them all.
    assert _records(service, app, "cards", 10) == [
        {"id": stays["id"], "version": stays["version"]}
    ]


@ON_PRODUCTION_HANDLES
def test_the_walk_stops_at_its_page_budget_and_reports_it(
    spaces: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store import CapacityExceeded

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES", 5)
    service, app, _stays = _board_after_deleted_history(spaces, monkeypatch, deleted=12)

    # Twelve deleted entries take six pages before the live record: past the walk's five.
    with pytest.raises(CapacityExceeded):
        _records(service, app, "cards", 10)
