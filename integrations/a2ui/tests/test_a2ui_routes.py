"""A2UI surface routes, and the service the server exposes for them."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from a2ui_helpers import create_session
from fastapi import FastAPI

from omnigent.runtime import session_stream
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
from omnigent_a2ui.delivery import DeliveryDeps
from omnigent_a2ui.protocol import CATALOG_ID, MAX_ACTION_BYTES
from omnigent_a2ui.server.limits import CLOSE_BODY_MAX_BYTES, RENDER_BODY_MAX_BYTES
from omnigent_a2ui.service import A2uiService, Producer
from omnigent_a2ui.stores.action_store import A2uiActionStore, IndexOutdatedError
from omnigent_a2ui.stores.surface_store import A2uiSurfaceStore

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
        (_render_body([_create()], "call_1", wait=True), "WAIT_UNREACHABLE", ""),
        (
            _render_body([_create()], "call_1", producer={"kind": "mcp", "name": "docs"}),
            "VALIDATION_FAILED",
            "",
        ),
    ],
    ids=["invalid-batch", "wait-without-button", "mcp-producer"],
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


# ── Actions and waiters ──────────────────────────────────────────

FORM = [
    {"id": "root", "component": "Column", "children": ["date", "go", "other"]},
    {"id": "date", "component": "DateTimeInput", "label": "Date", "value": {"@path": "/d"}},
    {
        "id": "go",
        "component": "Button",
        "child": "go_label",
        "action": {
            "event": {"name": "go", "context": {"date": {"@path": "/d"}, "kind": "booking"}}
        },
    },
    {"id": "go_label", "component": "Text", "text": "Go"},
    {
        "id": "other",
        "component": "Button",
        "child": "other_label",
        "action": {"event": {"name": "other"}},
    },
    {"id": "other_label", "component": "Text", "text": "Other"},
]


class _Messages:
    """Stands in for the synthetic message path; records each post."""

    def __init__(self) -> None:
        self.posted: list[dict[str, Any]] = []
        self.arrived = asyncio.Event()

    async def __call__(
        self, session_id: str, text: str, *, created_by: str | None, stable_id: str
    ) -> bool:
        self.posted.append({"session_id": session_id, "text": text, "created_by": created_by})
        self.arrived.set()
        return True


@pytest.fixture(autouse=True)
def _input_policies_allow(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real check needs the server runtime; the acceptance test runs it."""
    from omnigent.server.routes import sessions

    async def allow(session_id: str, text: str, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(sessions, "check_synthetic_input_policy", allow)


@pytest.fixture()
def messages(app: FastAPI, db_uri: str) -> _Messages:
    recorder = _Messages()
    app.state.a2ui_delivery = DeliveryDeps(
        actions=A2uiActionStore(db_uri),
        surfaces=A2uiSurfaceStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        deliver_message=recorder,
    )
    return recorder


@pytest.fixture()
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    real_publish = session_stream.publish

    def publish(session_id: str, event: dict[str, Any]) -> int:
        events.append(event)
        return real_publish(session_id, event)

    monkeypatch.setattr(session_stream, "publish", publish)
    return events


FORM_BATCH = [
    {
        "version": "1.0",
        "createSurface": {
            "surfaceId": "booking",
            "catalogId": CATALOG_ID,
            "metadata": {"extensions": {"omnigent_title": "Booking form"}},
        },
    },
    {"version": "1.0", "updateComponents": {"surfaceId": "booking", "components": FORM}},
]


async def _render_form(
    client: httpx.AsyncClient, session_id: str, *, wait: bool = False
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render",
        json=_render_body(FORM_BATCH, "call_form", wait=wait),
    )
    assert response.status_code == 200, response.text
    return response.json()


def _action(
    action_id: str = "a" * 32,
    *,
    revision: int = 1,
    component: str = "go",
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "action_id": action_id,
        "revision": revision,
        "component_id": component,
        "name": component,
        "context": {"date": "2026-12-04", "kind": "booking"} if context is None else context,
    }


async def _submit(
    client: httpx.AsyncClient, session_id: str, instance_id: str, body: dict[str, Any]
) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/{instance_id}/actions", json=body
    )


