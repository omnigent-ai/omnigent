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
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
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
    persistent, triggers, *webhooks = getattr(request, "param", (True, True))
    resolve = routes_tests.resolve_feature_flags

    def with_triggers(env: dict[str, str]) -> object:
        suffix = ",session_triggers" if triggers else ""
        if webhooks:
            suffix += ",webhook_triggers"
        return resolve({"OMNIGENT_FEATURES": env["OMNIGENT_FEATURES"] + suffix})

    monkeypatch.setattr(routes_tests, "resolve_feature_flags", with_triggers)
    app: FastAPI = _build_app(db_uri, tmp_path, persistent=persistent)
    if len(webhooks) > 1:
        app.state.automation_webhook_sender = webhooks[1]
    _make_user(db_uri)
    _register_host(app, _HOST, "alice@example.com")
    async with _serve(app, mock_llm, tmp_path) as client:
        yield client


async def test_create_a_session_triggered_automation(client: httpx.AsyncClient) -> None:
    info = (await client.get("/v1/info", headers=_headers())).json()
    assert info["scheduled_task_session_triggers"] is True
    # Runners read the same answer from the features map.
    assert info["features"]["session_triggers"] is True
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
    assert info["features"]["session_triggers"] is False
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
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Recording wakes the scheduler, which could start the run before it is read here.
    monkeypatch.setattr(session_triggers, "_scheduler_wake", None)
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


async def test_continued_session_can_edit_only_its_own_omnigent_trigger_subscription(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
        token_bound_runner_id,
    )

    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    base_body = _trigger_body()
    agent_id = str(base_body["agent_id"])
    orch_conv = conversations.create_conversation(
        agent_id=agent_id,
        title="Orchestrator",
        host_id=base_body.get("host_id"),
        workspace=base_body.get("workspace"),
    )
    other_conv = conversations.create_conversation(
        agent_id=agent_id,
        title="Other session",
        host_id=base_body.get("host_id"),
        workspace=base_body.get("workspace"),
    )
    orch_token = "orch-runner-token"
    other_token = "other-runner-token"
    conversations.set_runner_id(orch_conv.id, token_bound_runner_id(orch_token))
    conversations.set_runner_id(other_conv.id, token_bound_runner_id(other_token))
    permissions.grant("alice@example.com", orch_conv.id, LEVEL_OWNER)
    permissions.grant("alice@example.com", other_conv.id, LEVEL_OWNER)

    created = await client.post(
        "/v1/scheduled-tasks",
        json=_trigger_body(
            session_mode="continue",
            session_id=orch_conv.id,
            trigger_config={
                "provider": "omnigent",
                "events": ["turn.completed", "input.requested", "turn.failed"],
            },
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]

    # The continued orchestrator session can mute and unmute sessions on its own trigger.
    orch_headers = {
        **_headers(),
        ORCHESTRATION_SOURCE_HEADER: orch_conv.id,
        RUNNER_TUNNEL_TOKEN_HEADER: orch_token,
    }
    muted = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"mute_session_ids": ["s_noisy_1", "s_noisy_2"]},
        headers=orch_headers,
    )
    assert muted.status_code == 200, muted.text
    body = muted.json()
    assert body["trigger_config"]["muted_session_ids"] == ["s_noisy_1", "s_noisy_2"]
    assert set(body["unmutable_events"]) == {"input.requested", "ticket.ask", "turn.failed"}

    unmuted = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"unmute_session_ids": ["s_noisy_1"]},
        headers=orch_headers,
    )
    assert unmuted.status_code == 200, unmuted.text
    assert unmuted.json()["trigger_config"]["muted_session_ids"] == ["s_noisy_2"]

    # It can narrow its trigger without approval, but not widen it back: dropping an
    # event or adding a filter narrows; adding an event or clearing a filter widens.
    narrowed = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"events": ["input.requested", "turn.failed"], "agent_ids": [agent_id]},
        headers=orch_headers,
    )
    assert narrowed.status_code == 200, narrowed.text
    for widening, field in (
        ({"events": ["input.requested", "turn.failed", "turn.completed"]}, "events"),
        ({"agent_ids": None}, "agent_ids"),
        ({"agent_ids": [agent_id, "another-agent"]}, "agent_ids"),
    ):
        refused = await client.patch(
            f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
            json=widening,
            headers=orch_headers,
        )
        assert refused.status_code == 403, (widening, refused.text)
        assert f"widen the trigger ({field})" in refused.text
    kept = await client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert kept.json()["trigger_config"]["events"] == ["input.requested", "turn.failed"]
    assert kept.json()["trigger_config"]["agent_ids"] == [agent_id]

    # Another session owned by the same user cannot edit the orchestrator's subscription.
    other_headers = {
        **_headers(),
        ORCHESTRATION_SOURCE_HEADER: other_conv.id,
        RUNNER_TUNNEL_TOKEN_HEADER: other_token,
    }
    denied = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"mute_session_ids": ["s_x"]},
        headers=other_headers,
    )
    assert denied.status_code == 403, denied.text

    # An agent-marked request without X-Omnigent-Orchestration-Source is rejected.
    missing_source = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"mute_session_ids": ["s_x"]},
        headers={**_headers(), RUNNER_TUNNEL_TOKEN_HEADER: "fake-token"},
    )
    assert missing_source.status_code == 403, missing_source.text

    # Disallowed fields (prompt, permission_mode, include_own_sessions) are rejected (422).
    for forbidden_body in (
        {"prompt": "escalate"},
        {"permission_mode": "bypassPermissions"},
        {"include_own_sessions": True},
    ):
        bad = await client.patch(
            f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
            json=forbidden_body,
            headers=orch_headers,
        )
        assert bad.status_code == 422, (forbidden_body, bad.text)

    # A session_mode="new" event trigger cannot be edited by any agent session.
    new_mode_task = await client.post(
        "/v1/scheduled-tasks",
        json=_trigger_body(session_mode="new"),
        headers=_headers(),
    )
    assert new_mode_task.status_code == 200, new_mode_task.text
    denied_new = await client.patch(
        f"/v1/scheduled-tasks/{new_mode_task.json()['id']}/trigger-subscription",
        json={"mute_session_ids": ["s_x"]},
        headers=orch_headers,
    )
    assert denied_new.status_code == 403, denied_new.text

    # A scheduled (rrule) automation is rejected (400) even by the owner directly.
    sched = await client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "daily",
            "prompt": "check",
            "rrule": "FREQ=DAILY",
            "agent_id": agent_id,
        },
        headers=_headers(),
    )
    assert sched.status_code == 200, sched.text
    not_event = await client.patch(
        f"/v1/scheduled-tasks/{sched.json()['id']}/trigger-subscription",
        json={"mute_session_ids": ["s_x"]},
        headers=_headers(),
    )
    assert not_event.status_code == 400, not_event.text


