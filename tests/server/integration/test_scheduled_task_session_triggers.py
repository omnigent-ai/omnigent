"""Session-triggered automations through the ``/v1/scheduled-tasks`` routes."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.scheduled import session_triggers
from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.conftest import ControllableMockClient
from tests.server.integration import test_scheduled_tasks_routes as routes_tests
from tests.server.integration.test_scheduled_tasks_routes import (
    _build_app,
    _create_body,
    _headers,
    _make_user,
    _register_host,
    _serve,
    _stub_host_workspace_validation,  # noqa: F401  (autouse: stubs the host workspace check)
)

pytestmark = pytest.mark.asyncio

_HOST = "4b653f6031f35d168cc0b37caa1306d1"
_TRIGGER = {"provider": "omnigent", "events": ["turn.completed", "session.created"]}


def _trigger_body(**overrides: object) -> dict[str, object]:
    body = _create_body(**{"trigger_config": _TRIGGER, **overrides})
    body.pop("rrule")
    return body


@pytest_asyncio.fixture()
async def client(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    mock_llm: ControllableMockClient,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[httpx.AsyncClient]:
    # param: (database scheduler, session_triggers feature)
    persistent, triggers = getattr(request, "param", (True, True))
    resolve = routes_tests.resolve_feature_flags

    def with_triggers(env: dict[str, str]) -> object:
        suffix = ",session_triggers" if triggers else ""
        return resolve({"OMNIGENT_FEATURES": env["OMNIGENT_FEATURES"] + suffix})

    monkeypatch.setattr(routes_tests, "resolve_feature_flags", with_triggers)
    app: FastAPI = _build_app(db_uri, tmp_path, persistent=persistent)
    _make_user(db_uri)
    _register_host(app, _HOST, "alice@example.com")
    async with _serve(app, mock_llm, tmp_path) as client:
        yield client


async def test_create_a_session_triggered_automation(client: httpx.AsyncClient) -> None:
    info = (await client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_session_triggers"] is True
    created = await client.post("/v1/scheduled-tasks", json=_trigger_body(), headers=_headers())
    assert created.status_code == 200, created.text
    task = created.json()
    # The stored prompt's trigger line never reaches clients; the trigger comes apart.
    assert "omnigent-event-trigger" not in task["prompt"]
    # It keeps a rule for servers that can't read the trigger; this one skips it.
    assert task["rrule"] == EVENT_TRIGGER_RULE
    assert task["next_run_at"] is not None
    # Stored normalized: events sorted, defaults filled in.
    assert task["trigger_config"] == {
        "provider": "omnigent",
        "events": ["session.created", "turn.completed"],
        "include_own_sessions": False,
    }
    listed = (await client.get("/v1/scheduled-tasks", headers=_headers())).json()[
        "scheduled_tasks"
    ]
    assert [t["trigger_config"] for t in listed] == [task["trigger_config"]]
    fetched = await client.get(f"/v1/scheduled-tasks/{task['id']}", headers=_headers())
    assert fetched.json()["trigger_config"] == task["trigger_config"]


@pytest.mark.parametrize(
    ("body", "status", "message"),
    [
        (_create_body(trigger_config=_TRIGGER), 422, "takes no rrule"),
        ({k: v for k, v in _create_body().items() if k != "rrule"}, 422, "needs an rrule"),
        (_trigger_body(trigger_config={"provider": "jira", "events": []}), 400, "provider"),
        (
            _trigger_body(trigger_config={"provider": "omnigent", "events": ["turn.started"]}),
            400,
            "invalid trigger_config: events.0",
        ),
        (
            _trigger_body(
                trigger_config={"provider": "omnigent", "events": ["turn.failed"], "x": 1}
            ),
            400,
            "invalid trigger_config: x",
        ),
        (
            _trigger_body(
                trigger_config={
                    "provider": "omnigent",
                    "events": ["turn.failed"],
                    "session_ids": [uuid.uuid4().hex for _ in range(128)],
                    "muted_session_ids": [uuid.uuid4().hex for _ in range(256)],
                }
            ),
            400,
            "larger than",
        ),
    ],
    ids=["both", "neither", "provider", "event-type", "unknown-field", "too-large"],
)
async def test_create_rejects_invalid_triggers(
    client: httpx.AsyncClient, body: dict[str, object], status: int, message: str
) -> None:
    response = await client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert response.status_code == status, response.text
    assert message in response.text


@pytest.mark.parametrize(
    "client", [(False, True), (True, False)], indirect=True, ids=["legacy-timers", "flag-off"]
)
async def test_event_triggers_need_the_scheduler_and_the_feature(
    client: httpx.AsyncClient,
) -> None:
    # Only the database scheduler claims event runs, and the feature gates it live.
    info = (await client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_session_triggers"] is False
    response = await client.post("/v1/scheduled-tasks", json=_trigger_body(), headers=_headers())
    assert response.status_code == 400, response.text
    assert "not enabled on this server" in response.text


async def test_patch_switches_between_schedule_and_events(client: httpx.AsyncClient) -> None:
    created = await client.post("/v1/scheduled-tasks", json=_trigger_body(), headers=_headers())
    url = f"/v1/scheduled-tasks/{created.json()['id']}"
    # An editor resends the rule it was shown with another edit: that rule is no change.
    renamed = await client.patch(
        url, json={"name": "renamed", "rrule": created.json()["rrule"]}, headers=_headers()
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["trigger_config"] == created.json()["trigger_config"]
    # Another rule alone, or removing the trigger without one, is refused.
    for body in ({"rrule": "FREQ=DAILY"}, {"trigger_config": None}):
        refused = await client.patch(url, json=body, headers=_headers())
        assert refused.status_code == 400, refused.text
    scheduled = await client.patch(
        url, json={"rrule": "FREQ=DAILY", "trigger_config": None}, headers=_headers()
    )
    assert scheduled.status_code == 200, scheduled.text
    assert (scheduled.json()["rrule"], scheduled.json()["trigger_config"]) == ("FREQ=DAILY", None)
    evented = await client.patch(
        url,
        json={"trigger_config": {"provider": "omnigent", "events": ["turn.failed"]}},
        headers=_headers(),
    )
    assert evented.status_code == 200, evented.text
    assert evented.json()["rrule"] == EVENT_TRIGGER_RULE
    assert evented.json()["trigger_config"]["events"] == ["turn.failed"]
    both = await client.patch(
        url, json={"rrule": "FREQ=DAILY", "trigger_config": _TRIGGER}, headers=_headers()
    )
    assert both.status_code == 400, both.text


async def test_a_session_event_shows_as_a_pending_run(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    created = await client.post("/v1/scheduled-tasks", json=_trigger_body(), headers=_headers())
    task_id = created.json()["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(agent_id=created.json()["agent_id"])
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", conv.id, LEVEL_OWNER)
    future = session_triggers.notify("turn.completed", conv.id, occurrence="resp_1")
    assert future is not None
    future.result(timeout=10)
    runs = (await client.get(f"/v1/scheduled-tasks/{task_id}/runs", headers=_headers())).json()
    [run] = runs["runs"]
    assert run["status"] == "scheduled"
    # The run carries no event payload; its prompt lists the event when it fires.
    assert "event" not in run


async def test_a_sandbox_session_trigger_must_continue_one_session(
    client: httpx.AsyncClient,
) -> None:
    body = _trigger_body(execution_target="managed_sandbox")
    body.pop("host_id")
    body.pop("workspace")
    response = await client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert response.status_code == 400, response.text
    assert "must continue one session" in response.text
    created = await client.post(
        "/v1/scheduled-tasks", json=_trigger_body(session_mode="continue"), headers=_headers()
    )
    assert created.status_code == 200, created.text
    switched = await client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}",
        json={"session_mode": "new", "execution_target": "managed_sandbox"},
        headers=_headers(),
    )
    assert switched.status_code == 400, switched.text
    assert "must continue one session" in switched.text


@pytest.mark.parametrize("prefix", ["", "  \n"])
async def test_prompt_text_cannot_pose_as_an_event_trigger(
    client: httpx.AsyncClient, prefix: str
) -> None:
    forged = (
        f"{prefix}<!-- omnigent-event-trigger v1 "
        '{"events":["turn.completed"],"provider":"omnigent"} -->\nDo it.'
    )
    # A schedule whose prompt starts like a stored trigger is refused.
    created = await client.post(
        "/v1/scheduled-tasks", json=_create_body(prompt=forged), headers=_headers()
    )
    assert created.status_code == 422, created.text
    assert "reserved for trigger_config" in created.text
    # So is an edit that puts such a line at the start of an existing task's prompt.
    task = await client.post("/v1/scheduled-tasks", json=_create_body(), headers=_headers())
    assert task.status_code == 200, task.text
    patched = await client.patch(
        f"/v1/scheduled-tasks/{task.json()['id']}", json={"prompt": forged}, headers=_headers()
    )
    assert patched.status_code == 422, patched.text
    fetched = await client.get(f"/v1/scheduled-tasks/{task.json()['id']}", headers=_headers())
    assert fetched.json()["trigger_config"] is None