async def test_an_action_is_accepted_and_delivered_as_a_message(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, published: list[dict[str, Any]]
) -> None:
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]

    response = await _submit(client, session_id, surface["instance_id"], _action())

    assert response.status_code == 200
    assert response.json() == {
        "action_id": "a" * 32,
        "status": "accepted",
        "delivery": "message",
        "action_cursor": 1,
    }
    await asyncio.wait_for(messages.arrived.wait(), timeout=5)
    [posted] = messages.posted
    assert posted["session_id"] == session_id
    assert posted["text"].splitlines()[0].endswith("submitted Booking form")
    assert '"kind":"booking"' in posted["text"]
    [event] = [event for event in published if event.get("type") == "a2ui.action.accepted"]
    assert {key: value for key, value in event.items() if key != "sequence_number"} == {
        "type": "a2ui.action.accepted",
        "instance_id": surface["instance_id"],
        "action_id": "a" * 32,
        "component_id": "go",
        "revision": 1,
        "action_cursor": 1,
    }


async def test_action_rejections_use_the_contract_codes(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes import sessions

    del messages
    policy = _Policy("allow")
    monkeypatch.setattr(sessions, "check_synthetic_input_policy", policy)
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]
    instance_id = surface["instance_id"]
    first = await _submit(client, session_id, instance_id, _action("a" * 32))

    consumed = await _submit(client, session_id, instance_id, _action("b" * 32))
    stale = await _submit(client, session_id, instance_id, _action("c" * 32, revision=2))
    undeclared = await _submit(
        client, session_id, instance_id, {**_action("d" * 32, component="other"), "name": "go"}
    )
    changed = await _submit(
        client,
        session_id,
        instance_id,
        _action("e" * 32, component="other", context={"kind": "admin"}),
    )
    too_large = await _submit(
        client,
        session_id,
        instance_id,
        _action("f" * 32, context={"date": "y" * MAX_ACTION_BYTES, "kind": "booking"}),
    )
    malformed = await _submit(client, session_id, instance_id, _action("not-hex"))
    unknown = await _submit(client, session_id, "0" * 32, _action("9" * 32))
    retried = await _submit(client, session_id, instance_id, _action("a" * 32))

    assert consumed.status_code == 409
    assert consumed.json()["error"] | {"message": ""} == {
        "code": "CONSUMED",
        "revision": 1,
        "action_cursor": 1,
        "message": "",
    }
    assert (stale.status_code, stale.json()["error"]["code"]) == (409, "STALE_REVISION")
    assert (undeclared.status_code, undeclared.json()["error"]["code"]) == (
        422,
        "UNDECLARED_ACTION",
    )
    assert (changed.status_code, changed.json()["error"]["code"]) == (422, "CONTEXT_MISMATCH")
    assert (too_large.status_code, too_large.json()["error"]["code"]) == (
        413,
        "PAYLOAD_TOO_LARGE",
    )
    assert malformed.status_code == 422
    assert unknown.status_code == 404
    assert retried.status_code == 200 and retried.json() == first.json()
    # Only the recorded action reached the policies: a stateful policy counts no
    # refused press, and the retry isn't checked again.
    assert len(policy.checked) == 1


async def test_an_exact_retry_returns_the_receipt_after_the_surface_changed(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    del messages
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]
    instance_id = surface["instance_id"]
    first = await _submit(client, session_id, instance_id, _action())
    await client.post(
        f"/v1/sessions/{session_id}/a2ui/render",
        json=_render_body([_data("booking", 1)], "call_update"),
    )
    closed = await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/close",
        json={"surface_id": "booking", "op_id": "call_close"},
    )

    retried = await _submit(client, session_id, instance_id, _action())
    late = await _submit(client, session_id, instance_id, _action("b" * 32, revision=3))

    assert closed.status_code == 200
    assert retried.status_code == 200 and retried.json() == first.json()
    assert (late.status_code, late.json()["error"]["code"]) == (409, "CLOSED")


