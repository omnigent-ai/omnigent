"""The ``/v1/spaces`` routes: feature gate, REST shapes, sharing and agent writes."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent import debug_logging as dl
from omnigent.runner.identity import (
    OMNIGENT_INTERNAL_WS_ORIGIN,
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import spaces as spaces_routes
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_COMMENT,
    LEVEL_EDIT,
    LEVEL_OWNER,
    LEVEL_READ,
    SharingMode,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.spaces import service as space_service
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore
from omnigent.telemetry.anon import anon_user_id
from omnigent.telemetry.installation_id import get_installation_id
from omnigent.util.uuid import normalize_uuid
from tests._helpers.home_space import (
    as_user,
    files_by_content,
    home_project,
    home_space_app,
    share_project,
    share_session,
)
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.helpers import create_test_session
from tests.spaces.grant_store import SpaceGrantStore

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "bob@example.com"
_TOKEN = "runner-binding-token"
_CARDS = {"cards": {"type": "object", "properties": {"title": {"type": "string"}}}}
_ACTION = {
    "name": "run_card",
    "description": "Work on a card.",
    "params": {"type": "object", "properties": {"cardId": {"type": "string"}}},
}


@pytest.fixture()
def stores(db_uri: str, tmp_path: Path) -> SimpleNamespace:
    permissions = SpaceGrantStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    return SimpleNamespace(
        db_uri=db_uri,
        conversations=SqlAlchemyConversationStore(db_uri),
        permissions=permissions,
        spaces=LocalSpaceStore(str(tmp_path / "spaces")),
        root=tmp_path / "spaces",
    )


def _app(
    stores: SimpleNamespace,
    tmp_path: Path,
    *,
    features: str = "spaces",
    with_store: bool = True,
    space_access: object | None = None,
    ownership: object | None = None,
    single_process: bool = True,
    auth: UnifiedAuthProvider | None = None,
) -> FastAPI:
    """The app under test. *ownership* is the provider the owner cache asks (None: this process
    owns every space), *single_process* attests to the default provider's write fence, and
    *auth* replaces the header-mode provider (None: header mode)."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(stores.db_uri),
        file_store=SqlAlchemyFileStore(stores.db_uri),
        conversation_store=stores.conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=stores.permissions,
        auth_provider=auth
        if auth is not None
        else UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        space_store=stores.spaces if with_store else None,
        space_ownership=ownership,
        owner_cache_single_process=single_process,
        **({"space_access": space_access} if space_access is not None else {}),
    )


async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


@pytest_asyncio.fixture()
async def client(stores: SimpleNamespace, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    async for value in _client(_app(stores, tmp_path)):
        yield value


def _as(user: str, **extra: str) -> dict[str, str]:
    return {"X-Forwarded-Email": user, **extra}


async def _published(
    client: httpx.AsyncClient,
    *,
    actions: list | None = None,
    as_template: bool = False,
    defaults: dict | None = None,
) -> dict:
    body = {"name": "Board", **({"as_template": True} if as_template else {})}
    created = await client.post("/v1/spaces", json=body, headers=_as(ALICE))
    assert created.status_code == 201, created.text
    space = created.json()
    revision = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": _CARDS,
            "actions": actions or [],
            **({"collection_defaults": defaults} if defaults is not None else {}),
        },
        headers=_as(ALICE),
    )
    assert revision.status_code == 201, revision.text
    published = await client.post(
        f"/v1/spaces/{space['id']}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    return published.json()


def _rpc(space: dict, method: str, revision: str | None = None, **params: Any) -> dict:
    return {
        "protocol": 1,
        "request_id": "req-1",
        "revision_id": revision or space["published_revision"],
        "method": f"data.v1.{method}",
        "params": {"collection": "cards", **params},
    }


@pytest.mark.parametrize(
    ("features", "with_store"), [("-spaces", True), ("spaces", False)], ids=["off", "no-store"]
)
async def test_a_disabled_server_hides_every_route_before_reading_the_body(
    stores: SimpleNamespace, tmp_path: Path, features: str, with_store: bool
) -> None:
    # Turning the flag on without a store mounts no routes, so the web must not offer spaces.
    async for client in _client(_app(stores, tmp_path, features=features, with_store=with_store)):
        response = await client.post(
            "/v1/spaces",
            content="{bad",
            headers={**_as(ALICE), "Content-Type": "application/json"},
        )
        assert response.status_code == 404
        if with_store:
            # A mounted route refuses before reading the body; without a store the routes aren't
            # mounted, and the app's own 404 answers, in whatever shape the app uses.
            assert response.json()["error"]["code"] == "NOT_FOUND"
        assert (await client.get("/v1/spaces/shared", headers=_as(ALICE))).status_code == 404
        info = (await client.get("/v1/info", headers=_as(ALICE))).json()
        assert info["features"]["spaces"] is False
        assert info["spaces"] is False
    assert not list((stores.root / "spaces").glob("*"))


class _HeldDisposal:
    """A lock pool that takes a while to close, as a slow database does.

    Closing waits for the event loop to tick three more times, so it ends
    promptly only when the server closes the store off the loop.
    """

    def __init__(self) -> None:
        self.ticks = 0
        self.loop_ran_while_closing: bool | None = None

    def dispose(self) -> None:
        wanted = self.ticks + 3
        deadline = time.monotonic() + 5
        while self.ticks < wanted and time.monotonic() < deadline:
            time.sleep(0.01)
        self.loop_ran_while_closing = self.ticks >= wanted


async def test_the_server_closes_its_space_store_at_shutdown_off_the_loop(
    runtime_init: None,
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import create_engine

    import omnigent.db.utils as db_utils
    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore
    from tests.stores.fake_databricks_files import FakeDatabricksFiles, FakeWorkspaceClient

    held = _HeldDisposal()
    engine = create_engine("sqlite://")
    monkeypatch.setattr(engine, "dispose", held.dispose)
    monkeypatch.setattr(db_utils, "create_small_pool_engine", lambda *_a, **_k: engine)
    store = DatabricksVolumeSpaceStore(
        "dbfs:/Volumes/test/catalog/vol/spaces",
        db_uri="postgresql+psycopg://user:pass@example.invalid/omnigent",
        workspace_client=FakeWorkspaceClient(FakeDatabricksFiles()),
        maintain=False,
    )
    app = _app(SimpleNamespace(**{**vars(stores), "spaces": store}), tmp_path)

    async def tick() -> None:
        while True:
            held.ticks += 1
            await asyncio.sleep(0.01)

    ticker = asyncio.create_task(tick())
    try:
        async with app.router.lifespan_context(app):
            # The store opens both resources it owns: the lock engine and the read threads.
            store._lock_source()
            assert store.get_many(["a" * 32, "b" * 32]) == {}
            executor = store._executor
            assert executor is not None
    finally:
        ticker.cancel()
    assert held.loop_ran_while_closing is True, "the store closed on the event loop"
    assert executor._shutdown and store._executor is None
    assert store._engine is None


async def test_a_volume_store_does_no_work_while_spaces_is_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    """With the flag off, a request reaches neither the Files API nor the lock
    coordinator; turned on live, the same app serves through the store, and
    turned off again it does no further work."""
    from omnigent.server.feature_flags import resolve_feature_flags as resolve
    from omnigent.stores.space_store.databricks_volume import DatabricksVolumeSpaceStore
    from tests.stores.fake_databricks_files import (
        FakeDatabricksFiles,
        FakeWorkspaceClient,
        InProcessLocks,
    )

    files = FakeDatabricksFiles()
    locks = InProcessLocks()
    leases: list[str] = []
    real_open = locks.open_lease

    def counting_open(query_name: str):  # type: ignore[no-untyped-def]
        leases.append(query_name)
        return real_open(query_name)

    locks.open_lease = counting_open  # type: ignore[method-assign]
    store = DatabricksVolumeSpaceStore(
        "dbfs:/Volumes/test/catalog/vol/spaces",
        lock_coordinator=locks,
        workspace_client=FakeWorkspaceClient(files),
    )
    volume_stores = SimpleNamespace(
        db_uri=stores.db_uri,
        conversations=stores.conversations,
        permissions=stores.permissions,
        spaces=store,
    )
    app = _app(volume_stores, tmp_path, features="-spaces")
    async for client in _client(app):

        async def requests(client: httpx.AsyncClient = client) -> list[int]:
            created = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
            listed = await client.get("/v1/spaces", headers=_as(ALICE))
            return [created.status_code, listed.status_code]

        files.reset_calls()
        assert await requests() == [404, 404]
        assert files.calls == [] and leases == [], "off: no Files API call, no lock session"

        app.state.feature_flags = resolve({"OMNIGENT_FEATURES": "spaces"})
        assert await requests() == [201, 200]
        assert files.calls and leases, "on: the store serves the request"

        app.state.feature_flags = resolve({"OMNIGENT_FEATURES": "-spaces"})
        files.reset_calls()
        leases.clear()
        assert await requests() == [404, 404]
        assert files.calls == [] and leases == [], "off again: no further work"
        break


async def test_rules_of_the_wrong_type_get_the_space_error_shape(
    client: httpx.AsyncClient,
) -> None:
    # One input for the HTTP mapping; the service tests cover the malformed-rule matrix.
    constraint = {"name": "bad", "kind": "unique", "collection": [], "fields": ["title"]}
    created = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    response = await client.post(
        f"/v1/spaces/{created.json()['id']}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.read"],
            "collections": _CARDS,
            "constraints": [constraint],
        },
        headers=_as(ALICE),
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "INVALID_ARGUMENT"


async def test_requests_need_an_identity_and_a_json_body(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await client.get("/v1/spaces")).status_code == 401
    # A change from a page on an untrusted origin is refused before its body is read.
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "https://omnigent.example")
    foreign = await client.post(
        "/v1/spaces",
        json={"name": "Board"},
        headers={**_as(ALICE), "Origin": "https://evil.example"},
    )
    assert foreign.status_code == 403
    assert (await client.get("/v1/spaces", headers=_as(ALICE))).json()["items"] == []
    trusted = await client.post(
        "/v1/spaces",
        json={"name": "Board"},
        headers={**_as(ALICE), "Origin": "https://omnigent.example"},
    )
    assert trusted.status_code in (200, 201)
    monkeypatch.delenv("OMNIGENT_WS_ALLOWED_ORIGINS")
    form = await client.post(
        "/v1/spaces", content="name=bad", headers={**_as(ALICE), "Content-Type": "text/plain"}
    )
    assert form.status_code == 415
    assert form.json()["error"]["code"] == "INVALID_ARGUMENT"
    info = (await client.get("/v1/info", headers=_as(ALICE))).json()
    assert info["features"]["spaces"] is True
    assert info["spaces"] is True and info["space_sharing"] is True
    assert info["space_copy"] is True
    assert info["space_templates"] is True
    assert info["space_shared_listing"] is True
    assert info["space_template_links"] is True
    assert info["space_shared_list"] is True


def _own_session(stores: SimpleNamespace, owner: str = ALICE) -> str:
    session = stores.conversations.create_conversation()
    stores.permissions.grant(owner, session.id, LEVEL_OWNER)
    return session.id


