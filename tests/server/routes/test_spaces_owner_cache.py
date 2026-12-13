"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.spaces import SPACE_UPDATES_MAX_IDS_PER_COLLECTION
from omnigent.spaces.ownership import SpaceOwnership
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.routes.test_spaces_routes import ALICE, BOB, _as, _published, _rpc
from tests.spaces.grant_store import SpaceGrantStore

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_flag_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    # Most cases exercise the cache right after the flag is on; the warm-up has its own test.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)


@pytest.fixture()
def stores(db_uri: str, tmp_path: Path) -> SimpleNamespace:
    permissions = SpaceGrantStore(db_uri)
    for user in (ALICE, "bob@example.com"):
        permissions.ensure_user(user)
    return SimpleNamespace(
        db_uri=db_uri,
        conversations=SqlAlchemyConversationStore(db_uri),
        permissions=permissions,
        spaces=LocalSpaceStore(str(tmp_path / "spaces")),
    )


_ROUTING_KEY = re.compile(r"[0-9a-f]{32}")


class _Ownership(SpaceOwnership):
    def __init__(self, answer: bool | None, epoch: int | None = 1) -> None:
        self.answer = answer
        self.epoch = epoch
        self.asked: list[str] = []

    def owns(self, space_id: str) -> bool | None:
        self.asked.append(space_id)
        return self.answer

    def cache_epoch(self) -> int | None:
        return self.epoch


def _app(
    stores: SimpleNamespace,
    tmp_path: Path,
    *,
    features: str,
    ownership: SpaceOwnership | None = None,
) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(stores.db_uri),
        file_store=SqlAlchemyFileStore(stores.db_uri),
        conversation_store=stores.conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=stores.permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        space_store=stores.spaces,
        space_ownership=ownership,
    )


@pytest_asyncio.fixture()
async def owned_client(stores: SimpleNamespace, tmp_path: Path):
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache")
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


async def test_the_owner_cache_adds_a_routing_key_to_space_responses(
    owned_client: httpx.AsyncClient,
) -> None:
    space = await _published(owned_client)
    base = f"/v1/spaces/{space['id']}"

    metadata = await owned_client.get(base, headers=_as(ALICE))
    rpc = await owned_client.post(f"{base}/rpc", json=_rpc(space, "list"), headers=_as(ALICE))

    assert metadata.status_code == 200, metadata.text
    assert rpc.status_code == 200, rpc.text
    assert _ROUTING_KEY.fullmatch(metadata.json()["routing_key"])
    assert rpc.json()["routing_key"] == metadata.json()["routing_key"]
    assert rpc.json()["result"]["items"] == []


async def test_the_owner_cache_reads_and_writes_match_the_store(
    owned_client: httpx.AsyncClient,
) -> None:
    space = await _published(owned_client)
    base = f"/v1/spaces/{space['id']}"

    created = await owned_client.post(
        f"{base}/rpc",
        json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
        headers=_as(ALICE),
    )
    record = created.json()["result"]
    fetched = await owned_client.post(
        f"{base}/rpc", json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
    )
    listed = await owned_client.post(f"{base}/rpc", json=_rpc(space, "list"), headers=_as(ALICE))

    assert created.status_code == 200, created.text
    assert fetched.json()["result"]["value"] == {"title": "Ship"}
    assert [item["id"] for item in listed.json()["result"]["items"]] == [record["id"]]


async def test_without_the_feature_responses_carry_no_routing_key(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, features="spaces"))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        metadata = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
        rpc = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )

    assert "routing_key" not in metadata.json()
    assert "routing_key" not in rpc.json()


REFUSAL_GRID = [
    # (ownership answer, request kind, status, error code or detail reason)
    pytest.param(False, "rpc-list", 400, "wrong_replica", id="not-owner-rpc-read"),
    pytest.param(False, "metadata", 400, "wrong_replica", id="not-owner-metadata-read"),
    pytest.param(None, "rpc-list", 200, None, id="unknown-rpc-read"),
    pytest.param(None, "rpc-create", 503, "ownership_unknown", id="unknown-rpc-write"),
    pytest.param(None, "metadata", 200, None, id="unknown-metadata-read"),
    pytest.param(True, "rpc-create", 200, None, id="owned-rpc-write"),
]


@pytest.mark.parametrize(("answer", "kind", "status", "refusal"), REFUSAL_GRID)
async def test_each_request_kind_meets_its_ownership_answer_with_its_refusal(
    stores: SimpleNamespace, tmp_path: Path, answer, kind: str, status: int, refusal: str | None
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        owner.answer = answer
        if kind == "metadata":
            response = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
        elif kind == "rpc-list":
            response = await client.post(
                f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
            )
        else:
            response = await client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
                headers=_as(ALICE),
            )

    assert response.status_code == status, response.text
    if refusal == "wrong_replica":
        error = response.json()["error"]
        assert error["code"] == "wrong_replica"
        assert _ROUTING_KEY.fullmatch(error["details"]["routing_key"])
    elif refusal is not None:
        assert response.json()["error"]["details"]["reason"] == refusal
        assert response.json()["error"]["details"]["retryable"] is True


async def test_an_owner_refusal_names_the_key_the_deployment_computes(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    class _Scoped(SpaceOwnership):
        def owns(self, space_id: str) -> bool | None:
            return False

        def routing_key(self, workspace_id: str | None, space_id: str) -> str:
            return "f" * 32

    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=_Scoped())
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v1/spaces/" + "a" * 32, headers=_as(ALICE))

    assert response.status_code == 400
    assert response.json()["error"]["details"] == {"routing_key": "f" * 32}