async def test_actions_need_edit_access_and_an_interactive_surface(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await create_session(auth_client, OWNER)
    SqlAlchemyPermissionStore(db_uri).grant("reader@example.com", session_id, LEVEL_READ)
    url = f"/v1/sessions/{session_id}/a2ui"
    rendered = await auth_client.post(
        f"{url}/render", json=_render_body([_create()], "call_1"), headers=OWNER
    )
    instance_id = rendered.json()["surfaces"][0]["instance_id"]
    [mcp_surface], _ = await auth_app.state.a2ui_service.accept_render(
        session_id=session_id,
        messages=[_create("mcp:docs:card")],
        op_id="call_mcp",
        producer=Producer(kind="mcp", name="docs"),
        owner_invocation_id=None,
    )

    reader = await auth_client.post(
        f"{url}/surfaces/{instance_id}/actions", json=_action(), headers=READER
    )
    display_only = await auth_client.post(
        f"{url}/surfaces/{mcp_surface.instance_id}/actions", json=_action(), headers=OWNER
    )

    assert reader.status_code == 403
    assert display_only.status_code == 403


async def test_action_and_waiter_routes_are_not_found_while_the_feature_is_off(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]
    app.state.feature_flags = resolve_feature_flags({})
    url = f"/v1/sessions/{session_id}/a2ui"

    submit = await _submit(client, session_id, surface["instance_id"], _action())
    wait = await client.post(f"{url}/waiters/{'a' * 32}/wait", json={"timeout_s": 1})
    ack = await client.post(f"{url}/waiters/{'a' * 32}/ack", json={"lease": 2})
    release = await client.post(f"{url}/waiters/{'a' * 32}/release", json={"reason": "timeout"})

    assert [response.status_code for response in (submit, wait, ack, release)] == [404] * 4


async def test_wait_returns_an_action_submitted_before_it(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface], waiter_id = rendered["surfaces"], rendered["waiter_id"]
    assert waiter_id is not None
    submitted = await _submit(client, session_id, surface["instance_id"], _action())

    waited = await client.post(
        f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait", json={"timeout_s": 5}
    )

    assert submitted.json()["delivery"] == "tool_result"
    assert waited.status_code == 200
    body = waited.json()
    assert body["status"] == "action"
    action = body["action"]
    assert action["action_id"] == "a" * 32
    assert (action["surface_id"], action["instance_id"]) == ("booking", surface["instance_id"])
    assert (action["name"], action["component_id"]) == ("go", "go")
    assert action["context"] == {"date": "2026-12-04", "kind": "booking"}
    assert action["summary"].startswith(f"{action['submitted_by'] or 'The user'} submitted")
    assert messages.posted == []


async def test_wait_returns_an_action_submitted_during_it(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    del messages
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface], waiter_id = rendered["surfaces"], rendered["waiter_id"]

    waiting = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait", json={"timeout_s": 30}
        )
    )
    await asyncio.sleep(0.2)
    assert not waiting.done()
    await _submit(client, session_id, surface["instance_id"], _action())
    waited = await asyncio.wait_for(waiting, timeout=5)

    assert waited.json()["status"] == "action"
    assert waited.json()["action"]["action_id"] == "a" * 32


async def test_a_timed_out_wait_closes_the_waiter_and_later_actions_become_messages(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface], waiter_id = rendered["surfaces"], rendered["waiter_id"]
    [listed] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]

    waited = await client.post(
        f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait", json={"timeout_s": 0.2}
    )
    submitted = await _submit(client, session_id, surface["instance_id"], _action())

    assert listed["waiter_open"] is True
    assert waited.json()["status"] == "still_open"
    assert submitted.json()["delivery"] == "message"
    await asyncio.wait_for(messages.arrived.wait(), timeout=5)


async def test_release_after_a_claim_redelivers_the_action_as_a_message(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface], waiter_id = rendered["surfaces"], rendered["waiter_id"]
    url = f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}"
    await _submit(client, session_id, surface["instance_id"], _action())
    await client.post(f"{url}/wait", json={"timeout_s": 5})

    released = await client.post(f"{url}/release", json={"reason": "interrupt"})
    again = await client.post(f"{url}/release", json={"reason": "interrupt"})

    assert released.json() == {"released": True, "redelivered_action_id": "a" * 32}
    assert again.json() == {"released": True, "redelivered_action_id": None}
    [posted] = messages.posted
    assert "may duplicate" not in posted["text"]
    # Every client still sees the button as used.
    [listed] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]
    assert listed["consumed_component_ids"] == ["go"] and listed["action_cursor"] == 1
    assert listed["waiter_open"] is False