async def test_a_subscription_update_merges_into_a_concurrent_edit(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    created = await client.post("/v1/scheduled-tasks", json=_trigger_body(), headers=_headers())
    task_id = created.json()["id"]
    url = f"/v1/scheduled-tasks/{task_id}/trigger-subscription"
    update = SqlAlchemyScheduledTaskStore.update
    raced: list[bool] = []

    def racing_update(self, scheduled_task_id, **kwargs):  # type: ignore[no-untyped-def]
        if not raced and "trigger_config" in kwargs:
            # Another edit lands between the route's read and its write.
            raced.append(True)
            current = self.get(scheduled_task_id)
            update(
                self,
                scheduled_task_id,
                trigger_config={**current.trigger_config, "muted_session_ids": ["s_other"]},
            )
        return update(self, scheduled_task_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "update", racing_update)
    muted = await client.patch(url, json={"mute_session_ids": ["s_mine"]}, headers=_headers())
    assert muted.status_code == 200, muted.text
    assert muted.json()["trigger_config"]["muted_session_ids"] == ["s_mine", "s_other"]


async def test_an_oversized_subscription_update_is_refused(client: httpx.AsyncClient) -> None:
    created = await client.post(
        "/v1/scheduled-tasks",
        json=_trigger_body(
            trigger_config={
                **_TRIGGER,
                "session_ids": [uuid.uuid4().hex for _ in range(128)],
            }
        ),
        headers=_headers(),
    )
    assert created.status_code == 200, created.text
    response = await client.patch(
        f"/v1/scheduled-tasks/{created.json()['id']}/trigger-subscription",
        json={"muted_session_ids": [uuid.uuid4().hex for _ in range(256)]},
        headers=_headers(),
    )
    assert response.status_code == 400, response.text
    assert "larger than" in response.text


async def test_a_subscription_update_with_too_many_inputs_is_refused_before_merging(
    client: httpx.AsyncClient,
) -> None:
    created = await client.post(
        "/v1/scheduled-tasks", json=_trigger_body(trigger_config=_TRIGGER), headers=_headers()
    )
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    # One ID repeated: the merged mute list would hold one entry, but the input is refused.
    response = await client.patch(
        f"/v1/scheduled-tasks/{task_id}/trigger-subscription",
        json={"mute_session_ids": ["s1"] * 10_000},
        headers=_headers(),
    )
    assert response.status_code in (400, 422), response.text
    fetched = await client.get(f"/v1/scheduled-tasks/{task_id}", headers=_headers())
    assert fetched.json()["trigger_config"].get("muted_session_ids") in (None, [])


async def test_webhook_requires_opt_in(client: httpx.AsyncClient, db_uri: str) -> None:
    body = _trigger_body(
        trigger_config={"provider": "webhook"},
        session_mode="continue",
        session_id=routes_tests._owned_session(db_uri),
    )
    result = await client.post("/v1/scheduled-tasks", json=body, headers=_headers())
    assert result.status_code == 404


@pytest.mark.parametrize("client", [(True, False, True)], indirect=True)
async def test_webhook_requires_an_owned_session_and_a_bound_sender(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    url = "/v1/scheduled-tasks"
    config = {"provider": "webhook"}
    headers = _headers()
    session = routes_tests._owned_session(db_uri)
    body = _trigger_body(trigger_config=config, session_mode="continue", session_id=session)
    for invalid in (
        {"session_id": None},
        {"session_id": None, "session_mode": "new"},
        {"trigger_config": {**config, "sender": "other@example.com"}},
        {"session_id": routes_tests._owned_session(db_uri, archived=True)},
        {
            "session_id": routes_tests._owned_session(
                db_uri, labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
            )
        },
    ):
        rejected = await client.post(url, headers=headers, json={**body, **invalid})
        assert rejected.status_code == 400, rejected.text
    created = await client.post(url, headers=headers, json=body)
    assert created.status_code == 200, created.text
    task = created.json()
    assert task["trigger_config"] == config
    assert task["webhook_id"] != task["id"]
    hook = f"/v1/webhooks/{task['webhook_id']}"
    edit = f"{url}/{task['id']}"
    assert (await client.get(edit, headers=headers)).json()["webhook_id"] == task["webhook_id"]
    listing = (await client.get(url, headers=headers)).json()["scheduled_tasks"]
    assert [entry["webhook_id"] for entry in listing] == [task["webhook_id"]]
    for change in ({"session_id": None}, {"session_mode": "new"}, {"trigger_config": None}):
        assert (await client.patch(edit, headers=headers, json=change)).status_code == 400
    assert (await client.post(edit + "/run", headers=headers)).status_code == 400
    assert (await client.post(hook, json={})).status_code == 401
    _make_user(db_uri, "other@example.com")
    denied = await client.post(hook, headers=_headers("other@example.com"), json={})
    assert denied.status_code == 403
    assert (await client.post(hook, headers=headers, json=[])).status_code == 400
    oversized = await client.post(hook, headers=headers, json={"detail": "x" * 4096})
    assert oversized.status_code == 413
    keyed = {**headers, "Idempotency-Key": "delivery-1"}
    payload = {"link": "https://example.com/evidence", "state": "failed"}
    first = await client.post(hook, headers=keyed, json=payload)
    assert first.status_code == 202, first.text
    duplicate = await client.post(hook, headers=keyed, json=dict(reversed(payload.items())))
    assert duplicate.status_code == 200
    assert (await client.post(hook, headers=keyed, json={})).status_code == 409
    for _ in range(2):
        assert (await client.post(hook, headers=headers, json={})).status_code == 202
    runs = SqlAlchemyScheduledTaskStore(db_uri).list_runs(task["id"])[0]
    assert len(runs) == 3
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.update_conversation(session, archived=True)
    assert (await client.post(hook, headers=keyed, json=payload)).status_code == 200
    assert (await client.post(hook, headers=headers, json={})).status_code == 410
    conversations.update_conversation(session, archived=False)
    paused = await client.patch(edit, headers=headers, json={"state": "paused"})
    assert paused.status_code == 200, paused.text
    assert (await client.post(hook, headers=headers, json={})).status_code == 404
    resumed = await client.patch(edit, headers=headers, json={"state": "active"})
    assert resumed.json()["webhook_id"] != task["webhook_id"]
    assert (await client.post(hook, headers=headers, json={})).status_code == 404


async def _service_sender(request: object, owner: str) -> str:
    assert owner == "alice@example.com"
    return "sender@example.com"


@pytest.mark.parametrize("client", [(True, False, True, _service_sender)], indirect=True)
async def test_webhook_with_an_explicit_sender(client: httpx.AsyncClient, db_uri: str) -> None:
    _make_user(db_uri, "sender@example.com")
    session = routes_tests._owned_session(db_uri)
    body = _trigger_body(
        trigger_config={"provider": "webhook"}, session_mode="continue", session_id=session
    )
    created = await client.post("/v1/scheduled-tasks", headers=_headers(), json=body)
    assert created.status_code == 200, created.text
    hook = f"/v1/webhooks/{created.json()['webhook_id']}"
    assert (await client.post(hook, json={}, headers=_headers())).status_code == 403
    service = _headers("sender@example.com")
    accepted = await client.post(hook, headers=service, json={"session_id": "another"})
    assert accepted.status_code == 202, accepted.text
    delivery = await client.post(
        hook,
        headers={**service, "Content-Type": "application/json"},
        content='{"state":1,"state":2}',
    )
    assert delivery.status_code == 400