async def test_turning_the_cache_off_or_losing_ownership_never_leaves_a_stale_read(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    transport = httpx.ASGITransport(app=app)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"

        async def call(method: str, **params: Any) -> dict:
            response = await client.post(
                f"{base}/rpc", json=_rpc(space, method, **params), headers=_as(ALICE)
            )
            assert response.status_code == 200, response.text
            return response.json()["result"]

        first = await call("create", value={"title": "v1"}, operation_id="c1")
        assert (await call("get", id=first["id"]))["value"] == {"title": "v1"}  # warm

        app.state.feature_flags = off
        second = await call(
            "replace",
            id=first["id"],
            if_version=first["version"],
            value={"title": "v2"},
            operation_id="r1",
        )
        app.state.feature_flags = on
        assert (await call("get", id=first["id"]))["value"] == {"title": "v2"}

        owner.answer = None
        refused = await client.post(
            f"{base}/rpc",
            json=_rpc(
                space,
                "replace",
                id=first["id"],
                if_version=second["version"],
                value={"title": "v3"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert refused.status_code == 503, refused.text
        owner.answer = True
        fetched = await call("get", id=first["id"])
        assert fetched["value"] == {"title": "v2"}
        assert fetched["version"] == second["version"]


async def test_the_off_path_makes_no_ownership_call(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Work budget with the feature off: no ownership lookup and no cache work at all, while the
    # writes and reads still return what they store.
    from omnigent.stores.space_store import cache as cache_module

    cache_calls: list[str] = []
    for name in ("drop_space", "files", "get", "put", "set_epoch", "drop_all"):
        original = getattr(cache_module.SpaceCache, name)

        def counted(self, *arguments, _name=name, _original=original, **keywords):  # type: ignore[no-untyped-def]
            cache_calls.append(_name)
            return _original(self, *arguments, **keywords)

        monkeypatch.setattr(cache_module.SpaceCache, name, counted)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        replaced = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        listed = await client.post(base, json=_rpc(space, "list"), headers=_as(ALICE))

    assert readback.json()["result"]["value"] == {"title": "v2"}
    assert [item["id"] for item in listed.json()["result"]["items"]] == [record["id"]]
    assert owner.asked == []
    assert cache_calls == []


async def test_a_refusal_drops_the_cache_off_the_event_loop(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    drops: list[bool] = []
    completed: list[str] = []
    real_drop = SpaceCache.drop_space

    def slow_drop(self: SpaceCache, space_id: str) -> None:
        # The real invalidation runs; only its wait for the cache lock is simulated.
        drops.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.3)
        real_drop(self, space_id)
        completed.append(space_id)

    monkeypatch.setattr(SpaceCache, "drop_space", slow_drop)
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        owner.answer = False
        task = asyncio.create_task(ticker())
        try:
            response = await asyncio.wait_for(
                client.post(
                    f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
                ),
                timeout=10,
            )
        finally:
            task.cancel()

    assert response.status_code == 400
    assert drops == [False]
    assert completed == [space["id"]]  # the real invalidation finished before the refusal
    assert ticks >= 5


_CARDS_SCHEMA = {"cards": {"type": "object", "properties": {"title": {"type": "string"}}}}
_TWO_COLLECTIONS_SCHEMA = {
    "cards": {"type": "object", "properties": {"title": {"type": "string"}}},
    "notes": {"type": "object", "properties": {"title": {"type": "string"}}},
}


def _published_sync(client: TestClient, schema: dict | None = None) -> dict:
    created = client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    assert created.status_code == 201, created.text
    space = created.json()
    revision = client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": schema or _CARDS_SCHEMA,
            "actions": [],
        },
        headers=_as(ALICE),
    )
    assert revision.status_code == 201, revision.text
    published = client.post(
        f"/v1/spaces/{space['id']}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    return published.json()


def _socket_path(space: dict) -> str:
    return f"/v1/spaces/{space['id']}/updates"


def _subscribe(space: dict, limit: int = 10, collections: list[str] | None = None) -> dict:
    names = collections or ["cards"]
    return {
        "type": "subscribe",
        "revision_id": space["published_revision"],
        "collections": [{"name": name, "limit": limit} for name in names],
    }


@contextlib.contextmanager
def _client_for(stores: SimpleNamespace, tmp_path: Path, **overrides: Any) -> Iterator[TestClient]:
    """A test client without the app lifespan, which these routes do not need."""
    yield TestClient(_app(stores, tmp_path, **overrides))


@contextlib.contextmanager
def _one_loop_client(
    stores: SimpleNamespace, tmp_path: Path, **overrides: Any
) -> Iterator[TestClient]:
    """A test client whose requests and websockets share one loop, as one server serves them."""
    import anyio

    with anyio.from_thread.start_blocking_portal() as portal:
        client = TestClient(_app(stores, tmp_path, **overrides))
        client.portal = portal
        yield client


def _create(
    client: TestClient, space: dict, title: str, operation: str, collection: str = "cards"
) -> dict:
    response = client.post(
        f"/v1/spaces/{space['id']}/rpc",
        json=_rpc(
            space, "create", collection=collection, value={"title": title}, operation_id=operation
        ),
        headers=_as(ALICE),
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_the_socket_is_closed_with_4404_while_the_feature_is_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(stores, tmp_path, features="spaces") as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()

    assert closed.value.code == 4404


def test_a_subscribe_gets_a_snapshot_of_the_listed_records_then_the_pushed_write(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        first = _create(client, space, "Ship", "c1")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()
            second = _create(client, space, "Next", "c2")
            pushed = socket.receive_json()

    assert snapshot["type"] == "snapshot"
    assert "cursor" not in snapshot and "resync" not in snapshot
    assert snapshot["collections"]["cards"] == [{"id": first["id"], "version": first["version"]}]
    assert pushed["seq"] > snapshot["seq"]
    assert pushed["type"] == "changed" and pushed["scope"] == "shared"
    assert pushed["changed"]["cards"] == [
        {"id": second["id"], "version": second["version"], "deleted": False}
    ]


def test_a_later_subscribe_replaces_the_set_and_is_answered_with_its_own_snapshot(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        for number in range(3):
            _create(client, space, f"Card {number}", f"c{number}")
        _create(client, space, "A note", "n1", collection="notes")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space, limit=10, collections=["cards"]))
            first = socket.receive_json()
            socket.send_json(_subscribe(space, limit=1, collections=["notes"]))
            second = socket.receive_json()
            _create(client, space, "After", "c9")
            _create(client, space, "A later note", "n2", collection="notes")
            pushed = socket.receive_json()

    assert len(first["collections"]["cards"]) == 3
    assert second["type"] == "snapshot" and len(second["collections"]["notes"]) == 1
    # The replaced set watches notes only, so the cards write is not pushed but the note is.
    assert pushed["type"] == "changed"
    assert list(pushed["changed"]) == ["notes"]


def test_changes_committed_during_a_snapshot_are_sent_after_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.stores.space_store.local import LocalSpaceFiles

    original_read = LocalSpaceFiles.read_json
    listing = threading.Event()
    release = threading.Event()

    def held_read(self, path: str) -> dict:
        if "cards" in path and not listing.is_set():
            # The snapshot's first storage read of the collection; the real read is held.
            listing.set()
            release.wait(10)
        return original_read(self, path)

    monkeypatch.setattr(LocalSpaceFiles, "read_json", held_read)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert listing.wait(10)
            _create(client, space, "During", "c1")
            release.set()
            first = socket.receive_json()
            second = socket.receive_json()

    assert first["type"] == "snapshot"
    assert second["type"] == "changed"


def test_turning_the_feature_off_closes_a_live_socket_with_4404(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                socket.receive_json()
                client.app.state.feature_flags = off
                socket.receive_json()
        client.app.state.feature_flags = on

    assert closed.value.code == 4404


def _short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    # A handover the tests can step through: a 1 s grace over a 0.5 s write deadline.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_WRITE_DEADLINE_SECONDS", 0.5)
    monkeypatch.setattr(spaces_routes, "WRITE_DEADLINE_MARGIN_SECONDS", 0.0)
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_GRACE_SECONDS", 1.0)


def test_a_snapshot_lists_records_one_page_cannot_hold(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        bulk = "x" * 26_000  # two of these records exceed one list page's byte budget
        first = _create(client, space, bulk, "c1")
        second = _create(client, space, bulk, "c2")
        third = _create(client, space, "Small", "c3")  # fits on the second page
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space, limit=2))
            snapshot = socket.receive_json()

    assert snapshot["type"] == "snapshot"
    # The second page asks for the remaining allowance only, so the limit holds.
    assert snapshot["collections"]["cards"] == [
        {"id": first["id"], "version": first["version"]},
        {"id": second["id"], "version": second["version"]},
    ]
    assert third["id"] not in {record["id"] for record in snapshot["collections"]["cards"]}


def test_a_snapshot_lists_records_behind_a_page_of_deleted_entries(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace as dataclass_replace

    from omnigent.spaces import service as service_module

    monkeypatch.setattr(
        service_module,
        "_DATA_STORE_LIMITS",
        dataclass_replace(service_module._DATA_STORE_LIMITS, max_scan_per_list=2),
    )
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        gone = [_create(client, space, f"Gone {number}", f"g{number}") for number in range(6)]
        stays = _create(client, space, "Stays", "c9")
        for record, operation in (
            (gone_record, f"d{number}") for number, gone_record in enumerate(gone)
        ):
            deleted = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "delete",
                    id=record["id"],
                    if_version=record["version"],
                    operation_id=operation,
                ),
                headers=_as(ALICE),
            )
            assert deleted.status_code == 200, deleted.text
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()

    # Six deleted entries span three scan-budget pages; the snapshot follows them all.
    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": stays["id"], "version": stays["version"]}]


def test_a_collection_with_too_much_history_for_the_snapshot_walk_is_reported(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace as dataclass_replace

    from omnigent.spaces import service as service_module

    monkeypatch.setattr(
        service_module,
        "_DATA_STORE_LIMITS",
        dataclass_replace(service_module._DATA_STORE_LIMITS, max_scan_per_list=2),
    )
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES", 5)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        # Create/delete cycles grow the order beyond any live record count.
        for number in range(12):
            record = _create(client, space, f"Gone {number}", f"g{number}")
            deleted = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "delete",
                    id=record["id"],
                    if_version=record["version"],
                    operation_id=f"d{number}",
                ),
                headers=_as(ALICE),
            )
            assert deleted.status_code == 200, deleted.text
        _create(client, space, "Stays", "c9")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()

    # The walk stops at its page budget and says so, instead of reading unbounded history.
    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"] == {}
    assert snapshot["errors"] == {"cards": "CapacityExceeded"}


def test_an_overflowing_collection_is_reconciled_with_a_snapshot(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from starlette.websockets import WebSocket

    held = threading.Event()
    release = threading.Event()
    original_send = WebSocket.send
    sends = [0]

    async def held_send(self: WebSocket, message: dict) -> None:
        if message.get("type") == "websocket.send":
            sends[0] += 1
            if sends[0] == 2:
                # Hold the first changed frame, so later changes accumulate in the ring.
                held.set()
                await asyncio.to_thread(release.wait, 30)
        await original_send(self, message)

    monkeypatch.setattr(WebSocket, "send", held_send)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        records = [_create(client, space, f"Card {number}", f"c{number}") for number in range(3)]
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space, limit=3))
            assert socket.receive_json()["type"] == "snapshot"
            # More changes than one frame may carry, all below the ring's capacity.
            for number in range(3, 3 + SPACE_UPDATES_MAX_IDS_PER_COLLECTION + 60):
                records.append(_create(client, space, f"Card {number}", f"c{number}"))
            assert held.wait(30)
            release.set()
            overflowed = None
            while overflowed is None:
                frame = socket.receive_json()
                if frame["type"] == "changed" and "cards" not in frame["changed"]:
                    # The overflowing collection is omitted from the changed frame...
                    overflowed = frame
            assert overflowed["resync"] is True
            # ...and reconciled with the snapshot the client already understands.
            reconciled = socket.receive_json()
            assert reconciled["type"] == "snapshot"
            assert reconciled["collections"]["cards"] == [
                {"id": record["id"], "version": record["version"]} for record in records[:3]
            ]


def test_a_stream_snapshot_waits_out_the_grace_without_an_epoch(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_grace(monkeypatch)
    owner = _Ownership(True, epoch=None)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        owner.notify_acquired(space["id"])
        started = time.monotonic()
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()
        # Without an epoch the decision cannot be marked warming, so readiness gates on the
        # grace alone: a former owner's in-flight write has stopped before the snapshot.
        assert time.monotonic() - started >= 0.5

    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]


def test_a_socket_from_unknown_ownership_is_rechecked_when_the_space_is_acquired(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _short_grace(monkeypatch)
    owner = _Ownership(True, epoch=None)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        owner.answer = None  # ownership can no longer be told
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            owner.answer = True
            owner.notify_acquired(space["id"])
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
        assert closed.value.code == 4409
        # The re-subscribing socket waits out the grace, then sees the current records.
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
            again.send_json(_subscribe(space))
            snapshot = again.receive_json()

    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]


def test_a_new_subscriber_who_cannot_read_is_answered_like_a_missing_space(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)  # ALICE's private space
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as socket:
                socket.send_json(_subscribe(space))
                socket.receive_json()

    assert closed.value.code == 4404


def test_turning_the_feature_off_stops_a_snapshot_between_its_collections(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    from omnigent.stores.space_store.local import LocalSpaceFiles

    reads: list[str] = []
    listing = threading.Event()
    release = threading.Event()
    original_read = LocalSpaceFiles.read_json

    def held_read(self, path: str) -> dict:
        if "cards" in path and not listing.is_set():
            # The snapshot's first storage read of the collection; the real read is held.
            listing.set()
            release.wait(10)
        reads.append(path)
        return original_read(self, path)

    monkeypatch.setattr(LocalSpaceFiles, "read_json", held_read)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        _create(client, space, "A note", "n1", collection="notes")
        reads.clear()
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space, collections=["cards", "notes"]))
                assert listing.wait(10)
                client.app.state.feature_flags = off
                release.set()
                socket.receive_json()

    assert closed.value.code == 4404
    # The disable reached the load between its collections: notes was never read.
    assert not any("notes" in path for path in reads)


def test_a_write_that_outlives_the_feature_turning_off_pushes_nothing(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    from omnigent.runtime.space_data_stream import SpaceUpdateHub
    from omnigent.stores.space_store.local import LocalSpaceFiles

    published: list[str] = []
    original_publish = SpaceUpdateHub.publish

    def counting_publish(self: SpaceUpdateHub, space_id: str, *args: Any) -> None:
        published.append(space_id)
        return original_publish(self, space_id, *args)

    monkeypatch.setattr(SpaceUpdateHub, "publish", counting_publish)
    apps: dict[str, TestClient] = {}
    armed = {"on": True}
    original_write = LocalSpaceFiles.create_json

    def flipping_write(self, path: str, value: dict) -> None:
        if "cards" in path and armed["on"]:
            # The request was accepted while the feature was on; it goes off mid-write.
            armed["on"] = False
            apps["client"].app.state.feature_flags = off
        return original_write(self, path, value)

    monkeypatch.setattr(LocalSpaceFiles, "create_json", flipping_write)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        apps["client"] = client
        space = _published_sync(client)
        published.clear()
        created = client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "Committed"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        assert created.status_code == 200, created.text

    # The write committed, but its change reached no hub.
    assert published == []


def test_a_heartbeat_frame_does_no_store_io(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store.local import LocalSpaceFiles

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.05)
    reads: list[str] = []
    writes: list[str] = []
    original_read = LocalSpaceFiles.read_json
    original_write = LocalSpaceFiles.create_json

    def counting_read(self, path: str) -> dict:
        reads.append(path)
        return original_read(self, path)

    def counting_write(self, path: str, value: dict) -> None:
        writes.append(path)
        original_write(self, path, value)

    monkeypatch.setattr(LocalSpaceFiles, "read_json", counting_read)
    monkeypatch.setattr(LocalSpaceFiles, "create_json", counting_write)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["type"] == "snapshot"
            # The load's lazy state writes settle during the first heartbeat's interval.
            assert socket.receive_json()["type"] == "heartbeat"
            reads.clear()
            writes.clear()
            assert socket.receive_json()["type"] == "heartbeat"

    assert reads == []
    assert writes == []


def test_concurrent_subscribers_with_one_set_share_a_single_snapshot_load(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.spaces.documents import ImmutableDocumentStore

    listed: list[str] = []
    first = threading.Event()
    release = threading.Event()
    original_list = ImmutableDocumentStore.list

    def shared_list(  # type: ignore[no-untyped-def]
        self, collection, limit=100, cursor=None, *, bulk=False
    ):
        if collection == "cards" and not first.is_set():
            # The first subscriber's load is held while the second one subscribes.
            first.set()
            release.wait(10)
        listed.append(collection)
        return original_list(self, collection, limit, cursor, bulk=bulk)

    monkeypatch.setattr(ImmutableDocumentStore, "list", shared_list)
    from omnigent.server import spaces as spaces_routes

    joined = threading.Event()
    single_flight_calls = [0]
    original_single_flight = spaces_routes._single_flight

    def counting_single_flight(inflight, key, load):  # type: ignore[no-untyped-def]
        task = original_single_flight(inflight, key, load)
        single_flight_calls[0] += 1
        if single_flight_calls[0] == 2:
            # The second subscriber reached the shared load: it joins the first's task.
            joined.set()
        return task

    monkeypatch.setattr(spaces_routes, "_single_flight", counting_single_flight)
    # One loop serves both sockets: the shared load is a task on it, which separate test
    # portals would not be able to await.
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as one:
            one.send_json(_subscribe(space))
            assert first.wait(10)
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as two:
                two.send_json(_subscribe(space))
                # Release only once the second subscriber has provably joined the load.
                assert joined.wait(10)
                release.set()
                first_snapshot = one.receive_json()
                second_snapshot = two.receive_json()

    assert first_snapshot["type"] == "snapshot"
    assert second_snapshot["type"] == "snapshot"
    assert first_snapshot["collections"] == second_snapshot["collections"]
    assert first_snapshot["collections"]["cards"] == [
        {"id": record["id"], "version": record["version"]}
    ]
    assert listed.count("cards") == 1


@pytest.mark.parametrize("refusal", ["bytes", "utf8", "items"])
def test_an_oversized_subscribe_is_refused(
    stores: SimpleNamespace, tmp_path: Path, refusal: str
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        message: dict | str = {
            "type": "subscribe",
            "revision_id": space["published_revision"],
            "collections": [{"name": "cards", "limit": 10}],
        }
        if refusal == "bytes":
            message = "x" * 5000
        elif refusal == "utf8":
            # Under the character bound but over the byte one.
            message = "é" * 3000
        elif refusal == "items":
            message["collections"] = [
                {"name": name, "limit": 500} for name in ("cards", "notes") for _ in range(10)
            ]
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_text(message if isinstance(message, str) else json.dumps(message))
                socket.receive_json()

    assert closed.value.code == 1009


def test_a_refused_handshake_is_closed_with_4409_and_the_routing_key(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        owner.answer = False
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()

    assert closed.value.code == 4409
    assert _ROUTING_KEY.fullmatch(closed.value.reason)


def test_a_write_succeeds_when_its_push_fails(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime.space_data_stream import SpaceUpdateHub

    original_publish = SpaceUpdateHub.publish

    def failing_after_delivery(self: SpaceUpdateHub, *args: Any) -> None:
        # The hub's real publish runs; the fault surfaces after it, as a failing
        # publisher would, and the write's own commit must still stand.
        original_publish(self, *args)
        raise RuntimeError("push unavailable")

    monkeypatch.setattr(SpaceUpdateHub, "publish", failing_after_delivery)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            socket.receive_json()
            response = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
                headers=_as(ALICE),
            )
            assert response.status_code == 200, response.text
            fetched = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "get", id=response.json()["result"]["id"]),
                headers=_as(ALICE),
            )

    # The write committed and persists, even though its push never left the hub.
    assert fetched.json()["result"]["value"] == {"title": "Ship"}


def test_a_malformed_space_id_never_reaches_the_ownership_provider(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    client = TestClient(
        _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    response = client.get("/v1/spaces/not%20a%20space!", headers=_as(ALICE))

    assert response.status_code == 404
    assert owner.asked == []


async def test_a_newly_acquired_space_is_served_uncached_until_its_grace_period_passes(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_monotonic = time.monotonic
    offset = [0.0]
    # The router reads the clock when it is built, so the offset applies from here on.
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + offset[0])
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        owner.notify_acquired(space["id"])
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text

        # Inside the grace period the warm v1 in the owner's cache is not served.
        during = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert during.json()["result"]["value"] == {"title": "v2"}

        offset[0] += 46
        after = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert after.json()["result"]["value"] == {"title": "v2"}


async def test_a_warm_list_and_get_read_no_setup_or_data_files(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore

    reads: list[str] = []
    for name in ("read_json", "list_paths", "list_page"):
        original = getattr(LocalSpaceFiles, name)

        def counted(self, *args, _original=original, _name=name, **kwargs):  # type: ignore[no-untyped-def]
            reads.append(f"{_name}:{args[0] if args else kwargs}")
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(LocalSpaceFiles, name, counted)
    store_reads: list[str] = []
    original_get = LocalSpaceStore.get

    def counted_get(self, space_id):  # type: ignore[no-untyped-def]
        store_reads.append(space_id)
        return original_get(self, space_id)

    monkeypatch.setattr(LocalSpaceStore, "get", counted_get)
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        created = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record_id = created.json()["result"]["id"]
        for method, params in (("list", {}), ("get", {"id": record_id})):
            await client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, method, **params),
                headers=_as(ALICE),
            )

        reads.clear()
        store_reads.clear()
        listed = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )
        fetched = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "get", id=record_id),
            headers=_as(ALICE),
        )

    assert [item["id"] for item in listed.json()["result"]["items"]] == [record_id]
    assert fetched.json()["result"]["value"] == {"title": "Ship"}
    assert reads == []
    assert store_reads == []


async def test_a_publish_is_seen_at_once_through_the_owner_cache(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        before = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
        revision = await client.post(
            f"/v1/spaces/{space['id']}/revisions",
            json={
                "html": "<main>Board v2</main>",
                "sdk_version": 1,
                "capabilities": ["data.read", "data.write"],
                "collections": {
                    "cards": {"type": "object", "properties": {"title": {"type": "string"}}}
                },
                "actions": [],
            },
            headers=_as(ALICE),
        )
        published = await client.post(
            f"/v1/spaces/{space['id']}/publish",
            json={"revision_id": revision.json()["id"], "if_version": before.json()["version"]},
            headers=_as(ALICE),
        )
        after = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))

    assert published.status_code == 200, published.text
    assert before.json()["published_revision"] == space["published_revision"]
    assert after.json()["published_revision"] == revision.json()["id"]
    assert after.json()["version"] != before.json()["version"]