async def test_an_owner_builds_publishes_and_uses_a_space(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    own, other = _own_session(stores), _own_session(stores)
    space = await _published(client, actions=[_ACTION])
    base = f"/v1/spaces/{space['id']}"
    assert space["browse_url"] == f"/space/{space['id']}"
    assert space["owner_id"] == ALICE and space["viewer_id"] == ALICE
    assert set(space) >= {"viewer_principal_id", "published_revision", "version", "permissions"}
    assert "workspace_path" not in space and "anchor_ids" not in space

    created = await client.post(
        f"{base}/rpc",
        json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
        headers=_as(ALICE),
    )
    assert created.status_code == 200, created.text
    record = created.json()["result"]
    # Space code sees the author as an opaque ID, the viewer ID its content gives it.
    assert record["value"] == {"title": "Ship"} and record["created_by"] != ALICE
    listed = await client.post(f"{base}/rpc", json=_rpc(space, "list"), headers=_as(ALICE))
    assert listed.json()["result"]["items"] == [record]

    described = (await client.get(f"{base}/describe", headers=_as(ALICE))).json()
    assert described["collections"] == _CARDS and described["actions"][0]["name"] == "run_card"
    published = (await client.get(f"{base}/revisions/published", headers=_as(ALICE))).json()
    assert published["html"] == "<main>Board</main>"
    content = (await client.get(f"{base}/content", headers=_as(ALICE))).json()
    assert content["capabilities"] == ["data.read", "data.write"]
    assert content["viewer"]["id"] == record["created_by"]
    assert ALICE not in json.dumps(content["viewer"])

    request = {"action": "run_card", "params": {"cardId": "c1"}, "operation_id": "r1"}
    queued = await client.post(f"{base}/actions", json=request, headers=_as(ALICE))
    assert queued.status_code == 201 and queued.json()["merged"] is False
    action = queued.json()
    updated = await client.patch(
        f"{base}/actions/{action['id']}",
        json={"if_version": action["version"], "operation_id": "u1", "state": "running"},
        headers=_as(ALICE),
    )
    assert updated.status_code == 200 and updated.json()["value"]["state"] == "running"
    progress = (await client.get(f"{base}/actions/progress", headers=_as(ALICE))).json()
    assert [item["id"] for item in progress["items"]] == [action["id"]]
    assert progress["items"][0]["status"] == "pending"

    session = await client.put(f"{base}/session", json={"session_id": own}, headers=_as(ALICE))
    assert session.json()["session_id"] == own
    status = (await client.get(f"{base}/session/status", headers=_as(ALICE))).json()
    assert status == {"session_id": own, "status": "idle", "reason": None}

    comment = await client.post(
        f"{base}/comments",
        json={"body": "Use Q3", "anchor": {"text": "Ship"}, "operation_id": "k1"},
        headers=_as(ALICE),
    )
    assert comment.status_code == 201
    marked = await client.patch(
        f"{base}/comments/{comment.json()['id']}", json={"status": "addressed"}, headers=_as(ALICE)
    )
    assert marked.json()["status"] == "addressed"
    for odd in ([], {}):
        refused = await client.patch(
            f"{base}/comments/{comment.json()['id']}", json={"status": odd}, headers=_as(ALICE)
        )
        assert refused.status_code == 400
        assert refused.json()["error"]["code"] == "INVALID_ARGUMENT"

    pinned = await client.put(f"{base}/pin", json={"pinned": True}, headers=_as(ALICE))
    assert pinned.json() == {
        "pinned": [{"id": space["id"], "name": "Board"}],
        "has_owned": True,
        "next_cursor": None,
    }
    linked = await client.put(
        f"{base}/sessions/{other}", json={"linked": True}, headers=_as(ALICE)
    )
    assert [item["id"] for item in linked.json()["items"]] == [space["id"]]
    shown = await client.get(f"/v1/spaces/sessions/{other}", headers=_as(ALICE))
    assert [item["id"] for item in shown.json()["items"]] == [space["id"]]
    choices = await client.get(f"/v1/spaces/sessions/{other}/choices", headers=_as(ALICE))
    assert [(item["id"], item["shown"]) for item in choices.json()["items"]] == [
        (space["id"], True)
    ]
    hidden = await client.put(
        f"{base}/sessions/{other}", json={"linked": False}, headers=_as(ALICE)
    )
    assert hidden.json()["items"] == []
    choices = await client.get(f"/v1/spaces/sessions/{other}/choices", headers=_as(ALICE))
    assert [(item["id"], item["shown"]) for item in choices.json()["items"]] == [
        (space["id"], False)
    ]
    # Showing it beside a session also made that the space session.
    assert (await client.get(f"{base}/session", headers=_as(ALICE))).json()["session_id"] == other

    renamed = await client.patch(base, json={"name": "Launch"}, headers=_as(ALICE))
    assert renamed.json()["name"] == "Launch"
    assert [
        item["name"]
        for item in (await client.get("/v1/spaces", headers=_as(ALICE))).json()["items"]
    ] == ["Launch"]

    deleted = await client.delete(base, headers=_as(ALICE))
    assert deleted.json() == {"id": space["id"], "deleted": True}
    missing = await client.get(base, headers=_as(ALICE))
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "NOT_FOUND"


async def test_the_frame_learns_when_the_published_revision_changed(
    client: httpx.AsyncClient,
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    revision = await client.post(
        f"{base}/revisions",
        json={
            "html": "<main>v2</main>",
            "sdk_version": 1,
            "capabilities": ["data.read"],
            "collections": _CARDS,
        },
        headers=_as(ALICE),
    )
    newer = await client.post(
        f"{base}/publish",
        json={"revision_id": revision.json()["id"], "if_version": space["version"]},
        headers=_as(ALICE),
    )
    stale = await client.post(f"{base}/rpc", json=_rpc(space, "get", id="x"), headers=_as(ALICE))
    assert stale.status_code == 409
    assert stale.json()["error"]["request_id"] == "req-1"
    assert stale.json()["error"]["details"] == {
        "reason": "REVISION_CHANGED",
        "published_revision": newer.json()["published_revision"],
    }


async def test_share_changes_refuse_an_untrusted_origin(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "https://omnigent.example")
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    foreign = {"Origin": "https://evil.example"}

    refused = await client.put(
        f"{base}/permissions",
        json={"user_id": BOB, "level": 1},
        headers={**_as(ALICE), **foreign},
    )
    assert refused.status_code == 403, refused.text
    assert (await client.get(base, headers=_as(BOB))).status_code == 404

    granted = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
    )
    assert granted.status_code == 200, granted.text
    revoke_refused = await client.delete(
        f"{base}/permissions/{BOB}", headers={**_as(ALICE), **foreign}
    )
    assert revoke_refused.status_code == 403, revoke_refused.text
    assert (await client.get(base, headers=_as(BOB))).status_code == 200


@pytest.mark.parametrize(
    "origin_header",
    [{"Origin": "https://omnigent.example"}, {"Origin": OMNIGENT_INTERNAL_WS_ORIGIN}],
    ids=["allowlisted-origin", "first-party-sentinel"],
)
async def test_share_changes_accept_first_party_origins(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch, origin_header: dict[str, str]
) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", "https://omnigent.example")
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"

    granted = await client.put(
        f"{base}/permissions",
        json={"user_id": BOB, "level": 1},
        headers={**_as(ALICE), **origin_header},
    )
    assert granted.status_code == 200, granted.text
    revoked = await client.delete(
        f"{base}/permissions/{BOB}", headers={**_as(ALICE), **origin_header}
    )
    assert revoked.status_code == 204, revoked.text


async def test_sharing_follows_the_grant_levels(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    assert (await client.get(base, headers=_as(BOB))).status_code == 404
    assert (await client.get("/v1/spaces/shared", headers=_as(BOB))).json()["items"] == []

    granted = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
    )
    assert granted.status_code == 200, granted.text
    assert granted.json() == {
        "user_id": BOB,
        "space_id": space["id"],
        "level": 1,
        "display_name": BOB,
    }
    seen = (await client.get(base, headers=_as(BOB))).json()
    assert seen["permissions"] == {
        "read": True,
        "write_data": False,
        "publish": False,
        "manage": False,
        "use_template": True,
    }
    shared = (await client.get("/v1/spaces/shared", headers=_as(BOB))).json()["items"]
    assert [(item["id"], item["shared_via"], item["owner_email"]) for item in shared] == [
        (space["id"], "user", ALICE)
    ]
    write = await client.post(
        f"{base}/rpc",
        json=_rpc(space, "create", value={"title": "x"}, operation_id="b1"),
        headers=_as(BOB),
    )
    assert write.status_code == 403 and write.json()["error"]["code"] == "PERMISSION_DENIED"
    assert (await client.get(f"{base}/permissions", headers=_as(BOB))).status_code == 403
    # Viewers do not get data.write in the content they load.
    assert (await client.get(f"{base}/content", headers=_as(BOB))).json()["capabilities"] == [
        "data.read"
    ]

    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 2}, headers=_as(ALICE))
    renamed = await client.patch(base, json={"name": "Ours"}, headers=_as(BOB))
    assert renamed.status_code == 200 and renamed.json()["permissions"]["manage"] is False
    assert (await client.delete(base, headers=_as(BOB))).status_code == 403

    kept = await client.put(
        f"{base}/permissions",
        json={"user_id": BOB, "level": 1, "ensure_minimum": True},
        headers=_as(ALICE),
    )
    assert kept.json()["level"] == 2
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 3}, headers=_as(ALICE))
    listed = (await client.get(f"{base}/permissions", headers=_as(BOB))).json()
    assert listed == {
        "permissions": [
            {"user_id": BOB, "space_id": space["id"], "level": 3, "display_name": BOB}
        ],
        "next_cursor": None,
    }
    revoked = await client.delete(f"{base}/permissions/{BOB}", headers=_as(ALICE))
    assert revoked.status_code == 204
    assert (
        await client.delete(f"{base}/permissions/{BOB}", headers=_as(ALICE))
    ).status_code == 204
    assert (await client.get(base, headers=_as(BOB))).status_code == 404


@pytest.mark.parametrize("user_id", [ALICE, "__public__", "local"])
async def test_grants_refuse_the_owner_the_public_and_the_local_user(
    client: httpx.AsyncClient, user_id: str
) -> None:
    # Blank IDs and unknown levels: test_refused_grants_say_why_in_the_space_error_shape.
    space = await _published(client)
    response = await client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": user_id, "level": 1},
        headers=_as(ALICE),
    )
    assert response.status_code == 400, response.text


async def test_agents_cannot_change_sharing(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    response = await client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": BOB, "level": 1},
        headers=_as(ALICE, **{ORCHESTRATION_SOURCE_HEADER: "a" * 32}),
    )
    assert response.status_code == 403


async def test_an_agent_writes_only_from_a_private_session(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    created = await client.post("/v1/spaces", json={"name": "From agent"}, headers=agent)
    assert created.status_code == 201, created.text

    listed = await client.get("/v1/spaces", headers=agent)
    assert [item["name"] for item in listed.json()["items"]] == ["From agent"]
    space_id = created.json()["id"]

    # Once Bob can edit the session, he could ask Alice's agent to do anything: reads of
    # her spaces are refused as well as writes.
    stores.permissions.grant(BOB, session.id, LEVEL_EDIT)
    for method, path in (
        ("POST", "/v1/spaces"),
        ("GET", "/v1/spaces"),
        ("GET", f"/v1/spaces/{space_id}"),
        ("GET", f"/v1/spaces/{space_id}/describe"),
        ("GET", f"/v1/spaces/{space_id}/comments"),
        ("GET", f"/v1/spaces/{space_id}/actions"),
        ("GET", "/v1/spaces/shared"),
    ):
        refused = await client.request(
            method, path, json={"name": "Again"} if method == "POST" else None, headers=agent
        )
        assert refused.status_code == 403, (method, path, refused.text)
        assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
    # Alice herself, outside the agent, still reads them.
    assert (await client.get(f"/v1/spaces/{space_id}", headers=_as(ALICE))).status_code == 200


async def test_an_agent_pages_through_every_record_with_its_authors(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Who wrote each record lengthens a page that was already full; it still fits the answer
    limit without reading the records again, and the next page starts after the last record
    returned. A browser's page names no one."""
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    granted = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 2}, headers=_as(ALICE)
    )
    assert granted.status_code == 200, granted.text
    versions: list[str] = []
    for index in range(200):
        made = await client.post(
            f"{base}/rpc",
            json=_rpc(
                space,
                "create",
                id=f"record-{index:03d}",
                value={"title": "x" * 60},
                operation_id=f"o{index}",
            ),
            headers=_as(BOB),
        )
        assert made.status_code == 200, made.text
        versions.append(made.json()["result"]["version"])
    # Positions a page counts but returns nothing for.
    for index in range(10):
        gone = await client.post(
            f"{base}/rpc",
            json=_rpc(
                space,
                "delete",
                id=f"record-{index:03d}",
                if_version=versions[index],
                operation_id=f"d{index}",
            ),
            headers=_as(ALICE),
        )
        assert gone.status_code == 200, gone.text

    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    reads: list[str] = []
    real = LocalSpaceFiles.read_json_raw

    def counting(self: LocalSpaceFiles, path: str) -> tuple[dict, bytes]:
        reads.append(path)
        return real(self, path)

    monkeypatch.setattr(LocalSpaceFiles, "read_json_raw", counting)
    browser = await client.post(
        f"{base}/rpc", json=_rpc(space, "list", limit=200), headers=_as(ALICE)
    )
    full = browser.json()["result"]
    assert "authors_note" not in full and all("authors" not in item for item in full["items"])
    record_reads = sorted(path for path in reads if "record-" in path)
    assert record_reads

    read: list[dict] = []
    cursor: str | None = None
    while True:
        reads.clear()
        page = await client.post(
            f"{base}/rpc", json=_rpc(space, "list", limit=200, cursor=cursor), headers=agent
        )
        if cursor is None:
            assert len(page.json()["result"]["items"]) < len(full["items"])
            assert sorted(path for path in reads if "record-" in path) == record_reads
        assert page.status_code == 200, page.text
        read += page.json()["result"]["items"]
        cursor = page.json()["result"]["next_cursor"]
        if cursor is None:
            break
    assert [item["id"] for item in read] == [f"record-{index:03d}" for index in range(10, 200)]
    assert all(item["authors"]["created_by"] == {"you": False, "name": BOB} for item in read)

    # A last page the labels make too long gets a cursor too, and the rest still comes once.
    before: str | None = None
    while True:
        listed = await client.post(
            f"{base}/rpc", json=_rpc(space, "list", limit=20, cursor=before), headers=_as(ALICE)
        )
        if listed.json()["result"]["next_cursor"] is None:
            break
        before = listed.json()["result"]["next_cursor"]
    tail = [item["id"] for item in listed.json()["result"]["items"]]
    assert before is not None and len(tail) > 1
    monkeypatch.setattr(space_service, "_AGENT_PAGE_BYTES", 2 * 1024)
    read = []
    cursor = before
    while True:
        page = await client.post(
            f"{base}/rpc", json=_rpc(space, "list", limit=20, cursor=cursor), headers=agent
        )
        assert page.status_code == 200, page.text
        if cursor == before:
            assert 0 < len(page.json()["result"]["items"]) < len(tail)
            assert page.json()["result"]["next_cursor"] is not None
        read += page.json()["result"]["items"]
        cursor = page.json()["result"]["next_cursor"]
        if cursor is None:
            break
    assert [item["id"] for item in read] == tail