class _AckRecordedThenLost(httpx.AsyncBaseTransport):
    """The app, except that an ``/ack``'s response never arrives once ``lose_ack`` is set."""

    def __init__(self, app: FastAPI, *, lose_ack: bool) -> None:
        self._app = httpx.ASGITransport(app=app)
        self._lose_ack = lose_ack
        self.ack_recorded = asyncio.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._app.handle_async_request(request)
        if self._lose_ack and request.url.path.endswith("/ack"):
            self.ack_recorded.set()
            await asyncio.Event().wait()
        return response


@pytest.mark.parametrize("interrupted", [False, True], ids=["returned", "interrupted-after-ack"])
async def test_an_acknowledged_action_reaches_the_agent_once_even_if_its_call_never_returns(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, interrupted: bool
) -> None:
    from omnigent.db.utils import now_epoch
    from omnigent_a2ui.delivery import A2uiDeliverySweeper
    from omnigent_a2ui.runner import _wait_for_action

    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface], waiter_id = rendered["surfaces"], rendered["waiter_id"]
    url = f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}"
    await _submit(client, session_id, surface["instance_id"], _action())
    transport = _AckRecordedThenLost(app, lose_ack=interrupted)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as runner:
        # As on Codex-native, whose relay never records the output.
        call = asyncio.create_task(_wait_for_action(runner, url, waiter_id, 5, acknowledge=True))
        if interrupted:
            # The server recorded the ack, but the call is interrupted before it returns.
            await asyncio.wait_for(transport.ack_recorded.wait(), timeout=5)
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
        else:
            assert json.loads(await call)["status"] == "action"
    # Every claim is past due by the time the sweep runs.
    await A2uiDeliverySweeper(app.state.a2ui_delivery).run_once(now_epoch() + 3_600)

    action = app.state.a2ui_service.action_store.get_action(session_id, "a" * 32)
    assert action is not None and action.status == "delivered"
    if not interrupted:
        assert action.delivery == "tool_result" and messages.posted == []
        return
    # The release took the ack back, so the action comes as a message instead.
    [posted] = messages.posted
    assert "may duplicate an earlier tool result" in posted["text"]
    assert action.delivery == "message"
    # A replayed release or ack can't undo the message delivery.
    replayed = await client.post(f"{url}/release", json={"reason": "interrupt", "lease": 2})
    acked = await client.post(f"{url}/ack", json={"lease": 2})
    assert replayed.json()["redelivered_action_id"] is None
    assert acked.json() == {"delivered": False}
    assert len(messages.posted) == 1


_INTERRUPTED = {"type": "external_session_interrupted", "data": {}}


