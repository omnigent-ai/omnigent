"""A2UI surface routes, and the service the server exposes for them."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2ui_helpers import create_session
from fastapi import FastAPI

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_READ
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.schemas import SessionResponse
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent_a2ui.protocol import CATALOG_ID
from omnigent_a2ui.server.limits import CLOSE_BODY_MAX_BYTES, RENDER_BODY_MAX_BYTES
from omnigent_a2ui.service import A2uiService

pytestmark = pytest.mark.asyncio

OWNER = {"X-Forwarded-Email": "owner@example.com"}
READER = {"X-Forwarded-Email": "reader@example.com"}


def _create(sid: str = "booking") -> dict[str, Any]:
    return {
        "version": "1.0",
        "createSurface": {
            "surfaceId": sid,
            "catalogId": CATALOG_ID,
            "metadata": {"extensions": {"omnigent_title": "Booking"}},
        },
    }


def _data(sid: str, value: Any) -> dict[str, Any]:
    return {"version": "1.0", "updateDataModel": {"surfaceId": sid, "path": "/v", "value": value}}


def _render_body(messages: list[dict[str, Any]], op_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "op_id": op_id,
        "messages": messages,
        "owner_invocation_id": None,
        "wait": False,
        "producer": {"kind": "tool", "name": "test-agent"},
        **extra,
    }


def _enable(app: FastAPI) -> None:
    app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "a2ui"})


async def test_the_app_exposes_the_a2ui_service(app: FastAPI) -> None:
    assert isinstance(app.state.a2ui_service, A2uiService)


async def test_render_returns_the_accepted_surfaces(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    _enable(app)
    session_id = await create_session(client)

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render", json=_render_body([_create()], "call_1")
    )

    assert response.status_code == 200
    body = response.json()
    [surface] = body["surfaces"]
    assert body["waiter_id"] is None
    assert set(surface) == {"surface_id", "instance_id", "revision", "item_id"}
    assert (surface["surface_id"], surface["revision"]) == ("booking", 1)


@pytest.mark.parametrize(
    ("body", "code", "path"),
    [
        (_render_body([_data("booking", 1)], "call_1"), "VALIDATION_FAILED", "/0"),
        (_render_body([_create()], "call_1", wait=True), "WAIT_UNSUPPORTED", ""),
        (
            _render_body([_create()], "call_1", producer={"kind": "mcp", "name": "docs"}),
            "VALIDATION_FAILED",
            "",
        ),
    ],
    ids=["invalid-batch", "wait", "mcp-producer"],
)
async def test_render_rejections_use_the_error_shape(
    app: FastAPI,
    client: httpx.AsyncClient,
    body: dict[str, Any],
    code: str,
    path: str,
    db_uri: str,
) -> None:
    _enable(app)
    session_id = await create_session(client)

    response = await client.post(f"/v1/sessions/{session_id}/a2ui/render", json=body)

    assert response.status_code == 422
    error = response.json()["error"]
    assert (error["code"], error["path"]) == (code, path)
    assert error["message"]


async def test_every_route_is_not_found_while_the_feature_is_off(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    _enable(app)
    session_id = await create_session(client)
    rendered = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render", json=_render_body([_create()], "call_1")
    )
    instance_id = rendered.json()["surfaces"][0]["instance_id"]
    app.state.feature_flags = resolve_feature_flags({})

    render = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render", json=_render_body([_create("b")], "call_2")
    )
    close = await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/close",
        json={"surface_id": "booking", "op_id": "call_3"},
    )
    history = await client.get(f"/v1/sessions/{session_id}/a2ui/surfaces/{instance_id}/mutations")

    assert (render.status_code, close.status_code, history.status_code) == (404, 404, 404)
    # The surface's registry row is still live; the snapshot hides it while off.
    assert app.state.a2ui_service.open_surfaces(session_id) != []
    snapshot = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot.json()["open_surfaces"] == []


async def test_a_reader_may_read_mutations_but_not_render(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    _enable(auth_app)
    session_id = await create_session(auth_client, OWNER)
    SqlAlchemyPermissionStore(db_uri).grant("reader@example.com", session_id, LEVEL_READ)
    url = f"/v1/sessions/{session_id}/a2ui"
    first = await auth_client.post(
        f"{url}/render", json=_render_body([_create()], "call_1"), headers=OWNER
    )
    instance_id = first.json()["surfaces"][0]["instance_id"]
    await auth_client.post(
        f"{url}/render", json=_render_body([_data("booking", 1)], "call_2"), headers=OWNER
    )

    denied = await auth_client.post(
        f"{url}/render", json=_render_body([_data("booking", 2)], "call_3"), headers=READER
    )
    history = await auth_client.get(f"{url}/surfaces/{instance_id}/mutations", headers=READER)

    assert denied.status_code == 403
    assert history.status_code == 200
    body = history.json()
    assert body["instance_id"] == instance_id
    assert [item["revision"] for item in body["items"]] == [1, 2]
    assert all(item["type"] == "a2ui_surface_mutation" for item in body["items"])


async def test_mutations_of_an_unknown_instance_are_not_found(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    _enable(app)
    session_id = await create_session(client)

    response = await client.get(f"/v1/sessions/{session_id}/a2ui/surfaces/{'f' * 32}/mutations")

    assert response.status_code == 404


async def test_close_records_a_closed_item_and_leaves_the_snapshot(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str
) -> None:
    _enable(app)
    session_id = await create_session(client)
    url = f"/v1/sessions/{session_id}/a2ui"
    rendered = (
        await client.post(f"{url}/render", json=_render_body([_create()], "call_1"))
    ).json()
    [surface] = rendered["surfaces"]

    [listed] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]
    closed = await client.post(
        f"{url}/surfaces/close", json={"surface_id": "booking", "op_id": "call_2"}
    )
    missing = await client.post(
        f"{url}/surfaces/close", json={"surface_id": "booking", "op_id": "call_3"}
    )

    assert listed["instance_id"] == surface["instance_id"]
    assert listed["anchor_item_id"] == surface["item_id"] and listed["title"] == "Booking"
    assert listed["waiter_open"] is False and listed["action_cursor"] == 0
    assert closed.status_code == 200
    assert closed.json() == {
        "instance_id": surface["instance_id"],
        "revision": 2,
        "item_id": closed.json()["item_id"],
    }
    assert missing.status_code == 422 and missing.json()["error"]["code"] == "VALIDATION_FAILED"
    history = (await client.get(f"{url}/surfaces/{surface['instance_id']}/mutations")).json()
    assert history["items"][-1]["closed"] is True and history["items"][-1]["messages"] == []
    assert (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"] == []


async def test_a_relayed_tool_call_is_refused_while_the_feature_is_off(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    session_id = await create_session(client)
    app.state.feature_flags = resolve_feature_flags({})

    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "sys_a2ui_render", "arguments": {"messages": [_create()]}},
        },
    )

    assert response.status_code == 200
    error = response.json()["error"]
    assert (
        error["code"] == -32601 and error["message"] == "A2UI surfaces are disabled on this server"
    )


def _padded(body: dict[str, Any], size: int) -> bytes:
    """``body`` as JSON, padded with spaces to ``size`` bytes."""
    encoded = json.dumps(body).encode()
    return encoded + b" " * (size - len(encoded))


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), 8192):
        yield data[start : start + 8192]


@pytest.mark.parametrize("chunked", [False, True])
async def test_an_oversized_render_body_is_refused_before_parsing(
    app: FastAPI, client: httpx.AsyncClient, chunked: bool
) -> None:
    _enable(app)
    session_id = await create_session(client)
    body = _padded(_render_body([_create()], "call_1"), RENDER_BODY_MAX_BYTES + 1)

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render",
        content=_chunks(body) if chunked else body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"
    assert app.state.a2ui_service.open_surfaces(session_id) == []


async def test_a_render_body_within_the_cap_reaches_validation(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _enable(app)
    session_id = await create_session(client)
    body = _render_body([_create()], "call_1")
    body["messages"].append({"pad": "x" * (RENDER_BODY_MAX_BYTES - 4096)})

    response = await client.post(f"/v1/sessions/{session_id}/a2ui/render", json=body)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "LIMIT_EXCEEDED"


@pytest.mark.parametrize("chunked", [False, True])
async def test_an_oversized_close_body_is_refused(
    app: FastAPI, client: httpx.AsyncClient, chunked: bool
) -> None:
    _enable(app)
    session_id = await create_session(client)
    body = _padded({"surface_id": "booking", "op_id": "call_1"}, CLOSE_BODY_MAX_BYTES + 1)

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/close",
        content=_chunks(body) if chunked else body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_an_oversized_body_is_not_found_while_the_feature_is_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    session_id = await create_session(client)
    app.state.feature_flags = resolve_feature_flags({})
    body = _padded({"surface_id": "booking", "op_id": "call_1"}, CLOSE_BODY_MAX_BYTES + 1)

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/close",
        content=body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 404


async def test_ids_in_any_uuid_spelling_reach_the_same_surface(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _enable(app)
    session_id = await create_session(client)
    shouted = str(uuid.UUID(session_id)).upper()  # dashed and upper case
    rendered = await client.post(
        f"/v1/sessions/{shouted}/a2ui/render", json=_render_body([_create()], "call_1")
    )
    [surface] = rendered.json()["surfaces"]
    again = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render", json=_render_body([_create()], "call_1")
    )
    instance = surface["instance_id"].upper()
    history = await client.get(f"/v1/sessions/{shouted}/a2ui/surfaces/{instance}/mutations")

    assert again.json()["surfaces"] == [surface]
    assert [item["id"] for item in history.json()["items"]] == [surface["item_id"]]


async def test_a_render_into_a_session_that_does_not_exist_is_not_found(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    _enable(app)
    missing = uuid.uuid4().hex

    response = await client.post(
        f"/v1/sessions/{missing}/a2ui/render", json=_render_body([_create()], "call_1")
    )

    assert response.status_code == 404
    assert app.state.a2ui_service.open_surfaces(missing) == []


async def test_a2ui_stays_off_with_a_split_conversation_database(
    db_uri: str, tmp_path: Path
) -> None:
    # Migrations never touch a split conversation database, so a rollback
    # couldn't remove A2UI items from it.
    split = SqlAlchemyConversationStore(
        db_uri, conversation_storage_location=f"sqlite:///{tmp_path / 'items.db'}"
    )
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=split,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: "a2ui"}),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        info = await client.get("/v1/info")

    assert app.state.a2ui_service is None and info.json()["features"]["a2ui"] is False


async def test_a_session_response_that_read_no_surfaces_says_they_are_unknown() -> None:
    response = SessionResponse(id="conv_1", agent_id="ag_1", status="idle", created_at=0)

    # Only the snapshot reads the registry; "none open" would hide live surfaces.
    assert response.open_surfaces is None


async def test_the_snapshot_says_open_surfaces_are_unknown_when_the_registry_fails(
    app: FastAPI, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _enable(app)
    session_id = await create_session(client)

    def registry_down(_session_id: str) -> list[dict[str, Any]]:
        raise RuntimeError("registry unavailable")

    monkeypatch.setattr(app.state.a2ui_service, "open_surfaces", registry_down)
    snapshot = await client.get(f"/v1/sessions/{session_id}")

    # null, not [], so a client keeps the live surfaces it already shows.
    assert snapshot.status_code == 200 and snapshot.json()["open_surfaces"] is None