async def test_losing_ownership_drops_the_space_from_the_owner_cache(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        # Another replica changes the record while this one is not the owner.
        owner.notify_lost(space["id"])
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text

        owner.notify_acquired(space["id"])
        fetched = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
    assert fetched.json()["result"]["value"] == {"title": "v2"}


async def test_a_conditionally_deleted_draft_is_not_served_from_the_owner_cache(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/spaces", json={"name": "Draft"}, headers=_as(ALICE))
        space_id = created.json()["id"]
        warm = await client.get(f"/v1/spaces/{space_id}", headers=_as(ALICE))
        deleted = await client.delete(f"/v1/spaces/{space_id}?if_unbuilt=true", headers=_as(ALICE))
        after = await client.get(f"/v1/spaces/{space_id}", headers=_as(ALICE))

    assert warm.status_code == 200
    assert deleted.json()["deleted"] is True
    assert after.status_code == 404


async def test_an_old_catch_up_does_not_end_a_newer_acquisitions_grace_period(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from omnigent.spaces import changes as changes_module

    real_monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + offset[0])
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    reading = threading.Event()
    release = threading.Event()
    original_read = changes_module.ChangeLog.read

    def held_read(self, after):  # type: ignore[no-untyped-def]
        if not reading.is_set():
            reading.set()
            release.wait(10)
        return original_read(self, after)

    monkeypatch.setattr(changes_module.ChangeLog, "read", held_read)
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        owner.notify_acquired(space["id"])
        offset[0] += 46
        catching = asyncio.create_task(
            client.post(base, json=_rpc(space, "list"), headers=_as(ALICE))
        )
        while not reading.is_set():
            await asyncio.sleep(0.01)
        # The space is lost and taken again while the first catch-up is still reading.
        owner.notify_lost(space["id"])
        owner.notify_acquired(space["id"])
        release.set()
        await catching

        # Still inside the newer acquisition's grace period: the owner reads the store.
        first = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert first.json()["result"]["value"] == {"title": "v1"}
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        second = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert second.json()["result"]["value"] == {"title": "v2"}


def test_losing_the_space_closes_a_socket_whose_snapshot_is_still_held(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from omnigent.stores.space_store.local import LocalSpaceFiles

    original_read = LocalSpaceFiles.read_json
    listing = threading.Event()
    release = threading.Event()

    def held_read(self, path: str) -> dict:
        if "cards" in path and not listing.is_set():
            # The snapshot's first storage read of the collection; the real read is held.
            listing.set()
            release.wait(10)
        return original_read(self, path)

    monkeypatch.setattr(LocalSpaceFiles, "read_json", held_read)
    owner = _Ownership(True)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        try:
            with pytest.raises(WebSocketDisconnect) as closed:
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                    socket.send_json(_subscribe(space))
                    assert listing.wait(10)
                    owner.notify_lost(space["id"])
                    socket.receive_json()
        finally:
            release.set()

    assert closed.value.code == 4409


async def test_nothing_read_during_the_flag_warm_up_is_served_once_it_is_over(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    real_monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(
        spaces_routes, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0])
    )
    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 300.0)
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        # Read during the warm-up: must go to the store, and must leave nothing to be served later.
        during = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert during.json()["result"]["value"] == {"title": "v1"}
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text

        offset[0] += 301
        after = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert after.json()["result"]["value"] == {"title": "v2"}


async def test_a_cache_from_before_a_flag_off_period_is_not_served_after_it_is_on_again(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        app.state.feature_flags = off
        # Written while the feature is off, so the cache is not involved in this write.
        replaced = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r1",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        app.state.feature_flags = on
        fetched = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert fetched.json()["result"]["value"] == {"title": "v2"}

        # Re-enabled during the drain. The first request after re-enable is a read this replica
        # does not own: it must be refused, not served from the cache from before the off period.
        app.state.feature_flags = off
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        app.state.feature_flags = on
        owner.answer = False
        refused_read = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert refused_read.status_code == 400, refused_read.text
        assert refused_read.json()["error"]["code"] == "wrong_replica"

        owner.answer = None
        unknown_write = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=fetched.json()["result"]["version"],
                value={"title": "v3"},
                operation_id="r3",
            ),
            headers=_as(ALICE),
        )
        assert unknown_write.status_code == 503, unknown_write.text
        assert unknown_write.json()["error"]["details"]["retryable"] is True
        owner.answer = True


