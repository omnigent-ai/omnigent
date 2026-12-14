"""The snapshot page walk: short pages, deleted history and the walk's page budget.

The socket frames only carry these answers; the walk itself is the service-level
behavior, so its bounds are tested here against the real store and service.
"""

from __future__ import annotations

from dataclasses import replace as dataclass_replace

import pytest

from omnigent.server.spaces import _collection_records
from omnigent.spaces.service import SpaceService
from tests.spaces.conftest import Fixture, person
from tests.spaces.test_space_service import publish_board, rpc


def _records(service: SpaceService, app: dict, name: str, limit: int) -> list[dict]:
    return _collection_records(
        service, app["id"], app["published_revision"], name, limit, lambda: True
    )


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


def test_deleted_history_is_walked_to_the_live_records(spaces: Fixture) -> None:
    from omnigent.spaces import service as service_module

    original = service_module._DATA_STORE_LIMITS
    service_module._DATA_STORE_LIMITS = dataclass_replace(original, max_scan_per_list=2)
    try:
        service = spaces.service()
        app = publish_board(service)
        gone = [
            rpc(service, app, "create", value={"title": f"Gone {n}"}, operation_id=f"g{n}")
            for n in range(6)
        ]
        stays = rpc(service, app, "create", value={"title": "Stays"}, operation_id="c9")
        for number, record in enumerate(gone):
            rpc(
                service,
                app,
                "delete",
                id=record["id"],
                if_version=record["version"],
                operation_id=f"d{number}",
            )
        records = _records(service, app, "cards", 10)
    finally:
        service_module._DATA_STORE_LIMITS = original

    # Six deleted entries span three scan-budget pages; the walk follows them all.
    assert records == [{"id": stays["id"], "version": stays["version"]}]


def test_the_walk_stops_at_its_page_budget_and_reports_it(spaces: Fixture) -> None:
    from omnigent.server import spaces as spaces_routes
    from omnigent.spaces import service as service_module

    original_limits = service_module._DATA_STORE_LIMITS
    service_module._DATA_STORE_LIMITS = dataclass_replace(original_limits, max_scan_per_list=2)
    monkeypatched = pytest.MonkeyPatch()
    monkeypatched.setattr(spaces_routes, "SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES", 5)
    try:
        service = spaces.service()
        app = publish_board(service)
        for number in range(12):
            record = rpc(
                service,
                app,
                "create",
                value={"title": f"Gone {number}"},
                operation_id=f"g{number}",
            )
            rpc(
                service,
                app,
                "delete",
                id=record["id"],
                if_version=record["version"],
                operation_id=f"d{number}",
            )
        rpc(service, app, "create", value={"title": "Stays"}, operation_id="c9")
        from omnigent.stores.space_store import CapacityExceeded as WalkBudget

        with pytest.raises(WalkBudget) as reported:
            _records(service, app, "cards", 10)
    finally:
        service_module._DATA_STORE_LIMITS = original_limits
        monkeypatched.undo()

    assert isinstance(reported.value, WalkBudget)


def test_a_write_whose_publisher_fails_still_commits_and_persists(spaces: Fixture) -> None:
    # The commit publisher is a caller-supplied callback: one that fails after the record
    # is committed cannot undo the write, and the next read still answers it.
    from tests.spaces.conftest import SpaceViewer

    pushed: list[str] = []

    def failing_push(space_id: str, scope: str, change: dict, user_id: str) -> None:
        pushed.append(change["id"])
        raise RuntimeError("push unavailable")

    service = SpaceService(
        spaces.store,
        spaces.access,
        SpaceViewer(person(1)),
        None,
        publish=failing_push,
    )
    app = publish_board(service)
    created = rpc(service, app, "create", value={"title": "Ship"}, operation_id="c1")

    assert pushed == [created["id"]]
    assert rpc(service, app, "get", id=created["id"])["value"] == {"title": "Ship"}
