"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import re
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.spaces.ownership import SpaceOwnership
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.space_store.cache import SpaceCache
from omnigent.stores.space_store.local import LocalSpaceStore
from tests.server.routes.test_spaces_routes import ALICE, _as, _published, _rpc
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


async def test_a_process_that_does_not_own_the_space_refuses_with_its_routing_key(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        owner.answer = False
        rpc = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )
        metadata = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))

    assert rpc.status_code == 400, rpc.text
    error = rpc.json()["error"]
    assert error["code"] == "wrong_replica"
    assert _ROUTING_KEY.fullmatch(error["details"]["routing_key"])
    assert metadata.status_code == 400
    assert metadata.json()["error"]["code"] == "wrong_replica"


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


async def test_unknown_ownership_serves_reads_and_refuses_writes_with_a_retryable_503(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        owner.answer = None
        read = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )
        write = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
            headers=_as(ALICE),
        )

    assert read.status_code == 200, read.text
    assert write.status_code == 503, write.text
    assert write.json()["error"]["details"] == {"reason": "ownership_unknown", "retryable": True}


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
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(app=_app(stores, tmp_path, features="spaces", ownership=owner))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
        await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )

    assert owner.asked == []


async def test_a_refusal_drops_the_cache_off_the_event_loop(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    drops: list[bool] = []
    real_drop = SpaceCache.drop_space

    def slow_drop(self: SpaceCache, space_id: str) -> None:
        # The real invalidation runs; only its wait for the cache lock is simulated.
        drops.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.3)
        real_drop(self, space_id)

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
    assert ticks >= 5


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
        for method, params in (("list", {}), ("get", {"id": record_id})):
            response = await client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, method, **params),
                headers=_as(ALICE),
            )
            assert response.status_code == 200, response.text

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

        # Re-enabled during the drain: the first request gets the ownership decision too.
        app.state.feature_flags = off
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        app.state.feature_flags = on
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

        owner.answer = False
        refused_read = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert refused_read.status_code == 400, refused_read.text
        assert refused_read.json()["error"]["code"] == "wrong_replica"
        owner.answer = True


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


async def test_a_list_repairs_settings_left_behind_by_a_failed_rename(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rename writes its settings, then fails writing the metadata: the settings name runs ahead.
    # A list repairs the settings, and the next rename must then succeed through the owner cache.
    from omnigent.stores.space_store import local as local_module

    original_rename = local_module.LocalSpaceStore.rename
    armed = {"on": False}

    def fail_one_rename(self, space_id, name):  # type: ignore[no-untyped-def]
        if armed["on"]:
            armed["on"] = False
            raise OSError("metadata write failed after the settings commit")
        return original_rename(self, space_id, name)

    monkeypatch.setattr(local_module.LocalSpaceStore, "rename", fail_one_rename)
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


async def test_a_repair_by_another_replica_does_not_leave_the_owner_on_a_stale_settings_head(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner's rename writes its settings, then fails writing the metadata. Another replica's
    # list repairs the settings; the owner's next rename must then succeed, not conflict on a
    # stale cached head.
    from omnigent.stores.space_store import local as local_module

    original_rename = local_module.LocalSpaceStore.rename
    armed = {"on": False}

    def fail_one_rename(self, space_id, name):  # type: ignore[no-untyped-def]
        if armed["on"]:
            armed["on"] = False
            raise OSError("metadata write failed after the settings commit")
        return original_rename(self, space_id, name)

    monkeypatch.setattr(local_module.LocalSpaceStore, "rename", fail_one_rename)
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


async def test_turning_the_cache_off_drains_before_it_stops_serving_from_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While draining, the owner routes and refuses as before, but reads the store: a write made
    # with the feature off is seen at once, without waiting for the drain to end.
    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_DRAIN_SECONDS", 300.0)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True))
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

        app.state.feature_flags = off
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
        fetched = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        app.state.feature_flags = on

    assert fetched.json()["result"]["value"] == {"title": "v2"}


async def test_a_write_past_its_deadline_is_refused_with_a_retryable_error(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes
    from omnigent.stores.space_store.deadline import write_fence

    # A fence whose deadline has already passed: the write must stop before creating a file.
    expired = {"armed": False}

    def fence(seconds, still_owned=None):  # type: ignore[no-untyped-def]
        return write_fence(-1.0 if expired["armed"] else seconds, still_owned)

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


async def test_with_the_feature_off_no_write_runs_under_a_deadline_or_fence(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Flag-off behaviour must equal main: the fence is never installed, so no write is timed.
    from omnigent.server import spaces as spaces_routes

    def fence_while_off(*_arguments, **_keywords):  # type: ignore[no-untyped-def]
        raise AssertionError("the write fence ran with the feature off")

    monkeypatch.setattr(spaces_routes, "write_fence", fence_while_off)
    app = _app(stores, tmp_path, features="spaces")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        created = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "slow but fine"}, operation_id="off1"),
            headers=_as(ALICE),
        )

    assert created.status_code == 200, created.text
    assert created.json()["result"]["value"] == {"title": "slow but fine"}


async def test_deleting_a_space_drops_its_owner_cache(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _app(stores, tmp_path, features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        assert (await client.get(base, headers=_as(ALICE))).status_code == 200  # warm
        deleted = await client.delete(base, headers=_as(ALICE))
        assert deleted.status_code in (200, 204), deleted.text
        gone = await client.get(base, headers=_as(ALICE))

    assert gone.status_code == 404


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
    # While the cache drains, a write still runs under the ownership fence: ownership lost during
    # the write refuses it, so the successor cannot be left serving a value this write replaced.
    from omnigent.server import spaces as spaces_routes

    owner = _Ownership(True)
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    real_fence = spaces_routes.write_fence
    losing = {"armed": False}

    def fence_that_loses_ownership(seconds, still_owned=None):  # type: ignore[no-untyped-def]
        def lost() -> bool:
            if losing["armed"]:
                owner.answer = False
                return False
            return True

        return real_fence(seconds, lost)

    monkeypatch.setattr(spaces_routes, "write_fence", fence_that_loses_ownership)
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
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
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
        assert refused.status_code == 503, refused.text
        assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
        losing["armed"] = False
        owner.answer = True
        app.state.feature_flags = on
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert readback.json()["result"]["value"] == {"title": "v1"}