def test_losing_the_space_while_the_viewer_is_authenticated_closes_the_socket_with_4409(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Ownership(True)
    registrations = stores.permissions.account_registrations
    lost: list[str] = []

    def lose_meanwhile(user_ids: list[str]) -> dict:
        # The real account lookup runs, and ownership is lost before its caller sees it.
        answer = registrations(user_ids)
        if lost:
            owner.notify_lost(lost.pop())
        return answer

    monkeypatch.setattr(stores.permissions, "account_registrations", lose_meanwhile)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        lost.append(space["id"])
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()

    assert closed.value.code == 4409


async def test_a_replica_that_never_saw_the_off_period_drops_its_cache_at_the_next_epoch(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store import cache as cache_module

    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)
    replica = _Ownership(True, epoch=1)
    app_a = _app(stores, tmp_path / "a", features="spaces,space_owner_cache", ownership=replica)
    drops: list[int] = []
    original_set = cache_module.SpaceCache.set_epoch

    def spy(self, value):  # type: ignore[no-untyped-def]
        drops.append(value)
        return original_set(self, value)

    monkeypatch.setattr(cache_module.SpaceCache, "set_epoch", spy)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_a), base_url="http://test"
    ) as a:
        space = await _published(a)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await a.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await a.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm at epoch 1

        # Another replica writes while this one sees no requests: its feature is off, so it
        # writes uncached and its epoch is 0.
        other = _app(stores, tmp_path / "b", features="spaces", ownership=_Ownership(True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other), base_url="http://test"
        ) as b:
            replaced = await b.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r1",
                ),
                headers=_as(ALICE),
            )
            assert replaced.status_code == 200, replaced.text

        replica.epoch = 2  # the next epoch: the feature is turned on again
        fetched = await a.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

    assert fetched.json()["result"]["value"] == {"title": "v2"}
    assert 2 in drops