async def test_an_agent_reads_no_spaces_once_its_session_is_shared_for_comment(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    created = await client.post("/v1/spaces", json={"name": "From agent"}, headers=agent)
    assert created.status_code == 201, created.text
    space_id = created.json()["id"]

    # Bob's comments reach Alice's agent, so a Comment grant closes her spaces to it.
    stores.permissions.grant(BOB, session.id, LEVEL_COMMENT)
    for method, path in (
        ("POST", "/v1/spaces"),
        ("GET", "/v1/spaces"),
        ("GET", f"/v1/spaces/{space_id}"),
    ):
        refused = await client.request(
            method, path, json={"name": "Again"} if method == "POST" else None, headers=agent
        )
        assert refused.status_code == 403, (method, path, refused.text)
        assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
    assert (await client.get(f"/v1/spaces/{space_id}", headers=_as(ALICE))).status_code == 200


async def test_deleting_a_space_deletes_who_it_was_shared_with(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    space = await _published(client)
    await client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": BOB, "level": 1},
        headers=_as(ALICE),
    )
    await client.delete(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
    assert stores.permissions.list_for_space(space["id"]) == ([], None)


async def test_a_revoked_viewers_shelf_drops_the_space_and_its_new_name(
    client: httpx.AsyncClient,
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))
    pinned = await client.put(f"{base}/pin", json={"pinned": True}, headers=_as(BOB))
    assert pinned.json()["pinned"] == [{"id": space["id"], "name": "Board"}]

    await client.delete(f"{base}/permissions/{BOB}", headers=_as(ALICE))
    await client.patch(base, json={"name": "Synthetic secret plan"}, headers=_as(ALICE))
    shelf = await client.get("/v1/spaces/shelf", headers=_as(BOB))
    assert shelf.json() == {"pinned": [], "has_owned": False, "next_cursor": None}
    assert "Synthetic secret plan" not in shelf.text


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"user_id": BOB, "level": 4}, "Can view (1), Can edit (2) or Can manage (3)"),
        ({"user_id": BOB, "level": "1"}, "level"),
        ({"user_id": BOB, "level": 1.0}, "level"),
        ({"user_id": BOB}, "level"),
        ({"user_id": "  ", "level": 1}, "Name a user or group"),
        ({"user_id": f" {ALICE} ", "level": 1}, "owner cannot be granted"),
    ],
)
async def test_refused_grants_say_why_in_the_space_error_shape(
    client: httpx.AsyncClient, body: dict, message: str
) -> None:
    space = await _published(client)
    response = await client.put(
        f"/v1/spaces/{space['id']}/permissions", json=body, headers=_as(ALICE)
    )
    assert response.status_code == 400, response.text
    error = response.json()["error"]
    assert error["code"] == "INVALID_ARGUMENT"
    assert message in error["message"] and error["message"] != "Invalid request"
    assert "request_id" in error


async def test_sharing_errors_use_the_space_codes(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))
    refused = await client.get(f"{base}/permissions", headers=_as(BOB))
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
    agent = await client.get(
        f"{base}/permissions", headers=_as(ALICE, **{ORCHESTRATION_SOURCE_HEADER: "a" * 32})
    )
    assert agent.status_code == 403 and agent.json()["error"]["code"] == "PERMISSION_DENIED"


async def test_grantee_ids_are_trimmed_and_one_person_keeps_one_grant(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    spaced = await client.put(
        f"{base}/permissions", json={"user_id": f"  {BOB} ", "level": 1}, headers=_as(ALICE)
    )
    assert spaced.status_code == 200, spaced.text
    assert spaced.json()["user_id"] == BOB
    assert stores.permissions.get_user(f"  {BOB} ") is None
    again = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 2}, headers=_as(ALICE)
    )
    assert again.json()["user_id"] == BOB and again.json()["level"] == 2
    grants, _ = stores.permissions.list_for_space(space["id"])
    assert [(grant.user_id, grant.level) for grant in grants] == [(BOB, 2)]


async def test_ids_that_differ_only_in_case_are_separate_grantees(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    # Authorization matches principal IDs exactly, so sharing does too: granting or
    # revoking `usera` never changes what `UserA` holds.
    for user_id in ("UserA", "usera"):
        stores.permissions.ensure_user(user_id)
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    reader = await client.put(
        f"{base}/permissions", json={"user_id": "UserA", "level": 1}, headers=_as(ALICE)
    )
    assert reader.status_code == 200, reader.text
    manager = await client.put(
        f"{base}/permissions", json={"user_id": "usera", "level": 3}, headers=_as(ALICE)
    )
    assert manager.status_code == 200, manager.text
    assert manager.json()["user_id"] == "usera"
    assert stores.permissions.resolve_space_access(["UserA"], space["id"]) == 1
    assert stores.permissions.resolve_space_access(["usera"], space["id"]) == 3

    revoked = await client.delete(f"{base}/permissions/usera", headers=_as(ALICE))
    assert revoked.status_code == 204, revoked.text
    assert stores.permissions.resolve_space_access(["usera"], space["id"]) is None
    assert stores.permissions.resolve_space_access(["UserA"], space["id"]) == 1
    # Revoking an ID that holds no grant leaves the other spelling's grant alone too.
    missing = await client.delete(f"{base}/permissions/USERA", headers=_as(ALICE))
    assert missing.status_code == 204
    assert stores.permissions.resolve_space_access(["UserA"], space["id"]) == 1


async def test_a_store_that_canonicalizes_aliases_keeps_one_grant_per_person(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deployment whose principals are case-insensitive says so in validate_grants;
    # the routes then share, re-share and revoke under its canonical ID.
    def lowercase(grants: Any) -> list[tuple[str, int]]:
        return [(user_id.lower(), level) for user_id, level in grants]

    monkeypatch.setattr(stores.permissions, "validate_grants", lowercase)
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    first = await client.put(
        f"{base}/permissions", json={"user_id": BOB.upper(), "level": 1}, headers=_as(ALICE)
    )
    assert first.status_code == 200, first.text
    assert first.json()["user_id"] == BOB
    again = await client.put(
        f"{base}/permissions", json={"user_id": "Bob@Example.com", "level": 2}, headers=_as(ALICE)
    )
    assert again.json()["user_id"] == BOB and again.json()["level"] == 2
    grants, _ = stores.permissions.list_for_space(space["id"])
    assert [(grant.user_id, grant.level) for grant in grants] == [(BOB, 2)]
    owner = await client.put(
        f"{base}/permissions", json={"user_id": ALICE.upper(), "level": 1}, headers=_as(ALICE)
    )
    assert owner.status_code == 400 and "owner cannot be granted" in owner.text
    revoked = await client.delete(f"{base}/permissions/{BOB.upper()}", headers=_as(ALICE))
    assert revoked.status_code == 204
    assert stores.permissions.resolve_space_access([BOB], space["id"]) is None


async def test_a_re_share_does_not_read_the_grant_list(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))

    def no_listing(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("one grant must not page through the space's grants")

    monkeypatch.setattr(stores.permissions, "list_for_space", no_listing)
    again = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 2}, headers=_as(ALICE)
    )
    assert again.status_code == 200, again.text
    assert again.json()["user_id"] == BOB and again.json()["level"] == 2


async def test_a_grant_racing_the_spaces_deletion_leaves_no_grant(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    space = await _published(client)
    original = stores.permissions.grant_for_space

    def deleted_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # The space and its grants go just before this grant commits.
        stores.spaces.delete(space["id"])
        stores.permissions.delete_for_space(space["id"])
        return original(*args, **kwargs)

    monkeypatch.setattr(stores.permissions, "grant_for_space", deleted_meanwhile)
    response = await client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": BOB, "level": 1},
        headers=_as(ALICE),
    )
    assert response.status_code == 404
    assert stores.permissions.list_for_space(space["id"]) == ([], None)