@pytest.mark.parametrize(
    ("harness", "stopped", "in_codex_thread"),
    [
        # Stop in the web UI, which the server sees before the runner does.
        ("codex-native", {"type": "interrupt", "data": {}}, False),
        ("codex-native", {"type": "stop_session", "data": {}}, False),
        ("codex-native", _INTERRUPTED, False),
        (
            "codex-native",
            {
                "type": "external_session_status",
                "data": {"status": "idle", "turn_completed": True},
            },
            False,
        ),
        # A Codex child thread or side chat calls through the session's relay, so its
        # wait is the session's, while its interrupt is reported to the child.
        ("codex-native", _INTERRUPTED, True),
        # Claude reports no interrupt from its terminal; the server never hears of it.
        ("claude-native", None, False),
    ],
    ids=[
        "web-stop",
        "session-stop",
        "codex-interrupted",
        "turn-completed",
        "codex-thread-interrupted",
        "claude-unreported-interrupt",
    ],
)
async def test_a_click_after_a_native_turn_stopped_reaches_the_agent_once_as_a_message(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    db_uri: str,
    harness: str,
    stopped: dict[str, Any] | None,
    in_codex_thread: bool,
) -> None:
    """A native harness doesn't cancel the tool call its stopped turn left behind."""
    from omnigent.db.utils import now_epoch
    from omnigent_a2ui.delivery import A2uiDeliverySweeper
    from omnigent_a2ui.runner import execute_a2ui_tool
    from omnigent_a2ui.server import routes as a2ui_routes

    session_id = await create_session(client)
    abandoned_call = asyncio.create_task(
        execute_a2ui_tool(
            "sys_a2ui_render",
            json.dumps({"messages": FORM_BATCH, "wait": True, "wait_seconds": 30}),
            server_client=client,
            conversation_id=session_id,
            call_id=None,
            invocation_id=None,
            agent_name="test-agent",
            harness=harness,
        )
    )
    listed: list[dict[str, Any]] = []
    for _ in range(100):
        listed = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"] or []
        if listed and listed[0]["waiter_open"]:
            break
        await asyncio.sleep(0.05)
    [surface] = listed

    stopped_session_id = session_id
    if in_codex_thread:
        conversations = SqlAlchemyConversationStore(db_uri)
        thread = conversations.create_conversation(
            kind="sub_agent", title="codex:side", parent_conversation_id=session_id
        )
        conversations.set_labels(thread.id, {"omnigent.wrapper": "codex-native-ui-subagent"})
        stopped_session_id = thread.id

    # The turn stops; the user clicks; the abandoned call's wait is still running.
    if stopped is not None:
        stop = await client.post(f"/v1/sessions/{stopped_session_id}/events", json=stopped)
        assert stop.is_success, stop.text
    clicked = await _submit(client, session_id, surface["instance_id"], _action())
    # Whatever the abandoned call returns, no agent reads it, and no output is recorded.
    result = json.loads(await asyncio.wait_for(abandoned_call, timeout=10))
    # The route's own message delivery ends long before any claim is due.
    await asyncio.gather(*a2ui_routes._BACKGROUND_TASKS)
    # Every claim is past due by the time the sweep runs.
    await A2uiDeliverySweeper(app.state.a2ui_delivery).run_once(now_epoch() + 3_600)

    [posted] = messages.posted
    assert '"action_id":"' + "a" * 32 in posted["text"]
    if stopped is not None:
        # The server closed the wait, so the click went as a message at once.
        assert clicked.json()["delivery"] == "message"
        assert result["status"] == "still_open"
        assert "may duplicate" not in posted["text"]
    else:
        # The abandoned call took it, but without an acknowledgement recovery
        # finds no output and sends it as a message that may duplicate one.
        assert clicked.json()["delivery"] == "tool_result"
        assert result["status"] == "action"
        assert "may duplicate an earlier tool result" in posted["text"]


async def test_the_snapshot_shows_the_waiter_and_used_buttons(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages
) -> None:
    del messages
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface] = rendered["surfaces"]

    [before] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]
    await _submit(client, session_id, surface["instance_id"], _action())
    [after] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]

    assert (before["waiter_open"], before["action_cursor"]) == (True, 0)
    assert before["consumed_component_ids"] == []
    assert (after["waiter_open"], after["action_cursor"]) == (False, 1)
    assert after["consumed_component_ids"] == ["go"]


@pytest.mark.parametrize("streamed", [False, True], ids=["content-length", "streamed"])
async def test_an_oversized_action_body_is_refused_before_it_is_parsed(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, streamed: bool
) -> None:
    del messages
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]
    body = json.dumps(
        _action(context={"date": "x" * (4 * 1024 * 1024), "kind": "booking"})
    ).encode()

    async def chunks() -> AsyncIterator[bytes]:
        for start in range(0, len(body), 64 * 1024):
            yield body[start : start + 64 * 1024]

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/surfaces/{surface['instance_id']}/actions",
        content=chunks() if streamed else body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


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


async def test_a_surface_that_keeps_changing_answers_409_with_its_state(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del messages
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]

    def always_outdated(*args: Any, **kwargs: Any) -> Any:
        raise IndexOutdatedError(surface["instance_id"])

    monkeypatch.setattr(app.state.a2ui_service.action_store, "accept", always_outdated)
    response = await _submit(client, session_id, surface["instance_id"], _action())

    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["revision"], error["action_cursor"]) == ("STALE_REVISION", 1, 0)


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


@pytest.mark.parametrize(
    ("route", "fields"),
    [("wait", {"timeout_s": 1}), ("ack", {"lease": 2}), ("release", {"reason": "interrupt"})],
    ids=["wait", "ack", "release"],
)
@pytest.mark.parametrize("chunked", [False, True])
async def test_an_oversized_waiter_body_is_refused(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    route: str,
    fields: dict[str, Any],
    chunked: bool,
) -> None:
    del messages
    session_id = await create_session(client)
    waiter_id = (await _render_form(client, session_id, wait=True))["waiter_id"]
    body = _padded(fields, 4 * 1024 + 1)

    response = await client.post(
        f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/{route}",
        content=_chunks(body) if chunked else body,
        headers={"content-type": "application/json"},
    )

    assert response.status_code == 413
    assert response.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