async def test_an_unchanged_epoch_keeps_the_cache(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceFiles

    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)
    replica = _Ownership(True, epoch=1)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=replica)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record_id = created.json()["result"]["id"]
        await client.post(base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))  # warm

        reads: list[str] = []
        original = LocalSpaceFiles.read_json

        def counted(self, path):  # type: ignore[no-untyped-def]
            reads.append(path)
            return original(self, path)

        monkeypatch.setattr(LocalSpaceFiles, "read_json", counted)
        fetched = await client.post(
            base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE)
        )

    assert fetched.json()["result"]["value"] == {"title": "v1"}
    assert reads == []  # the same epoch: served from the cache


class _GroupGrantStore(SpaceGrantStore):
    """BOB belongs to the "team" group; every other user stands alone."""

    def caller_principals(self, user_id: str) -> list[str]:
        return [user_id, "team"] if user_id == BOB else [user_id]


def _failing_lookups(
    monkeypatch: pytest.MonkeyPatch, grants: SpaceGrantStore, user: str
) -> dict[str, str | None]:
    """Arm a storage failure for *user*'s account lookup; the returned control disarms it."""
    original_registrations = grants.account_registrations
    broken: dict[str, str | None] = {"user": user}

    def registrations(user_ids: list[str]) -> dict:
        if broken["user"] is not None and broken["user"] in user_ids:
            raise OSError("account lookup unavailable")
        return original_registrations(user_ids)

    monkeypatch.setattr(grants, "account_registrations", registrations)
    return broken