async def test_a_space_is_shown_only_beside_a_session_its_viewer_can_read(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    bobs = _own_session(stores, BOB)
    made_up = "0" * 32
    for session_id in (bobs, made_up):
        linked = await client.put(
            f"{base}/sessions/{session_id}", json={"linked": True}, headers=_as(ALICE)
        )
        assert linked.status_code == 404, linked.text
        registered = await client.put(
            f"{base}/session", json={"session_id": session_id}, headers=_as(ALICE)
        )
        assert registered.status_code == 404, registered.text
    assert (await client.get(f"{base}/session", headers=_as(ALICE))).json()["session_id"] is None
    # A session shared with her shows the space, but its agent works for Bob, so it doesn't
    # become her space session, and she can't make it one.
    stores.permissions.grant(ALICE, bobs, LEVEL_EDIT)
    linked = await client.put(f"{base}/sessions/{bobs}", json={"linked": True}, headers=_as(ALICE))
    assert linked.status_code == 200, linked.text
    assert (await client.get(f"{base}/session", headers=_as(ALICE))).json()["session_id"] is None
    registered = await client.put(f"{base}/session", json={"session_id": bobs}, headers=_as(ALICE))
    assert registered.status_code == 403, registered.text
    cited = await client.put(
        f"{base}/sessions/{bobs}",
        json={"linked": True, "handles_actions": False},
        headers=_as(ALICE),
    )
    assert cited.status_code == 200, cited.text

    # Her own session shared with edit access shows it too, and takes no actions either.
    shared = _own_session(stores)
    stores.permissions.grant(BOB, shared, LEVEL_EDIT)
    linked = await client.put(
        f"{base}/sessions/{shared}", json={"linked": True}, headers=_as(ALICE)
    )
    assert linked.status_code == 200, linked.text
    assert (await client.get(f"{base}/session", headers=_as(ALICE))).json()["session_id"] is None
    registered = await client.put(
        f"{base}/session", json={"session_id": shared}, headers=_as(ALICE)
    )
    assert registered.status_code == 403, registered.text

    # Her own private session becomes her space session; shared only with a reader it stays
    # one, and shared with an editor later it stops being used.
    private = _own_session(stores)
    linked = await client.put(
        f"{base}/sessions/{private}", json={"linked": True}, headers=_as(ALICE)
    )
    assert linked.status_code == 200, linked.text
    current = await client.get(f"{base}/session", headers=_as(ALICE))
    assert current.json()["session_id"] == private
    stores.permissions.grant(BOB, private, LEVEL_READ)
    current = await client.get(f"{base}/session", headers=_as(ALICE))
    assert current.json()["session_id"] == private
    stores.permissions.grant(BOB, private, LEVEL_EDIT)
    current = await client.get(f"{base}/session", headers=_as(ALICE))
    assert current.json()["session_id"] is None


async def test_a_home_lookup_names_the_router_session_and_registers_nothing(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = home_space_app(db_uri, tmp_path)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(ALICE)
    ) as client:
        ids = await home_project(client, app, db_uri)
        base = f"/v1/spaces/{ids['space']}"
        before = files_by_content(tmp_path / "spaces")
        with recorded_statements(db_uri) as statements:
            lookup = await client.get(f"{base}/session?project_id={ids['project']}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json() == {
            "session_id": None,
            "version": None,
            "home_session_id": ids["lead"],
        }
        # A lookup changes nothing: no write statement, and no stored byte. Its reads are the
        # request's viewer/account reads (2), the resolver's six (see test_home_router.py), and
        # the router's eligibility check (2), which reuses the loaded conversation and project
        # and reads its grants on a bounded scan.
        reads = [s for s in statements if not s.startswith("PRAGMA")]
        assert [s for s in statements if is_write_statement(s)] == []
        assert len(reads) == 10, len(reads)
        # Every label read is restricted to the keys the lookup needs, never a whole-session scan.
        label_reads = [s for s in reads if "conversation_labels" in s]
        assert label_reads and all('"key" IN (' in s for s in label_reads), label_reads
        assert files_by_content(tmp_path / "spaces") == before
        plain = (await client.get(f"{base}/session")).json()
        assert plain == {"session_id": None, "version": None}

        # A distinct registration in this project reuses the resolver's project-policy check.
        other = (await create_test_session(client))["id"]
        SqlAlchemyConversationStore(db_uri).set_conversation_project(other, ids["project"])
        registered = await client.put(f"{base}/session", json={"session_id": other})
        assert registered.status_code == 200, registered.text
        before = files_by_content(tmp_path / "spaces")
        with recorded_statements(db_uri) as statements:
            lookup = await client.get(f"{base}/session?project_id={ids['project']}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["session_id"] == other
        assert lookup.json()["home_session_id"] == ids["lead"]
        reads = [s for s in statements if not s.startswith("PRAGMA")]
        assert not [s for s in statements if is_write_statement(s)]
        for table in ("projects", "project_shares", "project_identities"):
            assert len([s for s in reads if re.search(rf"\bFROM\s+{table}\b", s)]) == 1
        assert len(reads) == 17, len(reads)
        assert files_by_content(tmp_path / "spaces") == before
        # Reusing the project check never bypasses the session's own editor grants.
        share_session(db_uri, other, BOB, LEVEL_EDIT)
        lookup = await client.get(f"{base}/session?project_id={ids['project']}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["session_id"] is None
        assert lookup.json()["home_session_id"] == ids["lead"]

        # A registration in another project still gets its own project policy check.
        different = await home_project(client, app, db_uri, name="Other board")
        registered = await client.put(f"{base}/session", json={"session_id": different["lead"]})
        assert registered.status_code == 200, registered.text
        share_project(db_uri, different["project"], BOB, LEVEL_EDIT)
        lookup = await client.get(f"{base}/session?project_id={ids['project']}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["session_id"] is None
        assert lookup.json()["home_session_id"] == ids["lead"]

        # Sharing the project invalidates an ordinary session's earlier private registration.
        non_router = (await create_test_session(client))["id"]
        SqlAlchemyConversationStore(db_uri).set_conversation_project(non_router, ids["project"])
        registered = await client.put(f"{base}/session", json={"session_id": non_router})
        assert registered.status_code == 200, registered.text
        share_project(db_uri, ids["project"], BOB, LEVEL_EDIT)
        lookup = await client.get(f"{base}/session?project_id={ids['project']}")
        assert lookup.status_code == 200, lookup.text
        assert lookup.json()["home_session_id"] == ids["lead"]
        refused = await client.put(f"{base}/session", json={"session_id": non_router})
        assert refused.status_code == 403, refused.text

        revision = await client.post(
            f"{base}/revisions",
            json={"html": "<main>Home</main>", "sdk_version": 1, "actions": [_ACTION]},
        )
        assert revision.status_code == 201, revision.text
        publication = await client.post(
            f"{base}/publish", json={"revision_id": revision.json()["id"], "if_version": None}
        )
        assert publication.status_code == 200, publication.text
        action_body = {
            "action": "run_card",
            "params": {"cardId": "first"},
            "operation_id": "home-action",
        }
        action = await client.post(f"{base}/actions", json=action_body)
        assert action.status_code == 201, action.text
        # The old registration remains stored, so delivery must recheck the exact target session.
        refused = await client.post(
            f"{base}/actions/{action.json()['id']}/delivery", json={"session_id": non_router}
        )
        assert refused.status_code == 403, refused.text
        replay = await client.post(f"{base}/actions", json=action_body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["delivered"] is False

        # Read access to another owner's project session cannot borrow the router's authority.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=as_user(BOB)
        ) as bob_client:
            read_only = (await create_test_session(bob_client))["id"]
        SqlAlchemyConversationStore(db_uri).set_conversation_project(read_only, ids["project"])
        share_session(db_uri, read_only, ALICE, LEVEL_READ)
        refused = await client.put(f"{base}/session", json={"session_id": read_only})
        assert refused.status_code == 403, refused.text

        # The browser's shared-Home lifecycle uses the same session_id-only write.
        registered = await client.put(
            f"{base}/session", json={"session_id": ids["lead"]}, headers=as_user(ALICE)
        )
        assert registered.status_code == 200, registered.text
        assert (await client.get(f"{base}/session")).json()["session_id"] == ids["lead"]

        # The Home authorization belongs to this Space, never another Space owned by Alice.
        unrelated = await client.put(
            f"/v1/spaces/{different['space']}/session", json={"session_id": ids["lead"]}
        )
        assert unrelated.status_code == 403, unrelated.text
        delivery = await client.post(
            f"{base}/actions/{action.json()['id']}/delivery", json={"session_id": ids["lead"]}
        )
        assert delivery.status_code == 200, delivery.text
        replay = await client.post(f"{base}/actions", json=action_body)
        assert replay.status_code == 201, replay.text
        assert replay.json()["delivered"] is True

        # Changing the linked Home invalidates this Space's existing registration.
        from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore

        settings = SqlAlchemyFactorySettingsStore(db_uri)
        settings.update(
            ids["project"], actor_user_id=ALICE, changes={"home_space_id": different["space"]}
        )
        assert (await client.get(f"{base}/session")).json()["session_id"] is None
        refused = await client.put(f"{base}/session", json={"session_id": ids["lead"]})
        assert refused.status_code == 403, refused.text
        settings.update(
            ids["project"], actor_user_id=ALICE, changes={"home_space_id": ids["space"]}
        )

        # Caps and a stale binding also invalidate an existing browser registration.
        from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
        from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

        conversations = SqlAlchemyConversationStore(db_uri)
        conversations.set_labels(ids["lead"], {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
        with recorded_statements(db_uri) as statements:
            capped_lookup = await client.get(f"{base}/session")
        assert capped_lookup.status_code == 200, capped_lookup.text
        assert capped_lookup.json()["session_id"] is None
        for table in ("conversations", "projects"):
            object_reads = [sql for sql in statements if re.search(rf"\bFROM\s+{table}\b", sql)]
            assert len(object_reads) == 1, (table, object_reads)
        assert not [sql for sql in statements if is_write_statement(sql)]
        refused = await client.put(f"{base}/session", json={"session_id": ids["lead"]})
        assert refused.status_code == 403, refused.text
        conversations.delete_label(ids["lead"], TURN_LEVEL_CAP_LABEL)
        assert app.state.factory.identities.set_active_session(
            ids["project"], LEAD_IDENTITY_UUID, None
        )
        assert (await client.get(f"{base}/session")).json()["session_id"] is None
        refused = await client.post(
            f"{base}/actions/{action.json()['id']}/delivery", json={"session_id": ids["lead"]}
        )
        assert refused.status_code == 403, refused.text
        assert app.state.factory.identities.set_active_session(
            ids["project"], LEAD_IDENTITY_UUID, ids["lead"]
        )

        # Once the router session is shared with an editor, it is no longer eligible: the lookup
        # routes nowhere, and the viewer's registration of it stops taking actions.
        share_session(db_uri, ids["lead"], BOB, LEVEL_EDIT)
        refused = (await client.get(f"{base}/session?project_id={ids['project']}")).json()
        assert refused["home_session_id"] is None
        assert (await client.get(f"{base}/session")).json()["session_id"] is None
        refused_delivery = await client.post(
            f"{base}/actions/{action.json()['id']}/delivery", json={"session_id": ids["lead"]}
        )
        assert refused_delivery.status_code == 403, refused_delivery.text


async def test_viewers_read_only_the_published_revision(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    draft = await client.post(
        f"{base}/revisions",
        json={
            "html": "<p>Synthetic draft</p>",
            "sdk_version": 1,
            "capabilities": [],
            "collections": {},
        },
        headers=_as(ALICE),
    )
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))
    hidden = await client.get(f"{base}/revisions/{draft.json()['id']}", headers=_as(BOB))
    assert hidden.status_code == 404 and "Synthetic draft" not in hidden.text
    published = await client.get(
        f"{base}/revisions/{space['published_revision']}", headers=_as(BOB)
    )
    assert published.status_code == 200
    own = await client.get(f"{base}/revisions/{draft.json()['id']}", headers=_as(ALICE))
    assert own.json()["html"] == "<p>Synthetic draft</p>"


async def test_an_account_deleted_after_its_request_authenticated_writes_nothing(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    # The account is gone by the time the space routes look up its registration: with none,
    # the write would land where the account's cleanup never looks.
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(stores.db_uri)
    accounts.create_user_with_password("carol@example.com", "carol-hash")
    assert accounts.delete_user("carol@example.com") is True

    refused = await client.post(
        "/v1/spaces", json={"name": "Late board"}, headers=_as("carol@example.com")
    )

    assert refused.status_code == 401, refused.text
    assert list(stores.spaces.iter_owned("carol@example.com")) == []
    assert not (stores.root / "owners").exists() or not any(
        stores.root.joinpath("owners").iterdir()
    )


async def test_an_account_activated_from_a_sharing_placeholder_uses_spaces(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    # Sharing made a placeholder row without a registration; an administrator then set a
    # password. The live account is itself: it uses spaces, with no registration.
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(stores.db_uri)
    stores.permissions.ensure_user("erin@example.com")
    accounts.update_password("erin@example.com", "erin-hash")
    account = accounts.get_user("erin@example.com")
    assert account is not None and account.account_generation is not None
    # As the accounts login binds it: the request carries the account's generation.
    with account_authority_scope("erin@example.com", account.account_generation):
        assert stores.permissions.outlived_accounts(["erin@example.com"]) == set()
        created = await client.post(
            "/v1/spaces", json={"name": "Erin's board"}, headers=_as("erin@example.com")
        )
        assert created.status_code == 201, created.text
        listed = await client.get("/v1/spaces", headers=_as("erin@example.com"))
    assert [item["id"] for item in listed.json()["items"]] == [created.json()["id"]]


def test_a_request_that_outlived_its_account_names_no_registration(
    stores: SimpleNamespace,
) -> None:
    # Authenticated as one account, whose name was then deleted and registered again: the
    # new account's registration is not this request's.
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(stores.db_uri)
    old = accounts.create_user_with_password("dave@example.com", "dave-hash")
    assert accounts.delete_user("dave@example.com") is True
    new = accounts.create_user_with_password("dave@example.com", "dave-hash-2")
    assert new.account_generation != old.account_generation

    with account_authority_scope("dave@example.com", old.account_generation):
        assert stores.permissions.account_registrations(["dave@example.com"]) == {}
        assert stores.permissions.outlived_accounts(["dave@example.com"]) == {"dave@example.com"}
    with account_authority_scope("dave@example.com", new.account_generation):
        assert "dave@example.com" in stores.permissions.account_registrations(["dave@example.com"])


async def test_a_create_waiting_too_long_for_the_owner_index_is_busy_and_retryable(
    client: httpx.AsyncClient, stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from filelock import FileLock

    import omnigent.stores.space_store.local as local_module

    first = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    assert first.status_code == 201
    owner_dir = stores.spaces._owner_dir(ALICE, first.json().get("owner_registration"))
    monkeypatch.setattr(local_module, "_OWNER_INDEX_WAIT_S", 0.05)
    # Another process updating Alice's owner index meanwhile.
    held = FileLock(str(stores.root / ".locks" / f"{owner_dir.name}.lock"))
    with held:
        busy = await client.post("/v1/spaces", json={"name": "Second"}, headers=_as(ALICE))
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    assert busy.json()["error"]["details"] == {"reason": "busy", "retryable": True}
    again = await client.post("/v1/spaces", json={"name": "Second"}, headers=_as(ALICE))
    assert again.status_code == 201


async def test_one_request_runs_one_volume_cleanup_step(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    """A request that opens several sequential record scopes still triggers the
    volume store's piggybacked cleanup exactly once."""
    import omnigent.stores.space_store.databricks_volume as volume_module
    from tests.stores.fake_databricks_files import (
        FakeDatabricksFiles,
        FakeWorkspaceClient,
        InProcessLocks,
    )

    files = FakeDatabricksFiles()
    store = volume_module.DatabricksVolumeSpaceStore(
        "dbfs:/Volumes/test/catalog/vol/spaces",
        lock_coordinator=InProcessLocks(),
        workspace_client=FakeWorkspaceClient(files),
        maintain=True,
    )
    volume_stores = SimpleNamespace(
        db_uri=stores.db_uri,
        conversations=stores.conversations,
        permissions=stores.permissions,
        spaces=store,
    )
    async for client in _client(_app(volume_stores, tmp_path)):
        space = await _published(client, actions=[_ACTION])
        handle = store.space_files(space["id"])
        handle.mkdirs("data/old")
        handle.create_json("data/old/x.json", {"n": 1})
        handle.delete_tree("data/old")  # one pending note

        base = f"/v1/spaces/{space['id']}"
        files.reset_calls()
        # One request whose document create opens several sequential record
        # scopes (reserve, create, release): the request's single cleanup
        # step lists the trash once, whatever the scope count.
        created = await client.post(
            f"{base}/rpc",
            json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        assert created.status_code == 200, created.text
        record_id = created.json()["result"]["id"]
        trash_lists = [
            call for call in files.calls if call.startswith("list:") and "/.trash" in call
        ]
        assert len(trash_lists) == 1, files.calls
        # The step's own outcome: the small pending tree and its note are
        # gone after the one step, and the request's record reads back.
        notes = [
            path
            for path, entry in files.tree().items()
            if "/.trash/" in path and not entry.is_directory
        ]
        assert notes == [], "the pending note drained within the one step"
        assert not [
            path for path in files.tree() if f"/spaces/{space['id']}/files/data/old" in path
        ], "the retired tree drained within the one step"
        read = await client.post(
            f"{base}/rpc", json=_rpc(space, "get", id=record_id), headers=_as(ALICE)
        )
        assert read.status_code == 200, read.text
        assert read.json()["result"]["value"]["title"] == "Ship", read.text

        # A second pending note before the next request: the request's
        # accounting has reset, so it runs its own single step again.
        handle.mkdirs("data/second")
        handle.create_json("data/second/y.json", {"n": 2})
        handle.delete_tree("data/second")
        files.reset_calls()
        second = await client.post(
            f"{base}/rpc",
            json=_rpc(space, "create", value={"title": "Second"}, operation_id="c2"),
            headers=_as(ALICE),
        )
        assert second.status_code == 200, second.text
        trash_lists = [
            call for call in files.calls if call.startswith("list:") and "/.trash" in call
        ]
        assert len(trash_lists) == 1, "the second request ran its own step"
        assert not [
            path for path in files.tree() if f"/spaces/{space['id']}/files/data/second" in path
        ], "the second pending tree drained within the second step"


async def test_a_volume_store_lock_failure_answers_busy_through_the_route(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real volume-store coordination failure crosses the request boundary as
    the structured retryable busy answer, not an unhandled 500."""
    import omnigent.stores.space_store.databricks_volume as volume_module
    from tests.stores.fake_databricks_files import (
        FakeDatabricksFiles,
        FakeWorkspaceClient,
        InProcessLocks,
    )

    # The route's busy translation is the claim; the store's own PostgreSQL
    # cases cover real advisory-lock exclusion.
    monkeypatch.setattr(volume_module, "_LOCK_WAIT_S", 0.05)
    files = FakeDatabricksFiles()
    store = volume_module.DatabricksVolumeSpaceStore(
        "dbfs:/Volumes/test/catalog/vol/spaces",
        lock_coordinator=InProcessLocks(),
        workspace_client=FakeWorkspaceClient(files),
    )
    volume_stores = SimpleNamespace(
        db_uri=stores.db_uri,
        conversations=stores.conversations,
        permissions=stores.permissions,
        spaces=store,
    )
    async for client in _client(_app(volume_stores, tmp_path)):
        first = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
        assert first.status_code == 201
        # Hold Alice's owner index from this thread: the create's lock
        # acquisition times out and the store answers Busy at the boundary.
        owner_dir = store._owner_dir(ALICE, first.json().get("owner_registration"))
        with store._name_lock(owner_dir, "index", query_name="hold_index", timeout_s=10):
            busy = await client.post("/v1/spaces", json={"name": "Second"}, headers=_as(ALICE))
        assert busy.status_code == 503
        assert busy.headers["retry-after"] == "1"
        error = busy.json()["error"]
        assert error["code"] == "UNAVAILABLE"
        assert error["details"] == {"reason": "busy", "retryable": True}
        again = await client.post("/v1/spaces", json={"name": "Second"}, headers=_as(ALICE))
        assert again.status_code == 201
        break


async def test_store_conflicts_carry_their_reason_and_busy_ones_are_retryable() -> None:
    from omnigent.server.spaces import space_failure
    from omnigent.stores.space_store import Conflict

    stale = space_failure(
        Conflict("changed", reason="version_mismatch", current_version="v2"), "req-9"
    )
    assert stale.status_code == 409
    assert json.loads(bytes(stale.body))["error"] == {
        "code": "CONFLICT",
        "message": "changed",
        "request_id": "req-9",
        "details": {"reason": "version_mismatch", "current_version": "v2"},
    }
    busy = space_failure(Conflict("busy", reason="busy"), "req-10")
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    error = json.loads(bytes(busy.body))["error"]
    assert error["code"] == "UNAVAILABLE"
    assert error["details"] == {"reason": "busy", "retryable": True}


@pytest.mark.parametrize("features", ["spaces", ""])
async def test_the_app_has_account_deletion_remove_spaces_only_with_the_feature(
    stores: SimpleNamespace, tmp_path: Path, features: str
) -> None:
    from omnigent.server.accounts_store import SqlAlchemyAccountStore
    from omnigent.spaces.accounts import DeletedAccountSpaces

    accounts = SqlAlchemyAccountStore(stores.db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    create_app(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        agent_store=SqlAlchemyAgentStore(stores.db_uri),
        file_store=SqlAlchemyFileStore(stores.db_uri),
        conversation_store=stores.conversations,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=stores.permissions,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        account_store=accounts,
        space_store=stores.spaces,
    )
    assert isinstance(accounts._spaces, DeletedAccountSpaces)
    # With spaces off, deleting an account doesn't touch the space store.
    assert accounts._spaces._enabled() is bool(features)


def test_a_session_id_that_is_not_a_uuid_is_left_to_the_permission_store(
    stores: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Deployments can plug in stores whose session IDs are not UUIDs (for example decimal IDs);
    # the permission store, not the ID's format, decides. The stub stands in for such a
    # deployment's access check.
    import omnigent.server.spaces as space_routes

    def check(user_id: str | None, session_id: str, *_args: object, **_kwargs: object) -> bool:
        if session_id == "not-parseable":
            raise ValueError("bad id")
        return user_id == ALICE and session_id == "102717306144392"

    monkeypatch.setattr(space_routes, "check_session_access", check)
    can_read = space_routes.viewer_can_read_session
    perms, convs = stores.permissions, stores.conversations
    assert can_read(ALICE, "102717306144392", perms, convs)
    assert not can_read(BOB, "102717306144392", perms, convs)
    assert not can_read(ALICE, "not-parseable", perms, convs)
    # Single-user mode has no permission store and takes any well-formed ID.
    assert can_read(ALICE, "0" * 32, None, convs)
    assert not can_read(ALICE, "102717306144392", None, convs)


async def _every_page(
    client: httpx.AsyncClient, path: str, user: str, key: str = "items"
) -> list[list[str]]:
    pages: list[list[str]] = []
    cursor = None
    while True:
        params = {"limit": "1", **({"cursor": cursor} if cursor else {})}
        body = (await client.get(path, params=params, headers=_as(user))).json()
        pages.append([item["id"] for item in body[key]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages


async def test_own_and_shared_lists_page_with_a_cursor(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    made = []
    for n in range(3):
        created = await client.post("/v1/spaces", json={"name": f"Board {n}"}, headers=_as(ALICE))
        made.append(created.json()["id"])
        granted = await client.put(
            f"/v1/spaces/{made[-1]}/permissions",
            json={"user_id": BOB, "level": 1},
            headers=_as(ALICE),
        )
        assert granted.status_code == 200, granted.text
    owned = await _every_page(client, "/v1/spaces", ALICE)
    assert [len(page) for page in owned] == [1, 1, 1] and [
        item for page in owned for item in page
    ] == sorted(made)
    shared = await _every_page(client, "/v1/spaces/shared", BOB)
    assert sorted([item for page in shared for item in page]) == sorted(made)
    for path in ("/v1/spaces", f"/v1/spaces/{made[0]}/actions"):
        # Not a number, a digit Python reads but isn't ASCII, and one too long to convert.
        for limit in ("nope", "\u0663", "9" * 4301):
            bad = await client.get(path, params={"limit": limit}, headers=_as(ALICE))
            assert bad.status_code == 400, (path, limit[:8], bad.text)
            assert bad.json()["error"]["code"] == "INVALID_ARGUMENT"

    # The pins and the spaces shown beside a session page the same way, in their order.
    session = _own_session(stores, ALICE)
    for space_id in made:
        pinned = await client.put(
            f"/v1/spaces/{space_id}/pin", json={"pinned": True}, headers=_as(ALICE)
        )
        assert pinned.status_code == 200, pinned.text
        linked = await client.put(
            f"/v1/spaces/{space_id}/sessions/{session}",
            json={"linked": True},
            headers=_as(ALICE),
        )
        assert linked.status_code == 200, linked.text
    pins = await _every_page(client, "/v1/spaces/shelf", ALICE, key="pinned")
    assert pins == [[space_id] for space_id in made]
    beside = await _every_page(client, f"/v1/spaces/sessions/{session}", ALICE)
    assert beside == [[space_id] for space_id in made]
    bad_cursor = await client.get(
        "/v1/spaces/shelf", params={"cursor": "nope"}, headers=_as(ALICE)
    )
    assert bad_cursor.status_code == 400


def test_the_published_api_states_the_statuses_and_nullable_fields_the_routes_use() -> None:
    # The creates answer 201, and an action update clears ``summary``/``session_id`` with null.
    spec = json.loads((Path(__file__).resolve().parents[3] / "openapi.json").read_text())
    paths = spec["paths"]
    for path in ("/v1/spaces", "/v1/spaces/{app_id}/revisions", "/v1/spaces/{app_id}/comments"):
        assert "201" in paths[path]["post"]["responses"], path
        assert "200" not in paths[path]["post"]["responses"], path
    update = paths["/v1/spaces/{app_id}/actions/{action_id}"]["patch"]
    fields = update["requestBody"]["content"]["application/json"]["schema"]["properties"]
    assert fields["summary"]["type"] == ["string", "null"]
    assert fields["session_id"]["type"] == ["string", "null"]


async def test_a_viewer_copies_a_shared_space_with_its_data(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    created = await client.post(
        f"{base}/rpc",
        json=_rpc(space, "create", id="t1", value={"title": "Shared"}, operation_id="a1"),
        headers=_as(ALICE),
    )
    assert created.status_code == 200, created.text
    assert (await client.post(f"{base}/copy", json={}, headers=_as(BOB))).status_code == 404
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))

    copied = await client.post(f"{base}/copy", json={"include_data": True}, headers=_as(BOB))

    assert copied.status_code == 201, copied.text
    copy = copied.json()
    assert copy["owner_id"] == BOB and copy["permissions"]["manage"] is True
    listed = await client.post(
        f"/v1/spaces/{copy['id']}/rpc", json=_rpc(copy, "list"), headers=_as(BOB)
    )
    assert [item["value"] for item in listed.json()["result"]["items"]] == [{"title": "Shared"}]
    assert (await client.get(f"/v1/spaces/{copy['id']}", headers=_as(ALICE))).status_code == 404


async def test_a_copy_with_data_needs_the_data_read_approval(client: httpx.AsyncClient) -> None:
    created = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    base = f"/v1/spaces/{created.json()['id']}"
    revision = await client.post(
        f"{base}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.write"],
            "collections": _CARDS,
        },
        headers=_as(ALICE),
    )
    published = await client.post(
        f"{base}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    await client.put(f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE))

    refused = await client.post(f"{base}/copy", json={"include_data": True}, headers=_as(BOB))

    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
    assert (await client.get("/v1/spaces", headers=_as(BOB))).json()["items"] == []
    copied = await client.post(f"{base}/copy", json={}, headers=_as(BOB))
    assert copied.status_code == 201, copied.text


async def test_a_template_grantee_creates_their_own_space_without_opening_it(
    client: httpx.AsyncClient, events: list[object]
) -> None:
    # A space-mode space takes no template grants, and a template-mode one only those.
    plain = await _published(client)
    wrong = await client.put(
        f"/v1/spaces/{plain['id']}/permissions",
        json={"user_id": BOB, "level": 0},
        headers=_as(ALICE),
    )
    assert wrong.status_code == 400, wrong.text
    space = await _published(client, as_template=True)
    base = f"/v1/spaces/{space['id']}"
    assert space["share_mode"] == "template"
    viewer = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
    )
    assert viewer.status_code == 400, viewer.text
    granted = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 0}, headers=_as(ALICE)
    )
    assert granted.status_code == 200, granted.text
    back = await client.put(f"{base}/share-mode", json={"mode": "space"}, headers=_as(ALICE))
    assert back.status_code == 409, back.text
    assert back.json()["error"]["details"]["reason"] == "mode_fixed"

    template_id = space["template_id"]
    assert (await client.get(base, headers=_as(BOB))).status_code == 404
    assert (await client.get("/v1/spaces/shared", headers=_as(BOB))).json()["items"] == []
    summary = await client.get(f"/v1/spaces/templates/{template_id}", headers=_as(BOB))
    assert summary.status_code == 200 and summary.json()["owner_email"] == ALICE
    templates = (await client.get("/v1/spaces/templates", headers=_as(BOB))).json()["items"]
    assert [item["template_id"] for item in templates] == [template_id]

    use = f"/v1/spaces/templates/{template_id}/use"
    made = await client.post(use, json={}, headers=_as(BOB))
    assert made.status_code == 201, made.text
    assert made.json()["owner_id"] == BOB and made.json()["published_revision"]
    assert (await client.post(use, json={}, headers=_as("carol@example.com"))).status_code == 404
    # The owner's two blank spaces from the setup, then the template use; the denied use adds none.
    created_events = [event for event in events if type(event).__name__ == "SpaceCreatedEvent"]
    assert [event.source for event in created_events] == ["blank", "blank", "template"]


async def test_a_space_is_created_as_a_template_only_when_asked(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/v1/spaces", json={"name": "Course", "as_template": True}, headers=_as(ALICE)
    )
    assert created.status_code == 201 and created.json()["share_mode"] == "template"
    assert created.json()["template_id"]
    plain = await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    assert plain.json()["share_mode"] == "space"
    invalid = await client.post(
        "/v1/spaces", json={"name": "Course", "as_template": "yes"}, headers=_as(ALICE)
    )
    assert invalid.status_code == 400, invalid.text


async def test_the_share_mode_is_fixed_at_creation(client: httpx.AsyncClient) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    same = await client.put(f"{base}/share-mode", json={"mode": "space"}, headers=_as(ALICE))
    assert same.status_code == 200 and same.json()["share_mode"] == "space", same.text
    switched = await client.put(
        f"{base}/share-mode", json={"mode": "template"}, headers=_as(ALICE)
    )
    assert switched.status_code == 409, switched.text
    assert switched.json()["error"]["code"] == "CONFLICT"
    assert switched.json()["error"]["details"]["reason"] == "mode_fixed"
    assert (await client.get(base, headers=_as(ALICE))).json()["share_mode"] == "space"


async def test_an_agent_cannot_publish_a_template_but_its_owner_can(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    template = await client.post(
        "/v1/spaces", json={"name": "Course", "as_template": True}, headers=_as(ALICE)
    )
    space = template.json()
    base = f"/v1/spaces/{space['id']}"
    revision = await client.post(
        f"{base}/revisions",
        json={"html": "<main>Course</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    body = {"revision_id": revision.json()["id"], "if_version": None}

    refused = await client.post(f"{base}/publish", json=body, headers=agent)
    assert refused.status_code == 403, refused.text
    assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
    assert (await client.get(base, headers=_as(ALICE))).json()["published_revision"] is None

    published = await client.post(f"{base}/publish", json=body, headers=_as(ALICE))
    assert published.status_code == 200, published.text
    assert published.json()["published_revision"] == revision.json()["id"]


async def test_an_agent_still_publishes_a_space(
    client: httpx.AsyncClient, stores: SimpleNamespace
) -> None:
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    space = (await client.post("/v1/spaces", json={"name": "Board"}, headers=agent)).json()
    revision = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={"html": "<main>Board</main>", "sdk_version": 1, "capabilities": []},
        headers=agent,
    )
    published = await client.post(
        f"/v1/spaces/{space['id']}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=agent,
    )
    assert published.status_code == 200, published.text


async def test_a_template_is_used_with_or_without_its_sample_data(
    client: httpx.AsyncClient,
) -> None:
    seeded = {"cards": [{"id": "c1", "value": {"title": "Sample"}}]}
    space = await _published(client, as_template=True, defaults=seeded)
    use = f"/v1/spaces/templates/{space['template_id']}/use"

    async def card_count(made: dict) -> int:
        listed = await client.post(
            f"/v1/spaces/{made['id']}/rpc", json=_rpc(made, "list"), headers=_as(ALICE)
        )
        assert listed.status_code == 200, listed.text
        return len(listed.json()["result"]["items"])

    with_samples = await client.post(use, json={}, headers=_as(ALICE))
    assert await card_count(with_samples.json()) == 1
    bare = await client.post(use, json={"sample_data": False}, headers=_as(ALICE))
    assert bare.status_code == 201, bare.text
    assert bare.json()["published_revision"]
    assert await card_count(bare.json()) == 0
    invalid = await client.post(use, json={"sample_data": "no"}, headers=_as(ALICE))
    assert invalid.status_code == 400, invalid.text


async def test_owners_see_their_own_published_templates_first(
    client: httpx.AsyncClient,
) -> None:
    await _published(client)  # A space, not a template, listed before the template below.
    unpublished = await client.post(
        "/v1/spaces", json={"name": "Draft", "as_template": True}, headers=_as(ALICE)
    )
    assert unpublished.status_code == 201
    template = await _published(client, as_template=True)

    listed = (await client.get("/v1/spaces/templates", headers=_as(ALICE))).json()["items"]
    assert [(item["template_id"], item["shared_via"]) for item in listed] == [
        (template["template_id"], "owner")
    ]
    # A small page can come back empty while the spaces before the template are read, and
    # still continues to it.
    found, cursor = [], None
    for _ in range(10):
        query = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        page = (await client.get("/v1/spaces/templates", params=query, headers=_as(ALICE))).json()
        found += [item["template_id"] for item in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert found == [template["template_id"]]


async def test_a_template_draft_is_pending_for_its_owner_until_it_is_published(
    client: httpx.AsyncClient,
) -> None:
    template = await client.post(
        "/v1/spaces", json={"name": "Course", "as_template": True}, headers=_as(ALICE)
    )
    base = f"/v1/spaces/{template.json()['id']}"
    draft = await client.post(
        f"{base}/revisions",
        json={"html": "<main>Course</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    revision_id = draft.json()["id"]
    pending = await client.get(base, headers=_as(ALICE))
    assert pending.json()["pending_revision_id"] == revision_id
    published = await client.post(
        f"{base}/publish",
        json={"revision_id": revision_id, "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    assert (await client.get(base, headers=_as(ALICE))).json()["pending_revision_id"] is None


async def test_templates_are_the_owners_where_spaces_cant_be_shared(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    unshared = SimpleNamespace(
        **{**vars(stores), "permissions": SqlAlchemyPermissionStore(stores.db_uri)}
    )
    async for client in _client(_app(unshared, tmp_path)):
        info = (await client.get("/v1/info")).json()
        # Templates are the owner's without sharing, so they're on; sharing is off.
        assert info["space_sharing"] is False and info["space_templates"] is True
        assert info["space_template_links"] is True and info["space_template_sample_data"] is True
        # Nothing lists shares there, so Shared with you is what the viewer has opened.
        assert info["space_shared_listing"] is False
        assert info["space_shared_list"] is False
        space = await _published(client, as_template=True)
        template_id = space["template_id"]
        # The owner lists, reads and uses her template; nobody else reaches it.
        listed = await client.get("/v1/spaces/templates", headers=_as(ALICE))
        assert [item["shared_via"] for item in listed.json()["items"]] == ["owner"]
        page = await client.get(f"/v1/spaces/templates/{template_id}", headers=_as(ALICE))
        assert page.status_code == 200, page.text
        assert page.json()["revision"]["html"] == "<main>Board</main>"
        assert page.json()["revision"]["collection_defaults"] == {}
        made = await client.post(
            f"/v1/spaces/templates/{template_id}/use", json={}, headers=_as(ALICE)
        )
        assert made.status_code == 201, made.text
        assert made.json()["owner_id"] == ALICE
        other = await client.get(f"/v1/spaces/templates/{template_id}", headers=_as(BOB))
        assert other.status_code == 404, other.text
        assert (await client.get("/v1/spaces/templates", headers=_as(BOB))).json()["items"] == []


async def test_template_links_work_through_a_deployments_own_access_rules(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    """A store backed by folder permissions: its template IDs differ from space IDs, it keeps
    no grants in the permission store, and it decides template use itself."""
    from omnigent.spaces.access import FULL_ACCESS, NO_ACCESS, SharedPage, SpaceAccess
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.space_store.local import LocalSpaceStore

    class FolderStore(LocalSpaceStore):
        def template_id(self, space_id: str) -> str:
            return f"template-{space_id}"

        def template_files(self, template_id: str):  # type: ignore[no-untyped-def]
            owned = [path.name for path in (self._root / "spaces").iterdir()]
            match = next((g for g in owned if self.template_id(g) == template_id), None)
            return super().template_files(match) if match else None

    class FolderAccess(SpaceAccess):
        def permissions(self, viewer_id, space):  # type: ignore[no-untyped-def]
            return FULL_ACCESS if viewer_id == space.owner_id else NO_ACCESS

        def shared_with(self, viewer_id, *, limit=100, cursor=None):  # type: ignore[no-untyped-def]
            return SharedPage([], None)

        @property
        def lists_shared(self) -> bool:
            return False

        def can_use_template(self, viewer_id, template_id, owner_id, owner_registration=None):  # type: ignore[no-untyped-def]
            return viewer_id == BOB  # Read on the code/ folder, granted elsewhere.

    folder = FolderStore(str(tmp_path / "folder"))
    custom = SimpleNamespace(
        **{
            **vars(stores),
            "spaces": folder,
            "permissions": SqlAlchemyPermissionStore(stores.db_uri),
        }
    )
    async for client in _client(_app(custom, tmp_path, space_access=FolderAccess())):
        info = (await client.get("/v1/info")).json()
        assert info["space_sharing"] is False and info["space_template_links"] is True
        space = await _published(client, as_template=True)
        template_id = space["template_id"]
        assert template_id != space["id"]
        summary = await client.get(f"/v1/spaces/templates/{template_id}", headers=_as(BOB))
        assert summary.status_code == 200, summary.text
        made = await client.post(
            f"/v1/spaces/templates/{template_id}/use", json={}, headers=_as(BOB)
        )
        assert made.status_code == 201 and made.json()["owner_id"] == BOB, made.text


@pytest.mark.parametrize("mode", [SharingMode.READ_ONLY, SharingMode.RESTRICTED_READ_ONLY])
async def test_read_only_sharing_takes_template_and_view_grants_only(
    stores: SimpleNamespace, tmp_path: Path, mode: SharingMode
) -> None:
    app = _app(stores, tmp_path)
    app.state.sharing_mode = lambda: mode
    async for client in _client(app):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        for level in (2, 3):
            refused = await client.put(
                f"{base}/permissions", json={"user_id": BOB, "level": level}, headers=_as(ALICE)
            )
            assert refused.status_code == 403, refused.text
        viewer = await client.put(
            f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
        )
        assert viewer.status_code == 200, viewer.text
        await client.delete(f"{base}/permissions/{BOB}", headers=_as(ALICE))
        template = await _published(client, as_template=True)
        granted = await client.put(
            f"/v1/spaces/{template['id']}/permissions",
            json={"user_id": BOB, "level": 0},
            headers=_as(ALICE),
        )
        assert granted.status_code == 200, granted.text


async def test_a_description_makes_an_unbuilt_draft_that_the_list_shows_until_it_is_built(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/v1/spaces",
        json={"name": "Reading list", "description": "A reading list for my team"},
        headers=_as(ALICE),
    )
    assert created.status_code == 201, created.text
    space = created.json()
    assert space["draft"] == {"description": "A reading list for my team"}
    listed = (await client.get("/v1/spaces", headers=_as(ALICE))).json()["items"]
    assert [item["draft"] for item in listed] == [space["draft"]]
    # Not a draft for anyone it is shared with.
    await client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": BOB, "level": 1},
        headers=_as(ALICE),
    )
    shared = await client.get(f"/v1/spaces/{space['id']}", headers=_as(BOB))
    assert shared.status_code == 200 and shared.json()["draft"] is None

    too_long = await client.post(
        "/v1/spaces", json={"name": "Long", "description": "x" * 17000}, headers=_as(ALICE)
    )
    assert too_long.status_code == 400
    assert (await client.get("/v1/info")).json()["space_drafts"] is True


# -- audit attributes and anonymous events -----------------------------------------------

_CONTENT_MARKERS = (
    "SECRETTITLE",
    "SECRETDESCRIPTION",
    "SECRETHTML",
    "SECRETGUIDE",
    "SECRETRECORD",
    "SECRETCOMMENT",
    "secretaction",
    "SECRETPARAM",
)


@dataclass
class _AuditRows:
    rows: list[dict]
    sink: Any

    def collected(self) -> list[dict]:
        """The rows written so far, once the sink has written its queue."""
        self.sink.flush()
        return list(self.rows)

    async def settled(self, operation: str, ends: int = 1) -> list[dict]:
        """The rows once *operation* has *ends* end rows.

        The middleware writes an end row after the response is sent, so a read straight
        after the request can miss it.
        """
        await poll_until_async(lambda: len(_ends(self.collected(), operation)) >= ends)
        return self.collected()


@pytest.fixture()
def audit(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Route the request audit rows into a list, as the debug-log sink does in production."""
    monkeypatch.setattr(dl.DebugLogHandler, "_FLUSH_WAIT", 0.01)
    monkeypatch.setattr(dl, "_active_sink", None)
    rows: list[dict] = []
    dl.attach_debug_log_sink([], source="server", level=logging.INFO, send=rows.extend)
    sink = dl._active_sink
    assert sink is not None
    try:
        yield _AuditRows(rows, sink)
    finally:
        dl.audit_event_logger().removeHandler(sink)
        dl.sse_event_logger().removeHandler(sink)
        sink.close()


def _ends(rows: list[dict], operation: str) -> list[dict]:
    return [
        row
        for row in rows
        if row["event_name"] == operation and row["attributes"].get("phase") in ("ok", "error")
    ]


def _starts(rows: list[dict], operation: str) -> list[dict]:
    return [
        row
        for row in rows
        if row["event_name"] == operation and row["attributes"].get("phase") == "start"
    ]


@pytest.fixture()
def events(monkeypatch: pytest.MonkeyPatch) -> list[object]:
    """The anonymous events the routes emit, in order."""
    captured: list[object] = []
    monkeypatch.setattr(spaces_routes, "_tel_emit", captured.append)
    return captured


async def test_space_routes_put_their_facts_on_the_end_row(
    client: httpx.AsyncClient, audit: _AuditRows
) -> None:
    created = await client.post(
        "/v1/spaces",
        json={"name": "Board", "description": "A board"},
        headers=_as(ALICE),
    )
    assert created.status_code == 201, created.text
    space_id = created.json()["id"]
    revision = await client.post(
        f"/v1/spaces/{space_id}/revisions",
        json={
            "html": "<main>Board</main>",
            "sdk_version": 1,
            "capabilities": ["data.read"],
            "collections": _CARDS,
            "actions": [_ACTION],
            "guide": "Guide text",
        },
        headers=_as(ALICE),
    )
    assert revision.status_code == 201, revision.text
    published = await client.post(
        f"/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text

    rows = await audit.settled("publish")
    [create_end] = _ends(rows, "create_space")
    assert create_end["attributes"]["status"] == "201"
    assert create_end["attributes"]["space_id"] == space_id
    assert create_end["attributes"]["space_draft"] == "true"
    assert create_end["attributes"]["space_caller"] == "viewer"
    # Every route keeps its start row, so the request is seen as it begins.
    assert len(_starts(rows, "create_space")) == 1

    [revision_end] = _ends(rows, "create_revision")
    assert revision_end["attributes"]["space_has_guide"] == "true"
    assert revision_end["attributes"]["space_derived"] == "false"
    assert revision_end["attributes"]["space_capability_count"] == "1"
    assert revision_end["attributes"]["space_collection_count"] == "1"
    assert revision_end["attributes"]["space_action_count"] == "1"
    assert revision_end["attributes"]["space_constraint_count"] == "0"
    assert revision_end["attributes"]["space_html_size"] == "under_16_kb"

    [publish_end] = _ends(rows, "publish")
    assert publish_end["attributes"]["space_publish_kind"] == "first"
    assert publish_end["attributes"]["space_id"] == space_id


async def test_no_request_content_reaches_any_audit_attribute(
    client: httpx.AsyncClient, audit: _AuditRows
) -> None:
    created = await client.post(
        "/v1/spaces",
        json={"name": "SECRETTITLE", "description": "SECRETDESCRIPTION"},
        headers=_as(ALICE),
    )
    assert created.status_code == 201, created.text
    space_id = created.json()["id"]
    revision = await client.post(
        f"/v1/spaces/{space_id}/revisions",
        json={
            "html": "<main>SECRETHTML</main>",
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": _CARDS,
            "guide": "SECRETGUIDE",
            "actions": [{**_ACTION, "name": "secretaction"}],
        },
        headers=_as(ALICE),
    )
    assert revision.status_code == 201, revision.text
    published = await client.post(
        f"/v1/spaces/{space_id}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    record = await client.post(
        f"/v1/spaces/{space_id}/rpc",
        json=_rpc(
            {"published_revision": revision.json()["id"]},
            "create",
            id="card-1",
            value={"title": "SECRETRECORD"},
            operation_id="card-create-1",
        ),
        headers=_as(ALICE),
    )
    assert record.status_code == 200, record.text
    comment = await client.post(
        f"/v1/spaces/{space_id}/comments",
        json={
            "body": "SECRETCOMMENT",
            "anchor": {"text": "SECRETCOMMENT"},
            "operation_id": "comment-1",
        },
        headers=_as(ALICE),
    )
    assert comment.status_code == 201, comment.text
    action = await client.post(
        f"/v1/spaces/{space_id}/actions",
        json={
            "action": "secretaction",
            "params": {"cardId": "SECRETPARAM"},
            "operation_id": "action-1",
        },
        headers=_as(ALICE),
    )
    assert action.status_code == 201, action.text

    rows = await audit.settled("request_action")
    # The writes above succeeded, so their rows carry the attributes they would in use.
    assert {row["attributes"]["space_rpc_result"] for row in _ends(rows, "rpc")} == {"ok"}
    assert {row["event_name"] for row in rows} >= {"create_space", "rpc", "request_action"}
    serialized = json.dumps(
        [row["attributes"] for row in rows] + [row["session_id"] for row in rows]
    )
    for marker in _CONTENT_MARKERS:
        assert marker not in serialized, marker


async def test_space_errors_record_their_code_and_still_log(
    client: httpx.AsyncClient, audit: _AuditRows
) -> None:
    missing = await client.get("/v1/spaces/no-such-space", headers=_as(ALICE))
    assert missing.status_code == 404

    space = await _published(client)
    second = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={"html": "<main>Again</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    again = await client.post(
        f"/v1/spaces/{space['id']}/publish",
        json={"revision_id": second.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert again.status_code == 409, again.text

    rows = await audit.settled("publish", ends=2)
    [not_found] = _ends(rows, "get_space")
    assert not_found["attributes"]["status"] == "404"
    assert not_found["attributes"]["phase"] == "ok"
    assert not_found["attributes"]["space_error_code"] == "NOT_FOUND"
    [conflict] = [row for row in _ends(rows, "publish") if row["attributes"]["status"] == "409"]
    assert conflict["attributes"]["space_error_code"] == "CONFLICT"
    assert conflict["attributes"]["space_error_reason"] == "already_exists"


async def test_an_agent_call_is_marked_and_bound_to_its_source_session(
    client: httpx.AsyncClient, stores: SimpleNamespace, audit: _AuditRows
) -> None:
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    created = await client.post("/v1/spaces", json={"name": "From agent"}, headers=agent)
    assert created.status_code == 201, created.text
    [row] = _ends(await audit.settled("create_space"), "create_space")
    assert row["attributes"]["space_caller"] == "agent"
    assert row["session_id"] == normalize_uuid(session.id)


async def test_a_new_action_is_counted_once_and_its_states_are_recorded(
    client: httpx.AsyncClient,
    audit: _AuditRows,
    events: list[object],
) -> None:
    space = await _published(client, actions=[_ACTION])
    body = {"action": "run_card", "params": {"cardId": "card-1"}, "operation_id": "action-1"}
    requested = await client.post(
        f"/v1/spaces/{space['id']}/actions", json=body, headers=_as(ALICE)
    )
    assert requested.status_code == 201, requested.text
    action = requested.json()
    # A retry of the same request is not a new action.
    retried = await client.post(f"/v1/spaces/{space['id']}/actions", json=body, headers=_as(ALICE))
    assert retried.status_code == 201, retried.text
    # Another request for the same open action joins it: merged, and not counted.
    joined = await client.post(
        f"/v1/spaces/{space['id']}/actions",
        json={**body, "operation_id": "action-2"},
        headers=_as(ALICE),
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["merged"] is True
    updated = await client.patch(
        f"/v1/spaces/{space['id']}/actions/{action['id']}",
        json={"if_version": action["version"], "operation_id": "update-1", "state": "running"},
        headers=_as(ALICE),
    )
    assert updated.status_code == 200, updated.text

    rows = await audit.settled("update_action")
    first, second, join = _ends(rows, "request_action")
    assert first["attributes"]["space_action_created"] == "true"
    assert first["attributes"]["space_action_id"] == action["id"]
    assert first["attributes"]["space_merged"] == "false"
    assert second["attributes"]["space_action_created"] == "false"
    assert join["attributes"]["space_merged"] == "true"
    assert join["attributes"]["space_action_created"] == "false"
    [update] = _ends(rows, "update_action")
    assert update["attributes"]["space_action_prior_state"] == "queued"
    assert update["attributes"]["space_action_state"] == "running"
    assert update["attributes"]["space_caller"] == "viewer"

    requested_events = [e for e in events if type(e).__name__ == "SpaceActionRequestedEvent"]
    assert [event.caller for event in requested_events] == ["viewer"]


@pytest.mark.parametrize(
    "worker_labels",
    [
        pytest.param({"omnigent.wrapper": "claude-code-native-ui-subagent"}, id="native-wrapper"),
        pytest.param({"omnigent.acp.subagent_id": "synthetic-child"}, id="acp-child"),
    ],
)
async def test_action_progress_uses_projected_parent_owned_subagent_labels(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    worker_labels: dict[str, str],
) -> None:
    space = await _published(client, actions=[_ACTION])
    parent_runner = token_bound_runner_id(_TOKEN)
    parent = stores.conversations.create_conversation(runner_id=parent_runner)
    worker = stores.conversations.create_conversation(
        title="Native worker",
        kind="sub_agent",
        parent_conversation_id=parent.id,
        runner_id="runner_old",
        labels=worker_labels,
    )
    stores.permissions.grant(ALICE, parent.id, LEVEL_OWNER)
    stores.permissions.grant(ALICE, worker.id, LEVEL_OWNER)
    now = int(time.time())
    stores.conversations.touch_runner_liveness([parent_runner], now)
    stores.conversations.touch_runner_liveness(["runner_old"], now - 3600)
    stores.conversations.set_session_live_status(worker.id, "running")

    linked = await client.put(
        f"/v1/spaces/{space['id']}/sessions/{parent.id}",
        json={"linked": True},
        headers=_as(ALICE),
    )
    assert linked.status_code == 200, linked.text
    requested = await client.post(
        f"/v1/spaces/{space['id']}/actions",
        json={"action": "run_card", "params": {"cardId": "native"}, "operation_id": "native-1"},
        headers=_as(ALICE),
    )
    assert requested.status_code == 201, requested.text
    action = requested.json()
    delivered = await client.post(
        f"/v1/spaces/{space['id']}/actions/{action['id']}/delivery",
        json={"session_id": parent.id},
        headers=_as(ALICE),
    )
    assert delivered.status_code == 200, delivered.text
    updated = await client.patch(
        f"/v1/spaces/{space['id']}/actions/{action['id']}",
        json={
            "if_version": action["version"],
            "operation_id": "native-running",
            "state": "running",
            "session_id": worker.id,
        },
        headers=_as(ALICE),
    )
    assert updated.status_code == 200, updated.text

    progress = await client.get(
        f"/v1/spaces/{space['id']}/actions/progress",
        params={"ids": action["id"]},
        headers=_as(ALICE),
    )
    assert progress.status_code == 200, progress.text
    assert progress.json()["items"][0]["status"] == "running"


async def test_an_agent_requested_action_is_attributed_to_the_agent(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    audit: _AuditRows,
    events: list[object],
) -> None:
    space = await _published(client, actions=[_ACTION])
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    requested = await client.post(
        f"/v1/spaces/{space['id']}/actions",
        json={"action": "run_card", "params": {"cardId": "card-2"}, "operation_id": "agent-1"},
        headers=agent,
    )
    assert requested.status_code == 201, requested.text

    [row] = _ends(await audit.settled("request_action"), "request_action")
    assert row["attributes"]["space_caller"] == "agent"
    assert row["attributes"]["space_action_created"] == "true"
    requested_events = [e for e in events if type(e).__name__ == "SpaceActionRequestedEvent"]
    assert [event.caller for event in requested_events] == ["agent"]


async def test_rpc_and_action_progress_polls_log_only_their_failures(
    client: httpx.AsyncClient, audit: _AuditRows
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    changes = await client.post(f"{base}/rpc", json=_rpc(space, "changes"), headers=_as(ALICE))
    assert changes.status_code == 200, changes.text
    listed = await client.post(f"{base}/rpc", json=_rpc(space, "list"), headers=_as(ALICE))
    assert listed.status_code == 200, listed.text
    undeclared = await client.post(
        f"{base}/rpc",
        json={**_rpc(space, "list"), "params": {"collection": "nope"}},
        headers=_as(ALICE),
    )
    assert undeclared.status_code == 400, undeclared.text
    unknown_revision = await client.post(
        f"{base}/rpc",
        json=_rpc(space, "changes", revision="0" * 32),
        headers=_as(ALICE),
    )
    assert unknown_revision.status_code == 409, unknown_revision.text
    progress = await client.get(f"{base}/actions/progress", headers=_as(ALICE))
    assert progress.status_code == 200, progress.text
    too_many = await client.get(
        f"{base}/actions/progress",
        params={"ids": ",".join(f"act-{number}" for number in range(21))},
        headers=_as(ALICE),
    )
    assert too_many.status_code == 400, too_many.text

    rows = await audit.settled("action_progress")
    # No start rows for the two polled routes, and a successful change poll adds no row.
    assert _starts(rows, "rpc") == []
    assert _starts(rows, "action_progress") == []
    rpc_ends = _ends(rows, "rpc")
    assert [row["attributes"]["status"] for row in rpc_ends] == ["200", "400", "409"]
    assert rpc_ends[0]["attributes"]["space_rpc_method"] == "data.v1.list"
    assert rpc_ends[0]["attributes"]["space_rpc_scope"] == "shared"
    assert rpc_ends[0]["attributes"]["space_rpc_result"] == "ok"
    assert rpc_ends[1]["attributes"]["space_rpc_result"] == "error"
    assert rpc_ends[1]["attributes"]["space_error_code"] == "INVALID_ARGUMENT"
    # A failed change poll is logged too: only successful ones are suppressed.
    assert rpc_ends[2]["attributes"]["space_rpc_method"] == "data.v1.changes"
    assert rpc_ends[2]["attributes"]["space_rpc_result"] == "error"
    assert rpc_ends[2]["attributes"]["space_error_code"] == "CONFLICT"
    assert [row["attributes"]["status"] for row in _ends(rows, "action_progress")] == ["400"]


async def test_space_events_are_anonymous_and_use_enum_values(
    client: httpx.AsyncClient, events: list[object]
) -> None:
    created = await client.post(
        "/v1/spaces",
        json={"name": "Board", "description": "A board"},
        headers=_as(ALICE),
    )
    space = created.json()
    revision = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={"html": "<main>Board</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    publish_url = f"/v1/spaces/{space['id']}/publish"
    first_body = {"revision_id": revision.json()["id"], "if_version": None}
    first = await client.post(publish_url, json=first_body, headers=_as(ALICE))
    assert first.status_code == 200, first.text
    # Replaying the same publish answers the same version and publishes nothing new.
    replayed = await client.post(publish_url, json=first_body, headers=_as(ALICE))
    assert replayed.status_code == 200, replayed.text
    assert replayed.json()["version"] == first.json()["version"]

    second_revision = await client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={"html": "<main>Again</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    republish_body = {
        "revision_id": second_revision.json()["id"],
        "if_version": first.json()["version"],
    }
    republished = await client.post(publish_url, json=republish_body, headers=_as(ALICE))
    assert republished.status_code == 200, republished.text
    republish_replayed = await client.post(publish_url, json=republish_body, headers=_as(ALICE))
    assert republish_replayed.status_code == 200, republish_replayed.text
    assert republish_replayed.json()["version"] == republished.json()["version"]

    await client.post(f"/v1/spaces/{space['id']}/copy", json={"name": "Copy"}, headers=_as(ALICE))

    expected_user = anon_user_id(ALICE, get_installation_id())
    assert [type(event).__name__ for event in events] == [
        "SpaceCreatedEvent",
        "SpaceRevisionPublishedEvent",
        "SpaceRevisionPublishedEvent",
        "SpaceCreatedEvent",
    ]
    draft_created, first_publish, republish, copied = events
    assert draft_created.source == "draft"
    assert draft_created.anon_user_id == expected_user
    assert first_publish.kind == "first"
    assert first_publish.anon_user_id == expected_user
    assert republish.kind == "republish"
    assert copied.source == "copy"


async def test_a_blank_space_is_told_apart_from_a_drafted_one(
    client: httpx.AsyncClient, events: list[object]
) -> None:
    for body in (
        {"name": "Blank"},
        {"name": "Empty", "description": ""},
        {
            "name": "Drafted",
            "description": "A board",
        },
    ):
        created = await client.post("/v1/spaces", json=body, headers=_as(ALICE))
        assert created.status_code == 201, created.text

    assert [event.source for event in events] == ["blank", "blank", "draft"]


@pytest.fixture()
def space_counters(
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """Capture real OTel SDK counter points emitted by Space routes."""
    from tests._helpers.otlp import capture_otel_counters

    with capture_otel_counters(monkeypatch) as read:
        yield read


async def test_space_create_sources_are_audited_and_counted(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    audit: _AuditRows,
    space_counters: Any,
) -> None:
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    runner = token_bound_runner_id(_TOKEN)
    # 1. Viewer paths: custom prompt, built-in template, blank template, unknown template,
    #    session rail, omitted legacy API, and spoofed server-only source.
    for body in (
        {"name": "Custom", "description": "Track incidents", "source": "new_dialog_custom"},
        {
            "name": "Where was I?",
            "source": "new_dialog_builtin_template",
            "builtin_template": "where-was-i",
        },
        {
            "name": "Untitled space",
            "source": "new_dialog_builtin_template",
            "builtin_template": "blank",
        },
        {
            "name": "Future",
            "source": "new_dialog_builtin_template",
            "builtin_template": "future-template-SECRET",
        },
        {"name": "Rail", "source": "session_rail"},
        {"name": "Legacy"},
        {"name": "Spoofed", "source": "factory_lead", "as_template": True},
    ):
        response = await client.post("/v1/spaces", json=body, headers=_as(ALICE))
        assert response.status_code == 201, response.text

    # 2. Agent paths: regular session (even if client tries to spoof source), Factory Lead,
    #    subagent under Lead, and side chat on Lead.
    project_id = "1" * 32
    normal = stores.conversations.create_conversation(runner_id=runner)
    lead = stores.conversations.create_conversation(
        runner_id=runner,
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
    )
    subagent = stores.conversations.create_conversation(
        runner_id=runner,
        project_id=project_id,
        parent_conversation_id=lead.id,
        labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
    )
    side_chat = stores.conversations.create_conversation(
        runner_id=runner,
        project_id=project_id,
        labels={
            PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: lead.id,
        },
    )
    for conv in (normal, lead, side_chat):
        stores.permissions.grant(ALICE, conv.id, LEVEL_OWNER)

    for conv, body in (
        (normal, {"name": "From chat", "source": "new_dialog_custom"}),
        (lead, {"name": "From lead"}),
        (subagent, {"name": "From subagent"}),
        (side_chat, {"name": "From side chat"}),
    ):
        headers = _as(
            ALICE, **{ORCHESTRATION_SOURCE_HEADER: conv.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
        )
        response = await client.post("/v1/spaces", json=body, headers=headers)
        assert response.status_code == 201, response.text

    # 3. Shared template /use and copy routes.
    tpl = await client.post(
        "/v1/spaces", json={"name": "Shared Tpl", "as_template": True}, headers=_as(ALICE)
    )
    assert tpl.status_code == 201, tpl.text
    tpl_id = tpl.json()["id"]
    rev = await client.post(
        f"/v1/spaces/{tpl_id}/revisions",
        json={"html": "<main>Tpl</main>", "sdk_version": 1, "capabilities": []},
        headers=_as(ALICE),
    )
    assert rev.status_code == 201, rev.text
    pub = await client.post(
        f"/v1/spaces/{tpl_id}/publish",
        json={"revision_id": rev.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert pub.status_code == 200, pub.text
    template_id = pub.json()["template_id"]
    used = await client.post(
        f"/v1/spaces/templates/{template_id}/use", json={"name": "From tpl"}, headers=_as(ALICE)
    )
    assert used.status_code == 201, used.text
    copied = await client.post(
        f"/v1/spaces/{used.json()['id']}/copy", json={"name": "Copied"}, headers=_as(ALICE)
    )
    assert copied.status_code == 201, copied.text

    rows = await audit.settled("copy_space")
    create_ends = _ends(rows, "create_space")
    assert [
        (
            row["attributes"]["space_caller"],
            row["attributes"]["space_create_source"],
            row["attributes"].get("space_builtin_template"),
            row["attributes"]["space_as_template"],
        )
        for row in create_ends
    ] == [
        ("viewer", "new_dialog_custom", None, "false"),
        ("viewer", "new_dialog_builtin_template", "where-was-i", "false"),
        ("viewer", "new_dialog_builtin_template", "blank", "false"),
        ("viewer", "new_dialog_builtin_template", "other", "false"),
        ("viewer", "session_rail", None, "false"),
        ("viewer", "viewer_api", None, "false"),
        ("viewer", "viewer_api", None, "true"),
        ("agent", "session_agent", None, "false"),
        ("agent", "factory_lead", None, "false"),
        ("agent", "session_agent", None, "false"),
        ("agent", "session_agent", None, "false"),
        ("viewer", "viewer_api", None, "true"),
    ]
    [use_end] = _ends(rows, "use_space_template")
    assert use_end["attributes"]["space_create_source"] == "shared_template"
    [copy_end] = _ends(rows, "copy_space")
    assert copy_end["attributes"]["space_create_source"] == "copy"

    created_counts = space_counters("omnigent.spaces.created")
    assert (
        created_counts[
            (("as_template", "false"), ("caller", "viewer"), ("source", "new_dialog_custom"))
        ]
        == 1
    )
    assert (
        created_counts[
            (
                ("as_template", "false"),
                ("builtin_template", "where-was-i"),
                ("caller", "viewer"),
                ("source", "new_dialog_builtin_template"),
            )
        ]
        == 1
    )
    assert (
        created_counts[
            (
                ("as_template", "false"),
                ("builtin_template", "other"),
                ("caller", "viewer"),
                ("source", "new_dialog_builtin_template"),
            )
        ]
        == 1
    )
    assert (
        created_counts[(("as_template", "false"), ("caller", "agent"), ("source", "factory_lead"))]
        == 1
    )
    assert (
        created_counts[
            (("as_template", "false"), ("caller", "agent"), ("source", "session_agent"))
        ]
        == 3
    )
    assert (
        created_counts[
            (("as_template", "false"), ("caller", "viewer"), ("source", "shared_template"))
        ]
        == 1
    )
    assert (
        created_counts[(("as_template", "false"), ("caller", "viewer"), ("source", "copy"))] == 1
    )


async def test_session_space_link_and_unlink_audit_and_count_transitions_only(
    client: httpx.AsyncClient,
    stores: SimpleNamespace,
    audit: _AuditRows,
    space_counters: Any,
) -> None:
    runner = token_bound_runner_id(_TOKEN)
    session = stores.conversations.create_conversation(runner_id=runner)
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    space = (await client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))).json()
    url = f"/v1/spaces/{space['id']}/sessions/{session.id}"

    # No-op unlink before any link.
    assert (await client.put(url, json={"linked": False}, headers=_as(ALICE))).status_code == 200
    # Real link by viewer.
    assert (await client.put(url, json={"linked": True}, headers=_as(ALICE))).status_code == 200
    # Repeated link is a no-op.
    assert (await client.put(url, json={"linked": True}, headers=_as(ALICE))).status_code == 200
    # Real unlink by viewer.
    assert (await client.put(url, json={"linked": False}, headers=_as(ALICE))).status_code == 200
    # Repeated unlink is a no-op.
    assert (await client.put(url, json={"linked": False}, headers=_as(ALICE))).status_code == 200
    # Real link by agent.
    agent = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    assert (await client.put(url, json={"linked": True}, headers=agent)).status_code == 200

    rows = await audit.settled("link_session", ends=6)
    link_ends = _ends(rows, "link_session")
    assert [
        (
            row["attributes"]["space_caller"],
            row["attributes"]["space_link_target"],
            row["attributes"]["space_link_action"],
            row["attributes"]["space_link_changed"],
        )
        for row in link_ends
    ] == [
        ("viewer", "session", "unlink", "false"),
        ("viewer", "session", "link", "true"),
        ("viewer", "session", "link", "false"),
        ("viewer", "session", "unlink", "true"),
        ("viewer", "session", "unlink", "false"),
        ("agent", "session", "link", "true"),
    ]
    assert space_counters("omnigent.spaces.link.changes") == {
        (("action", "link"), ("caller", "viewer"), ("target", "session")): 1,
        (("action", "unlink"), ("caller", "viewer"), ("target", "session")): 1,
        (("action", "link"), ("caller", "agent"), ("target", "session")): 1,
    }


async def test_no_auth_create_attribution_reads_only_the_three_classifier_labels(
    stores: SimpleNamespace,
    tmp_path: Path,
    audit: _AuditRows,
    space_counters: Any,
) -> None:
    import sqlalchemy as sa

    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    )

    lead = stores.conversations.create_conversation(
        project_id="2" * 32,
        labels={
            PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
            "unrelated.one": "noise-1",
            "unrelated.two": "noise-2",
        },
    )
    app = _app(
        stores,
        tmp_path,
        auth=UnifiedAuthProvider(source="header", local_single_user=True),
    )
    engine = get_or_create_engine(stores.db_uri)
    label_queries: list[tuple[str, Any]] = []

    def record_label_sql(
        _conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any
    ) -> None:
        if "FROM conversation_labels" in statement:
            label_queries.append((statement, parameters))

    sa.event.listen(engine, "before_cursor_execute", record_label_sql)
    try:
        async for local_client in _client(app):
            response = await local_client.post(
                "/v1/spaces",
                json={"name": "Local lead space"},
                headers={ORCHESTRATION_SOURCE_HEADER: lead.id},
            )
            assert response.status_code == 201, response.text
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_label_sql)

    [row] = _ends(await audit.settled("create_space"), "create_space")
    assert row["attributes"]["space_caller"] == "agent"
    assert row["attributes"]["space_create_source"] == "factory_lead"
    assert space_counters("omnigent.spaces.created") == {
        (("as_template", "false"), ("caller", "agent"), ("source", "factory_lead")): 1,
    }
    expected_keys = {
        PROJECT_IDENTITY_LABEL_KEY,
        SIDE_CHAT_LABEL_KEY,
        SIDE_CHAT_SOURCE_LABEL_KEY,
    }
    assert len(label_queries) == 1
    statement, params = label_queries[0]
    assert re.search(r'conversation_labels\.[`"]?key[`"]?\s+IN\s*\(', statement), statement
    bound_values = set(params.values() if isinstance(params, dict) else params)
    assert expected_keys <= bound_values
    assert "unrelated.one" not in bound_values and "unrelated.two" not in bound_values


def test_an_emitter_failure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken_emitter(event: object) -> None:
        raise RuntimeError("telemetry is down")

    monkeypatch.setattr(spaces_routes, "_tel_emit", broken_emitter)
    spaces_routes._emit_space_event(lambda installation_id, anon: object())


async def test_sharing_and_comment_routes_record_their_space(
    client: httpx.AsyncClient, audit: _AuditRows
) -> None:
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}"
    granted = await client.put(
        f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
    )
    assert granted.status_code == 200, granted.text
    comment = await client.post(
        f"{base}/comments",
        json={"body": "A note", "anchor": {"text": "Board"}, "operation_id": "note-1"},
        headers=_as(ALICE),
    )
    assert comment.status_code == 201, comment.text
    edited = await client.patch(
        f"{base}/comments/{comment.json()['id']}",
        json={"status": "addressed"},
        headers=_as(ALICE),
    )
    assert edited.status_code == 200, edited.text

    rows = await audit.settled("update_comment")
    [grant] = _ends(rows, "grant_space_permission")
    assert grant["attributes"]["space_id"] == space["id"]
    [created] = _ends(rows, "create_comment")
    assert created["attributes"]["space_id"] == space["id"]
    [updated] = _ends(rows, "update_comment")
    assert updated["attributes"]["space_comment_status"] == "addressed"


@pytest.mark.parametrize(
    ("header", "recorded"),
    [
        ("0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("01234567-89ab-cdef-0123-456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("0123456789ABCDEF0123456789ABCDEF", "0123456789abcdef0123456789abcdef"),
        ("conv_abc", None),
        ("x" * 40, None),
        ("bad session", None),
        ("", None),
    ],
)
def test_only_a_uuid_source_header_becomes_the_audit_session(
    header: str, recorded: str | None
) -> None:
    """The header names the session in the audit row only when it is a UUID."""
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "headers": [(ORCHESTRATION_SOURCE_HEADER.lower().encode(), header.encode())],
        }
    )
    token = dl._audit_attrs_var.set({})
    try:
        spaces_routes._bind_agent_source_session(request)
        assert dl.current_request_audit_attrs().get("session_id") == recorded
    finally:
        dl._audit_attrs_var.reset(token)


async def test_space_sharing_off_refuses_grants_but_keeps_existing_ones(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    async for client in _client(_app(stores, tmp_path)):
        space = await _published(client)
        template = await _published(client, as_template=True)
        base = f"/v1/spaces/{space['id']}"
        template_base = f"/v1/spaces/{template['id']}"
        granted = await client.put(
            f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
        )
        assert granted.status_code == 200, granted.text
        template_granted = await client.put(
            f"{template_base}/permissions", json={"user_id": BOB, "level": 0}, headers=_as(ALICE)
        )
        assert template_granted.status_code == 200, template_granted.text

    async for client in _client(_app(stores, tmp_path, features="spaces,-space_sharing")):
        info = (await client.get("/v1/info")).json()
        assert info["space_sharing"] is False and info["space_template_links"] is False
        assert info["space_templates"] is True and info["space_shared_list"] is True

        # Neither a new share, a raised level, nor a template grant is recorded.
        for target, body in [
            (base, {"user_id": "carol@example.com", "level": 1}),
            (base, {"user_id": BOB, "level": 2}),
            (template_base, {"user_id": "carol@example.com", "level": 0}),
        ]:
            refused = await client.put(f"{target}/permissions", json=body, headers=_as(ALICE))
            assert refused.status_code == 403, refused.text
            assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
        listed = (await client.get(f"{base}/permissions", headers=_as(ALICE))).json()
        assert [(item["user_id"], item["level"]) for item in listed["permissions"]] == [(BOB, 1)]

        # The existing grants still open the space, the template and its use.
        seen = await client.get(base, headers=_as(BOB))
        assert seen.status_code == 200 and seen.json()["permissions"]["read"] is True
        shared = await client.get("/v1/spaces/shared", headers=_as(BOB))
        assert [item["id"] for item in shared.json()["items"]] == [space["id"]]
        used = await client.post(
            f"/v1/spaces/templates/{template['template_id']}/use", json={}, headers=_as(BOB)
        )
        assert used.status_code == 201, used.text

        # The owner can still end a share, and then the grantee loses access.
        revoked = await client.delete(f"{base}/permissions/{BOB}", headers=_as(ALICE))
        assert revoked.status_code == 204
        assert (await client.get(base, headers=_as(BOB))).status_code == 404


async def test_turning_space_sharing_off_applies_to_a_running_server(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    app = _app(stores, tmp_path)
    enabled = app.state.feature_flags
    disabled = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,-space_sharing"})
    loop_thread = threading.get_ident()
    gate = app.state.space_sharing_available
    grant_gate_threads: list[int] = []

    def watched_gate() -> bool:
        grant_gate_threads.append(threading.get_ident())
        return gate()

    async for client in _client(app):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        app.state.feature_flags = disabled
        assert (await client.get("/v1/info")).json()["space_sharing"] is False
        # A deployment's gate may block to read, so a grant checks it off the event loop.
        app.state.space_sharing_available = watched_gate
        refused = await client.put(
            f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
        )
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["code"] == "PERMISSION_DENIED"
        assert (await client.get(base, headers=_as(BOB))).status_code == 404

        app.state.feature_flags = enabled
        granted = await client.put(
            f"{base}/permissions", json={"user_id": BOB, "level": 1}, headers=_as(ALICE)
        )
        assert granted.status_code == 200, granted.text
    assert grant_gate_threads and loop_thread not in grant_gate_threads


async def test_info_awaits_a_deployments_async_space_sharing_reader(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    app = _app(stores, tmp_path)
    # Without a reader, /v1/info reads the gate itself.
    assert app.state.space_sharing_info is None
    loop_thread = threading.get_ident()
    shared = False
    reader_threads: list[int] = []

    async def reader() -> bool:
        reader_threads.append(threading.get_ident())
        return shared

    def blocking_gate() -> bool:
        raise AssertionError("/v1/info called the synchronous gate")

    app.state.space_sharing_info = reader
    app.state.space_sharing_available = blocking_gate
    async for client in _client(app):
        info = (await client.get("/v1/info")).json()
        assert info["space_sharing"] is False and info["space_template_links"] is False
        shared = True
        info = (await client.get("/v1/info")).json()
        assert info["space_sharing"] is True and info["space_template_links"] is True
    # Awaited on the loop, once per request: a coroutine needs no worker thread.
    assert reader_threads == [loop_thread, loop_thread]


async def test_owners_keep_their_own_templates_with_space_sharing_off(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    async for client in _client(_app(stores, tmp_path, features="spaces,-space_sharing")):
        space = await _published(client, as_template=True)
        template_id = space["template_id"]
        listed = await client.get("/v1/spaces/templates", headers=_as(ALICE))
        assert [item["shared_via"] for item in listed.json()["items"]] == ["owner"]
        made = await client.post(
            f"/v1/spaces/templates/{template_id}/use", json={}, headers=_as(ALICE)
        )
        assert made.status_code == 201, made.text
        assert made.json()["owner_id"] == ALICE
        # Nobody without a grant reaches the template, now or with sharing off.
        other = await client.get(f"/v1/spaces/templates/{template_id}", headers=_as(BOB))
        assert other.status_code == 404