def _close_session(db_uri: str, session_id: str) -> None:
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {"omnigent.closed": "true"})


async def test_an_action_on_a_closed_session_is_refused(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, db_uri: str
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface] = rendered["surfaces"]
    _close_session(db_uri, session_id)

    response = await _submit(client, session_id, surface["instance_id"], _action())

    assert response.status_code == 409
    error = response.json()["error"]
    assert (error["code"], error["revision"], error["action_cursor"]) == ("CLOSED", 1, 0)
    actions = app.state.a2ui_service.action_store
    assert actions.waiter_status(session_id, rendered["waiter_id"]) == "open"
    assert messages.posted == []


async def test_an_action_racing_the_close_is_withdrawn(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface] = rendered["surfaces"]
    actions = app.state.a2ui_service.action_store
    accept = actions.accept

    def accept_then_close(*args: Any, **kwargs: Any) -> Any:
        result = accept(*args, **kwargs)
        _close_session(db_uri, session_id)
        return result

    monkeypatch.setattr(actions, "accept", accept_then_close)
    response = await _submit(client, session_id, surface["instance_id"], _action())

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "CLOSED"
    withdrawn = actions.get_action(session_id, "a" * 32)
    assert withdrawn is not None and withdrawn.status == "undeliverable"
    assert actions.waiter_status(session_id, rendered["waiter_id"]) == "closed"
    assert messages.posted == []
    # The 409 was lost, so the client retries the identical action.
    monkeypatch.setattr(actions, "accept", accept)
    retried = await _submit(client, session_id, surface["instance_id"], _action())
    assert (retried.status_code, retried.json()["error"]["code"]) == (409, "CLOSED")


async def test_a_wait_on_a_closed_session_ends_and_closes_its_waiter(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, db_uri: str
) -> None:
    del messages
    session_id = await create_session(client)
    waiter_id = (await _render_form(client, session_id, wait=True))["waiter_id"]
    _close_session(db_uri, session_id)

    # Every poll of the wait checks the session, so this ends long before its timeout.
    response = await asyncio.wait_for(
        client.post(
            f"/v1/sessions/{session_id}/a2ui/waiters/{waiter_id}/wait", json={"timeout_s": 30}
        ),
        timeout=5,
    )

    assert response.json()["status"] == "still_open"
    assert app.state.a2ui_service.action_store.waiter_status(session_id, waiter_id) == "closed"


async def test_a_wait_still_wakes_after_another_wait_on_its_waiter_ends() -> None:
    """A retried /wait can overlap the one whose response was lost."""
    from omnigent_a2ui.waiters import WaiterSignals

    signals = WaiterSignals()
    with signals.listening("w") as retried:
        with signals.listening("w"):
            pass
        signals.notify("w")
        assert retried.is_set()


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


class _Policy:
    """Stands in for the session's input policies at the server boundary."""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.checked: list[str] = []

    async def __call__(self, session_id: str, text: str, **kwargs: Any) -> None:
        from omnigent.server.routes import sessions

        self.checked.append(text)
        if self.outcome == "deny":
            raise sessions.SyntheticMessageRefused("no card numbers")
        if self.outcome == "unchecked":
            raise sessions.SyntheticInputUnchecked("policy service down")


@pytest.mark.parametrize("wait", [False, True], ids=["message", "tool-result"])
@pytest.mark.parametrize(
    ("outcome", "status", "code"),
    [("deny", 403, "POLICY_DENIED"), ("unchecked", 503, "POLICY_UNAVAILABLE")],
)
async def test_an_action_the_input_policy_refuses_leaves_the_button_unused(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    monkeypatch: pytest.MonkeyPatch,
    wait: bool,
    outcome: str,
    status: int,
    code: str,
) -> None:
    from omnigent.server.routes import sessions

    policy = _Policy(outcome)
    monkeypatch.setattr(sessions, "check_synthetic_input_policy", policy)
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=wait)
    [surface] = rendered["surfaces"]

    refused = await _submit(client, session_id, surface["instance_id"], _action())

    assert (refused.status_code, refused.json()["error"]["code"]) == (status, code)
    # The policy saw the message the agent would get.
    [checked] = policy.checked
    assert "submitted Booking form" in checked and '"action_id":"' + "a" * 32 in checked
    actions = app.state.a2ui_service.action_store
    assert actions.get_action(session_id, "a" * 32) is None
    [listed] = (await client.get(f"/v1/sessions/{session_id}")).json()["open_surfaces"]
    assert listed["consumed_component_ids"] == [] and listed["waiter_open"] is wait
    assert messages.posted == []
    # Once the policies allow it, the same press goes through.
    policy.outcome = "allow"
    accepted = await _submit(client, session_id, surface["instance_id"], _action())
    assert accepted.status_code == 200
    assert accepted.json()["delivery"] == ("tool_result" if wait else "message")