def _grant_read(client: TestClient, space: dict, user: str) -> None:
    from omnigent.server.auth import LEVEL_READ

    granted = client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": user, "level": LEVEL_READ},
        headers=_as(ALICE),
    )
    assert granted.status_code == 200, granted.text


def test_removing_a_group_grant_revokes_its_member_who_then_loses_access(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.auth import LEVEL_READ

    grants = _GroupGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        grants.grant_for_space("team", space["id"], LEVEL_READ)

        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert member.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                owner.send_json(_subscribe(space))
                assert owner.receive_json()["type"] == "snapshot"
                # The member's account lookup fails on a storage error from here on.
                broken = _failing_lookups(monkeypatch, grants, BOB)

                removed = client.delete(
                    f"/v1/spaces/{space['id']}/permissions/team", headers=_as(ALICE)
                )
                assert removed.status_code == 204, removed.text
                # The member's access could not be established: told and closed, and the
                # owner after them is still processed and stays connected.
                assert member.receive_json()["type"] == "revoked"
                with pytest.raises(WebSocketDisconnect) as closed:
                    member.receive_json()
                assert closed.value.code == 4403
                _create(client, space, "Still shared", "c9")
                assert owner.receive_json()["type"] == "changed"

        # Storage recovered: the owner's next revoke and read work as before.
        broken["user"] = None
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
            owner.send_json(_subscribe(space))
            assert owner.receive_json()["type"] == "snapshot"

        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            with pytest.raises(WebSocketDisconnect) as refused:
                member.receive_json()
            # A new subscriber that cannot read is answered like a missing space, so an
            # initial subscribe cannot probe whether the space exists.
            assert refused.value.code == 4404


def test_a_grant_leaves_existing_sockets_open(stores: SimpleNamespace, tmp_path: Path) -> None:
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
            owner.send_json(_subscribe(space))
            assert owner.receive_json()["type"] == "snapshot"

            _grant_read(client, space, BOB)
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
                member.send_json(_subscribe(space))
                assert member.receive_json()["type"] == "snapshot"

            _create(client, space, "After the grant", "c9")
            # The grant closed nothing: the owner's socket carries on, and the member's works.
            assert owner.receive_json()["type"] == "changed"


def test_a_direct_revoke_reaches_only_the_affected_principal(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    carol = "carol@example.com"
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        for user in (BOB, carol):
            _grant_read(client, space, user)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as bob:
            bob.send_json(_subscribe(space))
            assert bob.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(carol)) as other:
                other.send_json(_subscribe(space))
                assert other.receive_json()["type"] == "snapshot"
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                    owner.send_json(_subscribe(space))
                    assert owner.receive_json()["type"] == "snapshot"
                    # BOB's account lookup fails on a storage error from here on.
                    broken = _failing_lookups(monkeypatch, grants, BOB)

                    removed = client.delete(
                        f"/v1/spaces/{space['id']}/permissions/{carol}", headers=_as(ALICE)
                    )
                    assert removed.status_code == 204, removed.text
                    # BOB's access could not be established, so he is closed although his
                    # grant stands; the revoke of carol, whose grant is gone, is still
                    # processed after the failure, and the owner stays connected.
                    assert bob.receive_json()["type"] == "revoked"
                    with pytest.raises(WebSocketDisconnect) as closed:
                        bob.receive_json()
                    assert closed.value.code == 4403
                    assert other.receive_json()["type"] == "revoked"
                    with pytest.raises(WebSocketDisconnect) as other_closed:
                        other.receive_json()
                    assert other_closed.value.code == 4403
                    _create(client, space, "Still shared", "c9")
                    assert owner.receive_json()["type"] == "changed"

        # Storage recovered: BOB, whose grant never left, subscribes again.
        broken["user"] = None
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as bob:
            bob.send_json(_subscribe(space))
            assert bob.receive_json()["type"] == "snapshot"


def test_a_deleted_account_s_sockets_close_with_revoked_and_4403(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert member.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                owner.send_json(_subscribe(space))
                assert owner.receive_json()["type"] == "snapshot"

                # What the account routes run on this process when the account is deleted.
                for invalidate in client.app.state.space_socket_invalidations:
                    invalidate(BOB)
                assert member.receive_json()["type"] == "revoked"
                with pytest.raises(WebSocketDisconnect) as closed:
                    member.receive_json()
                assert closed.value.code == 4403
                _create(client, space, "Owner still connected", "c9")
                assert owner.receive_json()["type"] == "changed"


def test_a_socket_closes_with_4409_at_its_lifetime_bound(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_LIFETIME_SECONDS", 0.05)
    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_LIFETIME_JITTER_SECONDS", 0.0)
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                assert socket.receive_json()["type"] == "snapshot"
                socket.receive_json()

    assert closed.value.code == 4409


async def test_a_list_repairs_settings_left_behind_by_a_failed_rename(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rename writes its settings, then fails writing the metadata: the settings name runs ahead.
    # A list repairs the settings, and the next rename must then succeed through the owner cache.
    from omnigent.stores.space_store import local as local_module

    original_replace = local_module._replace_file
    armed = {"on": False}

    def fail_metadata_write(tmp_dir, target, value):  # type: ignore[no-untyped-def]
        # The metadata file is the rename's commit: its write fails after the settings were saved.
        if armed["on"] and target.name == "space.json":
            armed["on"] = False
            raise OSError("metadata write failed after the settings commit")
        return original_replace(tmp_dir, target, value)

    monkeypatch.setattr(local_module, "_replace_file", fail_metadata_write)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache")
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        assert (await client.get(base, headers=_as(ALICE))).status_code == 200

        armed["on"] = True
        with pytest.raises(OSError):
            await client.patch(base, json={"name": "Beta"}, headers=_as(ALICE))
        assert armed["on"] is False

        listed = await client.get("/v1/spaces", headers=_as(ALICE))
        assert listed.status_code == 200, listed.text
        assert (await client.get(base, headers=_as(ALICE))).json()["name"] == "Board"

        renamed = await client.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Gamma"


async def test_a_multi_process_owner_without_an_epoch_never_serves_a_cached_value(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A provider that gives no epoch cannot tell a write made while this replica was off, so
    # the owner reads through the store. No epoch advance is needed for the fresh value.
    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)
    app_a = _app(
        stores,
        tmp_path / "a",
        features="spaces,space_owner_cache",
        ownership=_Ownership(True, epoch=None),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_a), base_url="http://test"
    ) as a:
        space = await _published(a)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await a.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await a.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

        other = _app(stores, tmp_path / "b", features="spaces", ownership=_Ownership(True))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other), base_url="http://test"
        ) as b:
            replaced = await b.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r1",
                ),
                headers=_as(ALICE),
            )
            assert replaced.status_code == 200, replaced.text

        fetched = await a.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

    assert fetched.json()["result"]["value"] == {"title": "v2"}


