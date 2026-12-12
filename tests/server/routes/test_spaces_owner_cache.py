"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import contextlib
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
    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def owns(self, space_id: str) -> bool | None:
        self.asked.append(space_id)
        return self.answer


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


async def test_an_unknown_ownership_serves_the_space_without_refusing(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(None))
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        rpc = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )

    assert rpc.status_code == 200, rpc.text
    assert rpc.json()["result"]["items"] == []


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
        third = await call(
            "replace",
            id=first["id"],
            if_version=second["version"],
            value={"title": "v3"},
            operation_id="r2",
        )
        owner.answer = True
        fetched = await call("get", id=first["id"])
        assert fetched["value"] == {"title": "v3"}
        assert fetched["version"] == third["version"]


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

    def slow_drop(self: SpaceCache, space_id: str) -> None:
        drops.append(threading.current_thread() is threading.main_thread())
        time.sleep(0.3)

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


_CARDS_SCHEMA = {"cards": {"type": "object", "properties": {"title": {"type": "string"}}}}


def _published_sync(client: TestClient) -> dict:
    created = client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    assert created.status_code == 201, created.text
    space = created.json()
    revision = client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": _CARDS_SCHEMA,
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


@contextlib.contextmanager
def _client_for(stores: SimpleNamespace, tmp_path: Path, **overrides: Any) -> Iterator[TestClient]:
    """A test client without the app lifespan, which these routes do not need."""
    yield TestClient(_app(stores, tmp_path, **overrides))


def test_the_socket_is_closed_with_4404_while_the_feature_is_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(stores, tmp_path, features="spaces") as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()

    assert closed.value.code == 4404


def test_a_subscriber_gets_a_snapshot_then_the_push_of_a_write(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(
                {"type": "subscribe", "revision_id": space["published_revision"], "since": None}
            )
            snapshot = socket.receive_json()
            created = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
                headers=_as(ALICE),
            ).json()["result"]
            pushed = socket.receive_json()

    # A subscribe without a cursor has nothing to catch up from; its snapshot asks for a re-read.
    assert snapshot["type"] == "snapshot" and snapshot["resync"] is True
    assert snapshot["cursor"].startswith("c3.")
    assert pushed["type"] == "changed" and pushed["scope"] == "shared"
    assert pushed["changed"]["cards"] == [
        {"id": created["id"], "version": created["version"], "deleted": False}
    ]


def test_a_polling_cursor_is_answered_with_a_resync_snapshot(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(
                {
                    "type": "subscribe",
                    "revision_id": space["published_revision"],
                    "since": f"c2.{space['id']}.1.1",
                }
            )
            snapshot = socket.receive_json()

    assert snapshot["resync"] is True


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


def test_losing_the_space_closes_its_sockets_with_4409(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(
                    {
                        "type": "subscribe",
                        "revision_id": space["published_revision"],
                        "since": None,
                    }
                )
                socket.receive_json()
                owner.notify_lost(space["id"])
                socket.receive_json()

    assert closed.value.code == 4409


def test_a_deleted_space_is_revoked_at_the_next_heartbeat(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.05)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        frames: list[str] = []
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(
                {"type": "subscribe", "revision_id": space["published_revision"], "since": None}
            )
            socket.receive_json()
            assert (
                client.delete(f"/v1/spaces/{space['id']}", headers=_as(ALICE)).status_code == 200
            )
            with pytest.raises(WebSocketDisconnect) as closed:
                for _ in range(50):
                    frames.append(socket.receive_json()["type"])

    assert "revoked" in frames
    assert closed.value.code == 4403


def test_a_write_succeeds_when_its_push_fails(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.runtime.space_data_stream import SpaceUpdateHub

    def broken(self: SpaceUpdateHub, *args: Any) -> None:
        raise RuntimeError("push unavailable")

    monkeypatch.setattr(SpaceUpdateHub, "publish", broken)
    with _client_for(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        response = client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
            headers=_as(ALICE),
        )

    assert response.status_code == 200, response.text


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