async def test_the_input_policy_checks_the_revision_an_action_is_recorded_against(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clients see a revision's item before it commits, so a press can race the commit."""
    from omnigent.server.routes import sessions

    policy = _Policy("deny")
    monkeypatch.setattr(sessions, "check_synthetic_input_policy", policy)
    session_id = await create_session(client)
    [surface] = (await _render_form(client, session_id))["surfaces"]
    service = app.state.a2ui_service
    before_commit = service.current_index(session_id, surface["instance_id"])
    updated = await client.post(
        f"/v1/sessions/{session_id}/a2ui/render",
        json=_render_body([_data("booking", 1)], "call_update"),
    )
    assert updated.status_code == 200, updated.text
    current_index = service.current_index
    reads: list[str] = []

    def read_during_the_commit(session_id: str, instance_id: str) -> Any:
        reads.append(instance_id)
        # The first read lands just before revision 2 commits.
        return before_commit if len(reads) == 1 else current_index(session_id, instance_id)

    monkeypatch.setattr(service, "current_index", read_during_the_commit)
    refused = await _submit(client, session_id, surface["instance_id"], _action(revision=2))

    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "POLICY_DENIED")
    assert len(policy.checked) == 1
    assert service.action_store.get_action(session_id, "a" * 32) is None
    assert messages.posted == []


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


async def test_a_wait_withdraws_a_claimed_action_once_the_session_closes(
    app: FastAPI, client: httpx.AsyncClient, messages: _Messages, db_uri: str
) -> None:
    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface] = rendered["surfaces"]
    accepted = await _submit(client, session_id, surface["instance_id"], _action())
    assert accepted.json()["delivery"] == "tool_result"
    _close_session(db_uri, session_id)

    waited = await client.post(
        f"/v1/sessions/{session_id}/a2ui/waiters/{rendered['waiter_id']}/wait",
        json={"timeout_s": 1},
    )

    # Closure wins over collection: the closed session's agent doesn't get it.
    assert waited.json()["status"] == "still_open"
    actions = app.state.a2ui_service.action_store
    assert actions.waiter_status(session_id, rendered["waiter_id"]) == "closed"
    withdrawn = actions.get_action(session_id, "a" * 32)
    assert withdrawn is not None and withdrawn.status == "undeliverable"
    assert messages.posted == []


async def test_an_action_a_wait_withdrew_during_the_close_race_is_refused(
    app: FastAPI,
    client: httpx.AsyncClient,
    messages: _Messages,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent_a2ui.waiters import WaiterSignals, wait_for_action

    session_id = await create_session(client)
    rendered = await _render_form(client, session_id, wait=True)
    [surface] = rendered["surfaces"]
    actions = app.state.a2ui_service.action_store
    accept = actions.accept
    collected: list[object] = []

    async def closed() -> bool:
        return True

    async def connected() -> bool:
        return False

    def accept_close_then_wait(*args: Any, **kwargs: Any) -> Any:
        result = accept(*args, **kwargs)
        _close_session(db_uri, session_id)
        # The runner's wait runs before the route rechecks the session.
        collected.append(
            asyncio.run(
                wait_for_action(
                    actions,
                    WaiterSignals(),
                    session_id,
                    rendered["waiter_id"],
                    timeout_s=1,
                    disconnected=connected,
                    session_closed=closed,
                )
            )
        )
        return result

    monkeypatch.setattr(actions, "accept", accept_close_then_wait)
    response = await _submit(client, session_id, surface["instance_id"], _action())

    assert collected == [None]
    assert (response.status_code, response.json()["error"]["code"]) == (409, "CLOSED")
    withdrawn = actions.get_action(session_id, "a" * 32)
    assert withdrawn is not None and withdrawn.status == "undeliverable"
    assert messages.posted == []