def test_a_collection_asking_for_more_than_the_list_maximum_gets_a_per_collection_error(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # The refused collection is answered as an error; a valid one beside it still succeeds.
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        record = _create(client, space, "A note", "n1", collection="notes")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(
                {
                    "type": "subscribe",
                    "revision_id": space["published_revision"],
                    "collections": [
                        {"name": "cards", "limit": 201},
                        {"name": "notes", "limit": 10},
                    ],
                }
            )
            snapshot = socket.receive_json()

    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"] == {
        "notes": [{"id": record["id"], "version": record["version"]}]
    }
    assert snapshot["errors"] == {"cards": "InvalidInput"}


def test_a_snapshot_waits_out_the_flag_warm_up(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 1.0)
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        started = time.monotonic()
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["type"] == "snapshot"
        # The warm-up began with the flag's first request, just before this socket opened.
        assert time.monotonic() - started >= 0.5


def test_losing_ownership_mid_stream_closes_with_the_routing_key(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["type"] == "snapshot"
            owner.notify_lost(space["id"])
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()

    assert closed.value.code == 4409
    assert _ROUTING_KEY.fullmatch(closed.value.reason or "")


async def test_a_repair_by_another_replica_does_not_leave_the_owner_on_a_stale_settings_head(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner's rename writes its settings, then fails writing the metadata. Another replica's
    # list repairs the settings; the owner's next rename must then succeed, not conflict on a
    # stale cached head.
    from omnigent.stores.space_store import local as local_module

    original_replace = local_module._replace_file
    armed = {"on": False}

    def fail_metadata_write(tmp_dir, target, value):  # type: ignore[no-untyped-def]
        # The metadata file is the rename's commit: its write fails after the settings were saved.
        if armed["on"] and target.name == "space.json":
            armed["on"] = False
            raise OSError("metadata write failed after the settings commit")
        return original_replace(tmp_dir, target, value)

    monkeypatch.setattr(local_module, "_replace_file", fail_metadata_write)
    owner_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache")
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as owner,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(owner)
        base = f"/v1/spaces/{space['id']}"
        assert (await owner.get(base, headers=_as(ALICE))).status_code == 200

        armed["on"] = True
        with pytest.raises(OSError):
            await owner.patch(base, json={"name": "Beta"}, headers=_as(ALICE))
        assert (await other.get("/v1/spaces", headers=_as(ALICE))).status_code == 200

        renamed = await owner.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Gamma"


def test_a_subscribe_to_a_space_that_does_not_exist_closes_with_4404(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    missing = {"id": "f" * 32, "published_revision": "unused"}
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(missing), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(missing))
                socket.receive_json()
    assert closed.value.code == 4404


async def test_turning_the_cache_off_drains_before_it_stops_serving_from_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drain outcomes: while draining, writes stay fenced by ownership, so an unknown owner's write
    # is refused; once the drain completes the feature is off and that same write is accepted.
    from omnigent.server import spaces as spaces_routes

    real_monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(
        spaces_routes, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0])
    )
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_DRAIN_SECONDS", 300.0)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

        def replace(version, value, operation_id):  # type: ignore[no-untyped-def]
            return client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=version,
                    value={"title": value},
                    operation_id=operation_id,
                ),
                headers=_as(ALICE),
            )

        app.state.feature_flags = off  # the drain starts with the first request that sees it
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        owner.answer = None
        during_refused = await replace(record["version"], "unknown", "d1")
        assert during_refused.status_code == 503, during_refused.text
        assert during_refused.json()["error"]["details"]["reason"] == "ownership_unknown"
        owner.answer = True
        during_accepted = await replace(record["version"], "v2", "d2")
        assert during_accepted.status_code == 200, during_accepted.text

        offset[0] += 301  # the drain completes: the epoch goes to 0
        owner.answer = None
        after = await replace(during_accepted.json()["result"]["version"], "v3", "d3")
        assert after.status_code == 200, after.text
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        app.state.feature_flags = on

    assert readback.json()["result"]["value"] == {"title": "v3"}


async def test_a_write_past_its_deadline_is_refused_with_a_retryable_error(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store.deadline import write_fence

    # A fence whose deadline has already passed: the write must stop before creating a file.
    expired = {"armed": False}

    def fence(seconds, still_owned=None, **keywords):  # type: ignore[no-untyped-def]
        return write_fence(-1.0 if expired["armed"] else seconds, still_owned, **keywords)

    monkeypatch.setattr(spaces_routes, "write_fence", fence)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        expired["armed"] = True
        refused = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "late"}, operation_id="late"),
            headers=_as(ALICE),
        )

    assert refused.status_code == 503, refused.text
    assert "WRITE_DEADLINE" in refused.text
    assert refused.json()["error"]["details"]["retryable"] is True


def test_the_grace_period_must_exceed_the_write_deadline_by_the_margin() -> None:
    from omnigent.server.spaces import create_spaces_router

    with pytest.raises(ValueError, match="write deadline margin"):
        create_spaces_router(
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
            conversation_store=None,  # type: ignore[arg-type]
            owner_grace_seconds=24.0,
            write_deadline_seconds=20.0,
        )


def test_the_per_space_socket_bound_is_configurable_and_closes_with_4429(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_SPACES_MAX_SOCKETS_PER_SPACE", "2")
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as first:
            first.send_json(_subscribe(space))
            assert first.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as second:
                second.send_json(_subscribe(space))
                assert second.receive_json()["type"] == "snapshot"
                with pytest.raises(WebSocketDisconnect) as refused:
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(ALICE)
                    ) as third:
                        third.send_json(_subscribe(space))
                        third.receive_json()
                assert refused.value.code == 4429


def test_deleting_a_space_closes_its_open_push_sockets_with_4404(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                assert socket.receive_json()["type"] == "snapshot"
                deleted = client.delete(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
                assert deleted.status_code in (200, 204), deleted.text
                socket.receive_json()

    assert closed.value.code == 4404


async def test_a_cached_read_never_admits_a_value_an_uncached_rename_is_still_replacing(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rename runs uncached during the grace period and stalls after its commit. Reads during
    # the stall must see the committed name, not a record the cache filled before the commit.
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store import local as local_module

    real_monotonic = time.monotonic
    offset = [0.0]
    # Only the router's clock moves; the write deadline keeps real time.
    monkeypatch.setattr(
        spaces_routes,
        "time",
        SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0]),
    )
    started = threading.Event()
    commit_gate = threading.Event()
    committed = threading.Event()
    finish_gate = threading.Event()
    original_rename = local_module.LocalSpaceStore.rename

    def rename_in_steps(self, space_id, name):  # type: ignore[no-untyped-def]
        started.set()
        commit_gate.wait(10)
        renamed = original_rename(self, space_id, name)
        committed.set()
        finish_gate.wait(10)
        return renamed

    monkeypatch.setattr(local_module.LocalSpaceStore, "rename", rename_in_steps)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        owner.notify_acquired(space["id"])

        rename = asyncio.create_task(
            client.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        )
        await asyncio.to_thread(started.wait, 10)
        offset[0] += 46  # the grace period is over while the rename is still in flight
        before_commit = await client.get(base, headers=_as(ALICE))
        assert before_commit.json()["name"] == "Board"

        commit_gate.set()
        await asyncio.to_thread(committed.wait, 10)
        after_commit = await client.get(base, headers=_as(ALICE))
        assert after_commit.json()["name"] == "Gamma"

        finish_gate.set()
        renamed = await rename
        assert renamed.status_code == 200, renamed.text
        assert (await client.get(base, headers=_as(ALICE))).json()["name"] == "Gamma"


async def test_an_ownership_loss_during_a_drain_refuses_the_accepted_write(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While the cache drains, a write runs under the ownership fence. Ownership is lost after the
    # write has staged its file and before its commit: the commit is refused and nothing is stored.
    from omnigent.stores.space_store import local as local_module

    owner = _Ownership(True)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    real_staged = local_module._staged
    losing = {"armed": False}

    def staged_then_lose_ownership(directory, data):  # type: ignore[no-untyped-def]
        path = real_staged(directory, data)
        if losing["armed"]:
            losing["armed"] = False
            owner.answer = None
        return path

    monkeypatch.setattr(local_module, "_staged", staged_then_lose_ownership)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]

        app.state.feature_flags = off
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # drain
        losing["armed"] = True
        refused = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r1",
            ),
            headers=_as(ALICE),
        )
        owner.answer = True
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["details"]["reason"] == "ownership_unknown"
    assert readback.json()["result"]["value"] == {"title": "v1"}


def _delay_bodies_marked(monkeypatch: pytest.MonkeyPatch, gate: asyncio.Event) -> None:
    """Hold the body of each request marked with ``X-Delay-Body`` until *gate* is set, as a slow
    client would: the request is admitted before its body arrives."""
    from omnigent.server import spaces as spaces_routes

    real_body = spaces_routes._body

    async def delayed_body(request, limit=spaces_routes.MAX_HTTP_BODY_BYTES):  # type: ignore[no-untyped-def]
        if request.headers.get("x-delay-body"):
            await gate.wait()
        return await real_body(request, limit)

    monkeypatch.setattr(spaces_routes, "_body", delayed_body)


async def test_a_write_admitted_as_owner_is_refused_after_ownership_becomes_unknown(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The former owner admits a replace, then its body stalls. Ownership is lost (unknown), the
    # successor acquires the space and serves it past its grace period, and the body completes.
    # The write must be refused, and the successor must read the stored record, not its own cache.
    from omnigent.server import spaces as spaces_routes

    real_monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(
        spaces_routes, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0])
    )
    gate = asyncio.Event()
    _delay_bodies_marked(monkeypatch, gate)
    former_owner = _Ownership(True)
    successor_owner = _Ownership(True)
    former_app = _app(
        stores, tmp_path / "former", features="spaces,space_owner_cache", ownership=former_owner
    )
    successor_app = _app(
        stores,
        tmp_path / "successor",
        features="spaces,space_owner_cache",
        ownership=successor_owner,
    )
    stored_app = _app(stores, tmp_path / "stored", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=former_app), base_url="http://test"
        ) as former,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=successor_app), base_url="http://test"
        ) as successor,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=stored_app), base_url="http://test"
        ) as stored,
    ):
        space = await _published(former)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await former.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]

        # 1. admit the write while owning, with its body still to arrive
        write = asyncio.create_task(
            former.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await asyncio.sleep(0.05)
        # 2. ownership is lost and no longer known
        former_owner.notify_lost(space["id"])
        former_owner.answer = None
        # 3. the successor takes the space and serves it past its grace period
        successor_owner.notify_acquired(space["id"])
        offset[0] += 46
        assert (
            await successor.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
        ).status_code == 200
        # 4. the body completes
        gate.set()
        refused = await write
        # 5. refused, and the successor's read matches what the store holds
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["details"]["reason"] == "ownership_unknown"
        read = await successor.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        truth = await stored.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert truth.json()["result"]["value"] == {"title": "v1"}
    assert read.json()["result"]["value"] == {"title": "v1"}


async def test_a_delayed_body_uses_up_the_deadline_the_write_was_admitted_with(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deadline runs from admission: a body that arrives after it refuses the write before any
    # file is created, even though ownership is confirmed.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_WRITE_DEADLINE_SECONDS", 0.5)
    gate = asyncio.Event()
    _delay_bodies_marked(monkeypatch, gate)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        write = asyncio.create_task(
            client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await asyncio.sleep(0.8)  # longer than the deadline, measured from admission
        gate.set()
        refused = await write
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_a_write_admitted_before_a_reacquisition_is_refused_after_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Ownership is lost and taken back while the body is still to arrive: the write was admitted
    # under the earlier acquisition, so it is refused even though ownership is confirmed now.
    gate = asyncio.Event()
    _delay_bodies_marked(monkeypatch, gate)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        write = asyncio.create_task(
            client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await asyncio.sleep(0.05)
        owner.notify_lost(space["id"])
        owner.notify_acquired(space["id"])
        gate.set()
        refused = await write
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_repeated_cancellation_of_an_uncached_request_still_lets_cached_serving_resume(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An uncached read stalls in the store and is cancelled twice while it settles. Its count must
    # still be released, so once the grace period is over the owner serves from its cache again.
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store import local as local_module

    real_monotonic = time.monotonic
    offset = [0.0]
    monkeypatch.setattr(
        spaces_routes,
        "time",
        SimpleNamespace(monotonic=lambda: real_monotonic() + offset[0]),
    )
    stalled = threading.Event()
    release = threading.Event()
    stalling = {"on": False}
    original_read = local_module.LocalSpaceFiles.read_json

    def read_stalls_once(self, path):  # type: ignore[no-untyped-def]
        if stalling["on"]:
            stalling["on"] = False
            stalled.set()
            release.wait(10)
        return original_read(self, path)

    monkeypatch.setattr(local_module.LocalSpaceFiles, "read_json", read_stalls_once)
    owner = _Ownership(True)
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        owner.notify_acquired(space["id"])  # grace period: this read is uncached

        stalling["on"] = True
        reading = asyncio.create_task(
            client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        )
        await asyncio.to_thread(stalled.wait, 10)
        reading.cancel()
        await asyncio.sleep(0.05)
        reading.cancel()  # a second cancellation while the request settles
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await reading
        await asyncio.sleep(0.2)

        offset[0] += 46  # grace over: the owner serves from its cache again
        first = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        second = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert first.json()["result"]["value"] == {"title": "v1"}
    # Served from the owner's cache: the value written behind its back is not yet seen.
    assert second.json()["result"]["value"] == {"title": "v1"}
