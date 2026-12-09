import asyncio
import json
import logging
import random
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from omnigent.entities import MessageData
from omnigent.entities.project_ticket import (
    CommentOnTicket,
    CreateTicket,
    TicketActor,
    UpdateTicket,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.host.frames import (
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostModelOptionsFrame,
    HostStatFrame,
    decode_host_frame,
)
from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.project_ticket_instructions import PROJECT_TICKET_WORK_INSTRUCTION
from omnigent.server import project_ticket_notifications as notifications_module
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from omnigent.server.managed_hosts import parse_sandbox_config
from omnigent.server.project_status_cache import project_status_cache
from omnigent.server.project_ticket_notifications import ProjectTicketNotifications
from omnigent.server.routes import project_tickets as ticket_routes
from omnigent.server.routes.sessions import routes_core
from omnigent.server.sharing_settings import DefaultPublicSessions
from omnigent.stores import project_ticket_store
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SessionActivity,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from tests._helpers.db_checkouts import meter_checkouts
from tests._helpers.polling import poll_until_async
from tests._helpers.session import post_session_bundle
from tests.server.helpers import build_agent_bundle, register_test_runner
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_native_kickoff_duplicate import (
    _simulate_transcript_forwarder_echo,
)
from tests.server.integration.test_sessions_permissions import _register_online_host
from tests.server.integration.test_sessions_web_send_stable_id import _stub_runner
from tests.server.routes.test_projects_crud import ALICE, BOB, PROJECT_AGENT_ID, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents
from tests.server.routes.test_projects_crud import project_app as project_app
from tests.server.routes.test_projects_crud import project_client as project_client

# The auto modes a Lead starts in when nothing chose one, named explicitly.
CLAUDE_AUTO_ARGS = PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
CODEX_AUTO_ARGS = PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]

# Viewer seen state on reads after the viewer's own direct edits.
NOTHING_NEW = {
    "viewer_seen_position": None,
    "new_comment_count": 0,
    "first_new_position": None,
}


async def test_project_creation_has_one_normal_main_session(project_client, db_uri):
    headers = {"Idempotency-Key": str(uuid4())}
    project = (
        await project_client.post("/v1/projects", json={"name": "Shipping"}, headers=headers)
    ).json()
    session_id = project["main_session_id"]
    session = (await project_client.get(f"/v1/sessions/{session_id}")).json()
    assert session["title"] == "Lead"
    assert session["project_id"] == project["id"]
    assert session["project_main_session"] is True
    assert session["agent_name"] == "claude-native-ui"
    assert session["harness"] == "claude-native"
    assert session["project_orchestrator"] is True  # Compatibility alias through 0.25.0.
    assert project["main_session_state"] == "active"
    assert session["status"] == "idle"
    assert session.get("active_response_id") is None
    assert len(session["items"]) == 1
    greeting = session["items"][0]
    assert greeting["type"] == "message"
    assert greeting["status"] == "completed"
    assert greeting["data"]["role"] == "assistant"
    assert greeting["data"]["content"] == [
        {"type": "output_text", "text": "Hello, what would you like to work on?"}
    ]
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert stored.kind == "default"
    # The Lead starts in its harness's auto mode, named so the host's settings can't skip
    # approvals.
    assert stored.terminal_launch_args == CLAUDE_AUTO_ARGS
    again = await project_client.post("/v1/projects", json={"name": "Shipping"}, headers=headers)
    assert again.json()["main_session_id"] == session_id
    assert (
        await project_client.post(f"/v1/projects/{project['id']}/orchestrator")
    ).status_code == 404
    assert (await project_client.get(f"/v1/sessions/{session_id}")).json()["items"] == [greeting]
    info = (await project_client.get("/v1/info")).json()
    assert info["project_tickets"] is True
    assert info["project_ticket_lifecycle"] is True
    assert info["project_ticket_agent_involvement"] is True
    assert info["project_ticket_stages"] is True
    assert info["project_ticket_summary"] is True
    assert info["project_ticket_events_before"] is True
    assert info["durable_initial_input"] is False

    worker = (
        await project_client.post(
            "/v1/sessions",
            json={
                "agent_id": session["agent_id"],
                "project_id": project["id"],
                "title": "Orchestrator",
            },
        )
    ).json()
    worker = (await project_client.get(f"/v1/sessions/{worker['id']}")).json()
    assert worker["project_id"] == project["id"]
    assert worker["project_main_session"] is False
    assert worker["items"] == []
    assert (
        SqlAlchemyConversationStore(db_uri).get_conversation(worker["id"]).terminal_launch_args
        is None
    )
    assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in worker["labels"]


async def test_a_person_adds_attachments_without_a_comment(multi_user_client, db_uri):
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Links", ALICE)
    ticket = ProjectTicketStore(db_uri).create(
        project.id,
        CreateTicket(title="Needs a decision", labels=[{"key": "needs-human"}]),
        TicketActor(ALICE),
    )
    path = f"/v1/projects/{project.id}/tickets/{ticket['id']}"
    outputs = [
        {"type": "link", "url": "https://chat.example.com/archives/C1/p2"},
        {"type": "pull_request", "url": "https://git.example.com/org/repo/pull/7/files"},
    ]
    added = await multi_user_client.post(
        path + "/outputs", json={"outputs": outputs}, headers=_as_user(ALICE)
    )
    assert added.status_code == 201
    # No comment: the open ask stays open and the count doesn't move.
    assert added.json()["labels"] == [{"key": "needs-human"}]
    assert added.json()["comment_count"] == 0
    events = (await multi_user_client.get(path + "/events", headers=_as_user(ALICE))).json()
    assert [event["kind"] for event in events["data"]] == ["created", "output", "output"]
    assert [event["payload"] for event in events["data"][1:]] == [
        outputs[0],
        {"type": "pull_request", "url": "https://git.example.com/org/repo/pull/7"},
    ]
    # Like a comment, it needs write access and at least one valid output.
    assert (
        await multi_user_client.post(
            path + "/outputs", json={"outputs": outputs}, headers=_as_user(BOB)
        )
    ).status_code == 404
    for body in (
        {"outputs": []},
        {"outputs": [{"type": "pull_request", "url": "https://a.example.com/x"}]},
    ):
        rejected = await multi_user_client.post(
            path + "/outputs", json=body, headers=_as_user(ALICE)
        )
        assert rejected.status_code == 422
    # A person's attachment asks nothing, so it rides the burst window like other edits.
    assert not project_ticket_store._wakes_orchestrator(
        "output", outputs[0], TicketActor(ALICE), needs_human_changed=False
    )


async def test_ticket_response_summary_is_owner_private(multi_user_client, db_uri):
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Summary", ALICE)
    ticket = ProjectTicketStore(db_uri).create(
        project.id,
        CreateTicket(title="Needs a decision", labels=[{"key": "needs-human"}]),
        TicketActor(ALICE),
    )
    path = f"/v1/projects/{project.id}/tickets/summary"
    response = await multi_user_client.get(path, headers=_as_user(ALICE))
    assert response.status_code == 200
    assert response.json() == {
        "needs_response_count": 1,
        "is_complete": True,
        "latest_created_at": ticket["created_at"],
    }
    assert (await multi_user_client.get(path, headers=_as_user(BOB))).status_code == 404
    info = (await multi_user_client.get("/v1/info", headers=_as_user(ALICE))).json()
    assert info["project_ticket_summary"] is True


async def test_orchestrator_inherits_defaults_but_not_public_sharing(
    multi_user_client, multi_user_app, db_uri
):
    multi_user_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    response = await multi_user_client.post(
        "/v1/projects",
        json={
            "name": "Private board",
            "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/board", "effort": "high"},
        },
        headers=_as_user(ALICE),
    )
    assert response.status_code == 200, response.text
    project = response.json()
    session_id = project["main_session_id"]
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conversation.agent_id == PROJECT_AGENT_ID
    assert conversation.workspace == "/work/board"
    assert conversation.reasoning_effort == "high"
    permissions = SqlAlchemyPermissionStore(db_uri)
    assert permissions.get(ALICE, session_id).level == LEVEL_OWNER
    assert permissions.get(RESERVED_USER_PUBLIC, session_id) is None
    assert (
        await multi_user_client.get(f"/v1/sessions/{session_id}", headers=_as_user(BOB))
    ).status_code == 404


@pytest.mark.parametrize("unavailable", ["missing", "suppressed"])
async def test_unavailable_native_agents_requires_explicit_agent_and_is_retryable(
    project_client, project_app, project_agents, db_uri, unavailable
):
    if unavailable == "suppressed":
        project_app.state.suppressed_agent_names = {
            native.agent_name for native in NATIVE_CODING_AGENTS
        }
    else:
        for native in NATIVE_CODING_AGENTS:
            project_agents.delete(project_agents.get_by_name(native.agent_name).id)
    headers = {"Idempotency-Key": str(uuid4())}
    response = await project_client.post(
        "/v1/projects", json={"name": "Unconfigured"}, headers=headers
    )
    assert response.status_code == 400
    assert "available project agent" in response.text
    assert SqlAlchemyProjectStore(db_uri).list(user_id=None) == []
    assert SqlAlchemyConversationStore(db_uri).list_conversations().data == []
    retry = await project_client.post(
        "/v1/projects",
        json={
            "name": "Unconfigured",
            "config": {"agent_id": PROJECT_AGENT_ID},
        },
        headers=headers,
    )
    assert retry.status_code == 200, retry.text
    session = (await project_client.get(f"/v1/sessions/{retry.json()['main_session_id']}")).json()
    assert session["agent_name"] == "project-agent"


@pytest.mark.parametrize("bundled", [False, True])
@pytest.mark.parametrize(
    ("harness", "access", "expected_args", "bypass"),
    [
        ("claude-native", {}, CLAUDE_AUTO_ARGS, False),
        ("codex-native", {}, CODEX_AUTO_ARGS, False),
        (
            "claude-native",
            {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]},
            PERMISSION_LAUNCH_ARGS["claude-native"]["auto"],
            False,
        ),
        ("claude-native", {"terminal_launch_args": []}, CLAUDE_AUTO_ARGS, False),
        ("codex-native", {"terminal_launch_args": []}, CODEX_AUTO_ARGS, False),
        ("claude-native", {"terminal_launch_args": None}, CLAUDE_AUTO_ARGS, False),
        (
            "codex-native",
            {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "0"}},
            CODEX_AUTO_ARGS,
            False,
        ),
        (
            "claude-native",
            {"terminal_launch_args": ["--permission-mode", "plan"]},
            ["--permission-mode", "plan"],
            False,
        ),
        # A person who picks the manual mode keeps it.
        (
            "claude-native",
            {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["claude-native"]["default"]},
            PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
            False,
        ),
        (
            "codex-native",
            {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]},
            PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"],
            False,
        ),
        (
            "codex-native",
            {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"]},
            PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"],
            False,
        ),
    ],
)
async def test_existing_project_initializes_main_through_ordinary_sessions(
    project_client, project_agents, db_uri, bundled, harness, access, expected_args, bypass
):
    project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "Existing", None)
    headers = {"Idempotency-Key": str(uuid4())}
    body = {
        "project_id": project.id,
        "project_main_session": True,
        "expected_main_session_id": None,
        **access,
    }
    before = (await project_client.get(f"/v1/projects/{project.id}")).json()
    assert before["main_session_id"] is None and before["main_session_state"] == "absent"

    async def submit():
        if bundled:
            return await post_session_bundle(
                project_client.post,
                "/v1/sessions",
                build_agent_bundle("custom-conductor", executor={"config": {"harness": harness}}),
                metadata=body,
                headers=headers,
            )
        agent = project_agents.get_by_name(f"{harness}-ui")
        return await project_client.post(
            "/v1/sessions", json={**body, "agent_id": agent.id}, headers=headers
        )

    first = await submit()
    second = await submit()
    assert first.status_code == second.status_code == 201
    id_key = "session_id" if bundled else "id"
    assert first.json()[id_key] == second.json()[id_key]
    session_id = first.json()[id_key]
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert stored.terminal_launch_args == expected_args
    assert (stored.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1") is bypass
    assert (await project_client.get(f"/v1/projects/{project.id}")).json()[
        "main_session_id"
    ] == session_id
    session = (await project_client.get(f"/v1/sessions/{session_id}")).json()
    assert session["title"] == "Lead"
    assert len(session["items"]) == 1
    assert session["items"][0]["data"]["content"][0]["text"] == (
        "Hello, what would you like to work on?"
    )
    assert len(SqlAlchemyConversationStore(db_uri).list_conversations().data) == 1


async def test_failed_launch_retains_main_chat_and_idempotent_retry_does_not_relaunch(
    project_client, db_uri, monkeypatch
):
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(uuid4().hex, "Retry", None)
    headers = {"Idempotency-Key": str(uuid4())}
    body = {
        "project_id": project.id,
        "project_main_session": True,
        "expected_main_session_id": None,
    }
    with monkeypatch.context() as launch_failure:
        launch_failure.setattr(
            "omnigent.server.routes.sessions.routes_core._get_runner_client",
            AsyncMock(side_effect=OmnigentError("Launch failed", code=ErrorCode.INVALID_INPUT)),
        )
        response = await project_client.post("/v1/sessions", json=body, headers=headers)
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    assert projects.get(project.id, user_id=None).main_session_id == session_id
    assert response.json()["last_task_error"]["message"] == "Launch failed"
    assert response.json()["status"] == "failed"
    retry = await project_client.post("/v1/sessions", json=body, headers=headers)
    assert retry.status_code == 201
    assert retry.json()["id"] == session_id
    assert len(SqlAlchemyConversationStore(db_uri).list_conversations().data) == 1


@pytest.mark.parametrize("bundled", [False, True])
@pytest.mark.parametrize("enqueue_fails", [False, True])
async def test_main_multipart_binds_before_attachment_input_or_launch(
    multi_user_client, multi_user_app, db_uri, monkeypatch, bundled, enqueue_fails
):
    app = multi_user_app
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    project = projects.create(uuid4().hex, "Attachments", ALICE)
    app.state.host_store = HostStore(db_uri)
    app.state.sandbox_config = parse_sandbox_config(
        {
            "provider": "modal",
            "server_url": "https://managed.example.test",
            "modal": {"image": "docker.io/test/omnigent-host:latest"},
        }
    )
    startup = app.state.startup_inputs
    enqueue = startup.enqueue
    launches = []

    async def accept_input(session_id, event, **kwargs):
        assert projects.get(project.id, user_id=ALICE).main_session_id == session_id
        assert event.data["content"][0]["type"] == "input_file"
        if enqueue_fails:
            raise RuntimeError("input storage is unavailable")
        return await enqueue(session_id, event, **kwargs)

    async def capture_launch(**kwargs):
        session_id = kwargs["session_id"]
        assert projects.get(project.id, user_id=ALICE).main_session_id == session_id
        assert len(conversations.list_pending_inputs(session_id)) == 1
        launches.append(session_id)

    monkeypatch.setattr(startup, "enqueue", accept_input)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_core._run_managed_launch", capture_launch
    )
    metadata = {
        "project_id": project.id,
        "project_main_session": True,
        "expected_main_session_id": None,
        "host_type": "managed",
        "initial_input": {
            "type": "message",
            "data": {
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Use the attachment"},
                ],
            },
        },
    }
    files = [("initial_files", ("context.txt", b"project context", "text/plain"))]
    if bundled:
        files.append(
            ("bundle", ("agent.tar.gz", build_agent_bundle("conductor"), "application/gzip"))
        )
    else:
        metadata.update(
            {
                "agent_id": PROJECT_AGENT_ID,
                "harness_override": "codex",
                "model_override": "gpt-5.4-mini",
                "reasoning_effort": "high",
            }
        )
    headers = {**_as_user(ALICE), "Idempotency-Key": str(uuid4())}
    try:
        response = await multi_user_client.post(
            "/v1/sessions", data={"metadata": json.dumps(metadata)}, files=files, headers=headers
        )
        assert response.status_code == 201, response.text
        session_id = response.json()["session_id" if bundled else "id"]
        assert projects.get(project.id, user_id=ALICE).main_session_id == session_id
        conversation = conversations.get_conversation(session_id)
        assert conversation is not None
        stored = SqlAlchemyFileStore(db_uri).list(session_id=session_id).data
        assert len(stored) == 1 and stored[0].filename == "context.txt"
        snapshot = (
            await multi_user_client.get(f"/v1/sessions/{session_id}", headers=headers)
        ).json()
        if enqueue_fails:
            assert snapshot["status"] == "failed" and snapshot["last_task_error"]
            assert launches == []
        else:
            await poll_until_async(lambda: bool(launches), timeout_s=5)
            assert launches == [session_id]
            assert len(conversations.list_pending_inputs(session_id)) == 1
        if not bundled:
            assert (
                conversation.harness_override,
                conversation.model_override,
                conversation.reasoning_effort,
            ) == ("codex", "gpt-5.4-mini", "high")
        retry = await multi_user_client.post(
            "/v1/sessions", data={"metadata": json.dumps(metadata)}, files=files, headers=headers
        )
        assert retry.status_code == 201, retry.text
        assert retry.json()["session_id" if bundled else "id"] == session_id
        assert len(SqlAlchemyFileStore(db_uri).list(session_id=session_id).data) == 1
        assert launches == ([] if enqueue_fails else [session_id])
    finally:
        await startup.shutdown()


async def test_concurrent_replacement_cannot_overwrite_winner_or_launch_loser(
    project_client, db_uri, monkeypatch
):
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    project = projects.create(uuid4().hex, "Concurrent", None)
    winner = conversations.create_conversation(project_id=project.id, agent_id=PROJECT_AGENT_ID)
    attach = SqlAlchemyProjectStore.set_main_session

    def attach_winner(store, project_id, session_id, *, user_id, expected_main_session_id=None):
        attach(store, project_id, winner.id, user_id=user_id)
        return attach(
            store,
            project_id,
            session_id,
            user_id=user_id,
            expected_main_session_id=expected_main_session_id,
        )

    monkeypatch.setattr(SqlAlchemyProjectStore, "set_main_session", attach_winner)
    launch = AsyncMock()
    monkeypatch.setattr("omnigent.server.routes.sessions.routes_core._get_runner_client", launch)
    response = await project_client.post(
        "/v1/sessions",
        json={
            "project_id": project.id,
            "project_main_session": True,
            "expected_main_session_id": None,
        },
        headers={"Idempotency-Key": str(uuid4())},
    )
    assert response.status_code == 409, response.text
    assert projects.get(project.id, user_id=None).main_session_id == winner.id
    launch.assert_not_called()
    assert [session.id for session in conversations.list_conversations().data] == [winner.id]
    assert (await project_client.get(f"/v1/sessions/{winner.id}")).json()["items"] == []


@pytest.mark.parametrize("new_project", [False, True])
async def test_same_key_concurrent_creations_keep_one_session(
    project_client, db_uri, monkeypatch, new_project
):
    prepared = 0
    both_prepared = asyncio.Event()
    prepare = routes_core.prepare_main_creation

    async def prepare_together(*args, **kwargs):
        nonlocal prepared
        result = await prepare(*args, **kwargs)
        prepared += 1
        if prepared >= 2:
            both_prepared.set()
        await asyncio.wait_for(both_prepared.wait(), timeout=5)
        return result

    monkeypatch.setattr(routes_core, "prepare_main_creation", prepare_together)
    headers = {"Idempotency-Key": str(uuid4())}
    if new_project:
        path, body, success = "/v1/projects", {"name": "One operation"}, 200
    else:
        project = SqlAlchemyProjectStore(db_uri).create(uuid4().hex, "One operation", None)
        path, body, success = (
            "/v1/sessions",
            {
                "project_id": project.id,
                "project_main_session": True,
                "expected_main_session_id": None,
            },
            201,
        )
    responses = await asyncio.gather(
        *[project_client.post(path, json=body, headers=headers) for _ in range(2)]
    )
    assert any(response.status_code == success for response in responses)
    assert all(response.status_code in (success, 409) for response in responses), [
        r.text for r in responses
    ]
    conversations = SqlAlchemyConversationStore(db_uri).list_conversations().data
    assert len(conversations) == 1
    retry = await project_client.post(path, json=body, headers=headers)
    assert retry.status_code == success, retry.text
    session_id = retry.json()["main_session_id" if new_project else "id"]
    assert session_id == conversations[0].id
    assert len(SqlAlchemyConversationStore(db_uri).list_items(session_id).data) == 1


@pytest.mark.parametrize(
    "state", ["absent", "missing", "archived", "active", "inaccessible", "foreign"]
)
@pytest.mark.parametrize("bundled", [False, True])
async def test_main_lifecycle_read_is_nonmutating_and_only_recoverable_states_replace(
    multi_user_client, multi_user_app, db_uri, state, bundled
):
    client = multi_user_client
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    project = projects.create(uuid4().hex, "Lifecycle", ALICE)
    old_id = None
    if state != "absent":
        old = conversations.create_conversation(project_id=project.id, agent_id=PROJECT_AGENT_ID)
        old_id = old.id
        permissions.grant(ALICE if state != "inaccessible" else BOB, old.id, LEVEL_OWNER)
        projects.set_main_session(project.id, old.id, user_id=ALICE)
        if state == "archived":
            archived = await client.patch(
                f"/v1/sessions/{old.id}", json={"archived": True}, headers=_as_user(ALICE)
            )
            assert archived.status_code == 200, archived.text
        elif state == "missing":
            assert (
                await client.delete(f"/v1/sessions/{old.id}", headers=_as_user(ALICE))
            ).status_code == 200
        elif state == "foreign":
            other = projects.create(uuid4().hex, "Other", ALICE)
            conversations.set_conversation_project(old.id, other.id)
    before_count = len(conversations.list_conversations().data)
    for _ in range(2):
        snapshot = (await client.get(f"/v1/projects/{project.id}", headers=_as_user(ALICE))).json()
        assert snapshot["main_session_id"] == old_id
        assert snapshot["main_session_state"] == (
            "unavailable" if state in ("inaccessible", "foreign") else state
        )
    assert len(conversations.list_conversations().data) == before_count
    multi_user_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    headers = {**_as_user(ALICE), "Idempotency-Key": str(uuid4())}
    metadata = {
        "project_id": project.id,
        "project_main_session": True,
        "expected_main_session_id": old_id,
    }

    async def submit():
        if bundled:
            return await post_session_bundle(
                client.post,
                "/v1/sessions",
                build_agent_bundle("custom-conductor"),
                metadata=metadata,
                headers=headers,
            )
        return await client.post(
            "/v1/sessions", json={**metadata, "agent_id": PROJECT_AGENT_ID}, headers=headers
        )

    result = await submit()
    if state in ("active", "inaccessible", "foreign"):
        assert result.status_code == 409, result.text
        assert projects.get(project.id, user_id=ALICE).main_session_id == old_id
        assert len(conversations.list_conversations().data) == before_count
        return
    assert result.status_code == 201, result.text
    new_id = result.json()["session_id" if bundled else "id"]
    assert new_id != old_id
    assert projects.get(project.id, user_id=ALICE).main_session_id == new_id
    assert permissions.get(RESERVED_USER_PUBLIC, new_id) is None
    retry = await submit()
    assert retry.status_code == 201, retry.text
    assert retry.json()["session_id" if bundled else "id"] == new_id
    assert len(conversations.list_conversations().data) == before_count + 1
    new = (await client.get(f"/v1/sessions/{new_id}", headers=_as_user(ALICE))).json()
    assert new["project_main_session"] is True
    assert new["agent_name"] == ("custom-conductor" if bundled else "project-agent")
    assert new["items"][0]["data"]["model"] == new["agent_name"]
    if state == "archived":
        restored = await client.patch(
            f"/v1/sessions/{old_id}", json={"archived": False}, headers=_as_user(ALICE)
        )
        assert restored.status_code == 200
        assert projects.get(project.id, user_id=ALICE).main_session_id == new_id
        assert (await client.get(f"/v1/sessions/{old_id}", headers=_as_user(ALICE))).json()[
            "project_main_session"
        ] is False


async def test_main_creation_requires_owner_idempotency_and_expected_pointer(
    multi_user_client, db_uri
):
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(uuid4().hex, "Validation", ALICE)
    body = {
        "project_id": project.id,
        "project_main_session": True,
        "expected_main_session_id": None,
    }
    for patch, headers, expected in (
        ({}, _as_user(ALICE), 400),
        ({}, {**_as_user(ALICE), "Idempotency-Key": "invalid"}, 400),
        (
            {"expected_main_session_id": uuid4().hex},
            {**_as_user(ALICE), "Idempotency-Key": str(uuid4())},
            409,
        ),
        ({}, {**_as_user(BOB), "Idempotency-Key": str(uuid4())}, 404),
        (
            {"parent_session_id": uuid4().hex},
            {**_as_user(ALICE), "Idempotency-Key": str(uuid4())},
            422,
        ),
    ):
        response = await multi_user_client.post(
            "/v1/sessions", json={**body, **patch}, headers=headers
        )
        assert response.status_code == expected, response.text
    assert projects.get(project.id, user_id=ALICE).main_session_id is None
    assert SqlAlchemyConversationStore(db_uri).list_conversations().data == []


async def test_project_main_assignment_validates_target_and_cas(multi_user_client, db_uri):
    projects = SqlAlchemyProjectStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    project = projects.create(uuid4().hex, "Assignment", ALICE)
    other = projects.create(uuid4().hex, "Other", ALICE)
    valid = conversations.create_conversation(project_id=project.id, agent_id=PROJECT_AGENT_ID)
    permissions.grant(ALICE, valid.id, LEVEL_OWNER)
    path = f"/v1/projects/{project.id}"
    for kind in ("missing", "archived", "foreign", "inaccessible", "child"):
        target = conversations.create_conversation(
            project_id=other.id if kind == "foreign" else project.id,
            parent_conversation_id=valid.id if kind == "child" else None,
        )
        permissions.grant(BOB if kind == "inaccessible" else ALICE, target.id, LEVEL_OWNER)
        if kind == "missing":
            await conversations.delete_conversation(target.id)
        elif kind == "archived":
            conversations.update_conversation(target.id, archived=True)
        rejected = await multi_user_client.patch(
            path,
            json={"main_session_id": target.id, "expected_main_session_id": None},
            headers=_as_user(ALICE),
        )
        assert rejected.status_code in (400, 403, 404), rejected.text
        assert projects.get(project.id, user_id=ALICE).main_session_id is None
    assigned = await multi_user_client.patch(
        path,
        json={"main_session_id": valid.id, "expected_main_session_id": None},
        headers=_as_user(ALICE),
    )
    assert assigned.status_code == 200 and assigned.json()["main_session_id"] == valid.id
    next_session = conversations.create_conversation(project_id=project.id)
    permissions.grant(ALICE, next_session.id, LEVEL_OWNER)
    stale = await multi_user_client.patch(
        path,
        json={"main_session_id": next_session.id, "expected_main_session_id": None},
        headers=_as_user(ALICE),
    )
    assert stale.status_code == 409
    assert projects.get(project.id, user_id=ALICE).main_session_id == valid.id


async def test_orchestrator_session_choices_are_independent_and_do_not_change_agent(
    project_client, project_agents, db_uri
):
    choices = [
        ("project-agent", "codex", "gpt-5.4-mini", "high"),
        ("project-agent", "claude-sdk", "claude-sonnet-4-6", "medium"),
        ("claude-native-ui", "claude-native", "claude-sonnet-4-6", "high"),
        ("codex-native-ui", "codex-native", "gpt-5.4-mini", "high"),
    ]
    for agent_name, harness, model, effort in choices:
        agent = project_agents.get_by_name(agent_name)
        override = harness if agent_name == "project-agent" else None
        response = await project_client.post(
            "/v1/projects",
            json={
                "name": harness,
                "config": {
                    "agent_id": agent.id,
                    **({"harness": override} if override else {}),
                    "model": model,
                    "effort": effort,
                    "workspace": "/work/project",
                },
            },
            headers={"Idempotency-Key": str(uuid4())},
        )
        assert response.status_code == 200, response.text
        session_id = response.json()["main_session_id"]
        stored = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
        assert (
            stored.agent_id,
            stored.harness_override,
            stored.model_override,
            stored.reasoning_effort,
        ) == (agent.id, override, model, effort)
        # The Lead starts in its harness's auto mode, named so the host's settings can't
        # skip approvals; a harness with no auto mode starts with no mode flag.
        assert stored.terminal_launch_args == {
            "claude-native": CLAUDE_AUTO_ARGS,
            "codex-native": CODEX_AUTO_ARGS,
        }.get(harness)
        assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in stored.labels
        snapshot = (await project_client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["harness"] == harness and snapshot["agent_name"] == agent_name
        await project_client.patch(
            f"/v1/projects/{response.json()['id']}",
            json={"config": {"harness": "pi", "effort": "low"}},
        )
        unchanged = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
        assert (
            unchanged.harness_override,
            unchanged.model_override,
            unchanged.reasoning_effort,
        ) == (override, model, effort)
        assert unchanged.terminal_launch_args == stored.terminal_launch_args
        assert unchanged.labels == stored.labels
        assert project_agents.get(agent.id).bundle_location == agent.bundle_location


@pytest.mark.parametrize("explicit_host", [False, True])
async def test_name_only_project_uses_owned_host_home_and_normal_launch(
    multi_user_client, multi_user_app, project_agents, db_uri, monkeypatch, explicit_host
):
    app = multi_user_app
    app.state.host_store = HostStore(db_uri)
    foreign_host, own_host = uuid4().hex, uuid4().hex
    _register_online_host(app, foreign_host, BOB)
    _register_online_host(app, own_host, ALICE)
    # Readiness arrives in the host's hello (and later readiness frames), where the
    # server keeps it; claude-native is unconfigured unless the project names an agent.
    app.state.host_registry.get(own_host).hello.configured_harnesses = {
        "claude-native": explicit_host,
        "codex-native": True,
    }
    agent = project_agents.get_by_name("codex-native-ui")
    launches = []

    def answer_host(connection, payload):
        assert connection.host_id == own_host
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {
                    "status": "ok",
                    "exists": True,
                    "type": "directory",
                    "canonical_path": "/home/owner",
                }
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            conversation = SqlAlchemyConversationStore(db_uri).get_conversation(frame.session_id)
            project = SqlAlchemyProjectStore(db_uri).get(conversation.project_id, user_id=ALICE)
            assert project.main_session_id == frame.session_id
            items = SqlAlchemyConversationStore(db_uri).list_items(frame.session_id).data
            assert len(items) == 1 and items[0].type == "message"
            assert isinstance(items[0].data, MessageData)
            assert items[0].data.role == "assistant"
            assert frame.harness == "codex-native"
            if explicit_host:
                assert (
                    conversation.harness_override,
                    conversation.model_override,
                    conversation.reasoning_effort,
                ) == (None, "gpt-5.4-mini", "high")
            launches.append(frame)
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        elif isinstance(frame, HostModelOptionsFrame):
            # The server fills the new Lead's model picker from its host.
            connection.pending_model_options[frame.request_id].set_result(
                {"status": "ok", "models": []}
            )
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(app.state.host_registry, "send_text", answer_host)
    response = await multi_user_client.post(
        "/v1/projects",
        json={
            "name": "Home board",
            "config": {
                "host_id": own_host,
                "agent_id": agent.id,
                "model": "gpt-5.4-mini",
                "effort": "high",
            }
            if explicit_host
            else {},
        },
        headers=_as_user(ALICE),
    )
    assert response.status_code == 200, response.text
    session_id = response.json()["main_session_id"]
    conversation = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conversation.host_id == own_host and conversation.workspace == "/home/owner"
    assert conversation.runner_id and len(launches) == 1


async def test_board_api_lifecycle_and_no_deletion(project_client):
    project = (await project_client.post("/v1/projects", json={"name": "Shipping"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    labels = [{"key": "source", "value": "report"}]
    created = await project_client.post(base, json={"title": "Ship", "labels": labels})
    assert created.status_code == 201
    ticket = created.json()
    assert ticket["stage_id"] == "open" and ticket["description"] == ""
    assert ticket["labels"] == labels and not {"tags", "lead_session_id"} & ticket.keys()
    path = base + f"/{ticket['id']}"
    response = await project_client.patch(
        path,
        json={"labels": [{"key": "needs-human", "value": "review"}], "stage_id": "in_progress"},
    )
    assert response.status_code == 200
    assert (await project_client.get(base, params={"stage_id": "in_progress", "limit": 1})).json()[
        "data"
    ][0]["id"] == ticket["id"]
    assert (await project_client.patch(path, json={"stage_id": "done"})).status_code == 200
    comment = await project_client.post(
        path + "/comments",
        json={
            "text": "Review the PR",
            "outputs": [
                {"type": "pull_request", "url": "https://git.example.com/org/repo/pull/42/files"}
            ],
        },
    )
    assert comment.status_code == 201
    outputs = (await project_client.get(path + "/events", params={"kind": "output"})).json()[
        "data"
    ]
    assert outputs[0]["payload"] == {
        "type": "pull_request",
        "url": "https://git.example.com/org/repo/pull/42",
    }
    completed = await project_client.patch(
        path, json={"stage_id": "done", "comment": "Tests passed"}
    )
    assert completed.status_code == 200
    assert completed.json()["comment_count"] == 2
    assert completed.json()["labels"] == [{"key": "needs-human", "value": "review"}]
    assert {"plan", "review_summary", "completion_summary"}.isdisjoint(completed.json())
    events_before = (await project_client.get(path + "/events")).json()
    rejected = await project_client.patch(
        path, json={"description": "Must not be applied", "review_action": "approve"}
    )
    assert rejected.status_code == 422
    assert (await project_client.get(path)).json()["description"] == ""
    assert (await project_client.get(path + "/events")).json() == events_before
    for method, url, body, field in (
        ("POST", base, {"title": "Rejected", "tags": labels}, "tags"),
        ("PATCH", path, {"tags": [], "description": "Must not be applied"}, "tags"),
        ("POST", base, {"title": "Rejected", "lead_session_id": None}, "lead_session_id"),
        ("PATCH", path, {"lead_session_id": uuid4().hex}, "lead_session_id"),
        (
            "PATCH",
            path,
            {"lead_session_id": None, "description": "Must not be applied"},
            "lead_session_id",
        ),
    ):
        rejected = await project_client.request(method, url, json=body)
        assert rejected.status_code == 422
        assert any(error["loc"] == ["body", field] for error in rejected.json()["detail"])
    # A read adds what an edit's response omits: the final-update state and approvers.
    assert (await project_client.get(path)).json() == {
        **completed.json(),
        "agents": [],
        "agents_has_more": False,
        "has_running_agents": False,
        "pending_approvals": [],
        "paused_sessions": [],
        "final_update": None,
        "needs_final_update": True,
        "product_approvers": [],
        # A person's read lists the sign-offs they may give an open ask; none here.
        "sign_offs": [],
        # It also carries their own latest answer and the sign-offs still owed; none here.
        "my_answer": None,
        "pending_sign_offs": [],
        **NOTHING_NEW,
    }
    assert (await project_client.get(path + "/events")).json() == events_before
    assert len((await project_client.get(base)).json()["data"]) == 1
    schemas = (await project_client.get("/openapi.json")).json()["components"]["schemas"]
    for name in ("CreateTicket", "UpdateTicket"):
        assert "labels" in schemas[name]["properties"]
        assert not {"tags", "lead_session_id"} & schemas[name]["properties"].keys()
    assert "TicketLabel" in schemas and "TicketTag" not in schemas
    assert (await project_client.delete(path)).status_code in (404, 405)
    assert (await project_client.delete(f"/v1/projects/{project['id']}")).status_code == 409
    assert (await project_client.get(path)).status_code == 200
    assert (await project_client.get(base, params={"limit": 101})).status_code == 422
    assert (
        await project_client.post(
            path + "/comments", json={"text": "Hi", "notify_orchestrator": False}
        )
    ).status_code == 422


async def test_custom_stage_api_and_ticket_tools_share_real_project_definitions(project_client):
    from omnigent.runner.project_tickets import execute_ticket_tool

    project = (await project_client.post("/v1/projects", json={"name": "Response"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    source = project["main_session_id"]
    empty = json.loads(await execute_ticket_tool("sys_ticket_list", {}, project_client, source))
    assert empty["data"] == []
    assert "agent_guidance" not in empty
    guided = json.loads(
        await execute_ticket_tool(
            "sys_ticket_list", {"include_guidance": True}, project_client, source
        )
    )
    assert guided["agent_guidance"] == PROJECT_TICKET_WORK_INSTRUCTION
    assert "agent_guidance" not in (await project_client.get(base)).json()
    stages = await project_client.get(base + "/stages")
    assert stages.status_code == 200 and stages.json()["initial_stage_id"] == "open"
    ticket = (
        await project_client.post(
            base,
            json={
                "title": "Investigate",
                "description": "Keep context",
                "labels": [{"key": "needs-human"}],
            },
        )
    ).json()
    configuration = {
        "stages": [
            {"id": "triage", "name": "New"},
            {
                "id": "verifying",
                "name": "Verifying",
                "instructions": "Attach recovery evidence",
                "color": "purple",
                "icon": "search",
            },
            {"id": "resolved", "name": "Resolved"},
        ],
        "moves": {"open": "triage"},
    }
    events_before = (await project_client.get(f"{base}/{ticket['id']}/events")).json()
    rejected = json.loads(
        await execute_ticket_tool(
            "sys_ticket_stages_update",
            {"stages": configuration["stages"]},
            project_client,
            source,
        )
    )
    assert "HTTP 400" in rejected["error"]
    assert "contains tickets" in rejected["detail"]
    assert (await project_client.get(base + "/stages")).json() == stages.json()
    assert (await project_client.get(f"{base}/{ticket['id']}")).json() == {
        **ticket,
        "agents": [],
        "agents_has_more": False,
        "has_running_agents": False,
        "pending_approvals": [],
        "paused_sessions": [],
        "final_update": None,
        "needs_final_update": False,
        "product_approvers": [],
        # A person's read lists the sign-offs they may give an open ask; none here.
        "sign_offs": [],
        # It also carries their own latest answer and the sign-offs still owed; none here.
        "my_answer": None,
        "pending_sign_offs": [],
        **NOTHING_NEW,
    }
    assert (await project_client.get(f"{base}/{ticket['id']}/events")).json() == events_before
    configured = json.loads(
        await execute_ticket_tool(
            "sys_ticket_stages_update", configuration, project_client, source
        )
    )
    assert configured["initial_stage_id"] == "triage"
    assert [stage["is_complete"] for stage in configured["stages"]] == [False, False, True]
    assert (await project_client.get(base + "/stages")).json() == configured
    assert (await project_client.get(base + "/stages", params={"include_usage": True})).json()[
        "occupied_stage_ids"
    ] == ["triage"]
    human_ticket = (await project_client.get(f"{base}/{ticket['id']}")).json()
    assert human_ticket["stage_id"] == "triage"
    assert human_ticket["description"] == "Keep context"
    assert human_ticket["labels"] == ticket["labels"]
    assert "agent_guidance" not in human_ticket
    events = (await project_client.get(f"{base}/{ticket['id']}/events")).json()["data"]
    assert events[:-1] == events_before["data"]
    assert events[-1]["session_id"] == source
    assert events[-1]["payload"]["reason"] == "stage_removed"
    assert (await project_client.post(base, json={"title": "Next"})).json()["stage_id"] == "triage"
    listed = json.loads(
        await execute_ticket_tool("sys_ticket_list", {"compact": False}, project_client, source)
    )
    assert listed["stages"] == configured["stages"]
    assert "agent_guidance" not in listed
    detail = json.loads(
        await execute_ticket_tool(
            "sys_ticket_get", {"ticket_id": ticket["id"]}, project_client, source
        )
    )
    assert detail["stages"][1]["instructions"] == "Attach recovery evidence"
    assert detail["stages"][1]["color"] == "purple"
    assert detail["stages"][1]["icon"] == "search"
    assert "agent_guidance" not in detail["ticket"]
    moved = json.loads(
        await execute_ticket_tool(
            "sys_ticket_update",
            {
                "ticket_id": ticket["id"],
                "stage_id": "verifying",
                "description": "Recovery looks good",
            },
            project_client,
            source,
        )
    )
    assert moved["stage_id"] == "verifying"
    completed_without_summary = json.loads(
        await execute_ticket_tool(
            "sys_ticket_update",
            {"ticket_id": ticket["id"], "stage_id": "resolved"},
            project_client,
            source,
        )
    )
    assert completed_without_summary["stage_id"] == "resolved"
    assert "completion_summary" not in completed_without_summary
    completed = json.loads(
        await execute_ticket_tool(
            "sys_ticket_update",
            {
                "ticket_id": ticket["id"],
                "stage_id": "resolved",
                "comment": "Evidence attached",
            },
            project_client,
            source,
        )
    )
    assert completed["stage_id"] == "resolved"
    assert completed["description"] == "Recovery looks good"
    for invalid in (
        {**configuration, "stages": [configuration["stages"][0]] * 2},
        {**configuration, "stages": []},
        {"stages": [{"id": "triage", "name": "New", "color": "#ff0000"}]},
        {"stages": [{"id": "triage", "name": "New", "icon": "<svg />"}]},
    ):
        assert (await project_client.put(base + "/stages", json=invalid)).status_code == 422
    assert (
        await project_client.patch(f"{base}/{ticket['id']}", json={"stage_id": "foreign"})
    ).status_code == 400
    assert (await project_client.get(base, params={"stage_id": "foreign"})).status_code == 400
    reordered = json.loads(
        await execute_ticket_tool(
            "sys_ticket_stages_update",
            {
                "stages": [
                    configuration["stages"][1],
                    {"id": "triage", "name": "Queued"},
                    configuration["stages"][2],
                ]
            },
            project_client,
            source,
        )
    )
    assert reordered["initial_stage_id"] == "verifying"
    assert [stage["id"] for stage in reordered["stages"]] == ["verifying", "triage", "resolved"]
    assert reordered["stages"][1]["name"] == "Queued"
    assert reordered["stages"][0]["color"] == "purple"
    assert reordered["stages"][0]["icon"] == "search"
    assert (await project_client.get(f"{base}/{ticket['id']}")).json()["stage_id"] == "resolved"


async def test_an_agent_comment_reads_its_calling_session_once_and_roles_from_the_kept_team(
    multi_user_client, db_uri, monkeypatch
):
    """The comment's guards share one read of the calling session; roles come from the team."""
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Reads"}, headers=_as_user(ALICE))
    ).json()
    SqlAlchemyProjectStore(db_uri).create_identity(
        project["id"], uuid4().hex, user_id=ALICE, name="Reviewer"
    )
    path = f"/v1/projects/{project['id']}/tickets"
    source = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project["id"])
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, source.id, LEVEL_OWNER)
    headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }
    ticket = (await client.post(path, json={"title": "Reads"}, headers=headers)).json()
    comments = f"{path}/{ticket['id']}/comments"
    warm = await client.post(comments, json={"text": "Warm the team copy"}, headers=headers)
    assert warm.status_code == 201, warm.text
    session_reads: list[str] = []
    role_reads: list[str] = []
    read_session = SqlAlchemyConversationStore.get_conversation
    list_roles = SqlAlchemyProjectStore.list_identities

    def counted_session(store, conversation_id):
        session_reads.append(conversation_id)
        return read_session(store, conversation_id)

    def counted_roles(store, project_id, **kwargs):
        role_reads.append(project_id)
        return list_roles(store, project_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", counted_session)
    monkeypatch.setattr(SqlAlchemyProjectStore, "list_identities", counted_roles)

    response = await client.post(comments, json={"text": "Agent note"}, headers=headers)

    assert response.status_code == 201, response.text
    assert session_reads.count(source.id) == 1
    assert role_reads == []


async def test_agent_source_is_project_scoped_owned_bound_and_private(multi_user_client, db_uri):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Private"}, headers=_as_user(ALICE))
    ).json()
    path = f"/v1/projects/{project['id']}/tickets"
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(project_id=project["id"])
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(ALICE, source.id, LEVEL_OWNER)
    headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }
    response = await client.post(path, json={"title": "Agent ticket"}, headers=headers)
    assert response.status_code == 201, response.text
    ticket_id = response.json()["id"]
    guided = {"include_guidance": "true"}
    agent_page = (await client.get(path, headers=headers)).json()
    assert "agent_guidance" not in agent_page
    # Agents never draw cards, so their lists skip the stall lookup; a person's keeps it.
    assert agent_page["data"] and all("stall" not in row for row in agent_page["data"])
    person_page = (await client.get(path, headers=_as_user(ALICE))).json()
    assert all("stall" in row for row in person_page["data"])
    assert (await client.get(path, headers=headers, params=guided)).json()["agent_guidance"] == (
        PROJECT_TICKET_WORK_INSTRUCTION
    )
    assert (await client.get(f"{path}/{ticket_id}", headers=headers, params=guided)).json()[
        "agent_guidance"
    ] == PROJECT_TICKET_WORK_INSTRUCTION
    events = (await client.get(f"{path}/{ticket_id}/events", headers=headers)).json()["data"]
    assert events[0]["session_id"] == source.id and events[0]["user_id"] == ALICE
    stages = (await client.get(path + "/stages", headers=headers)).json()
    assert (await client.put(path + "/stages", json=stages, headers=headers)).status_code == 200
    assert (await client.get(path, headers=_as_user(BOB))).status_code == 404
    assert (await client.get(path + "/stages", headers=_as_user(BOB))).status_code == 404
    assert (
        await client.put(path + "/stages", json=stages, headers=_as_user(BOB))
    ).status_code == 404
    assert (
        await client.get(path, headers={**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: source.id})
    ).status_code == 403
    assert (
        await client.put(
            path + "/stages",
            json=stages,
            headers={**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: source.id},
        )
    ).status_code == 403
    other = (
        await client.post("/v1/projects", json={"name": "Other"}, headers=_as_user(ALICE))
    ).json()
    assert (
        await client.get(f"/v1/projects/{other['id']}/tickets", headers=headers)
    ).status_code == 403
    assert (
        await client.put(
            f"/v1/projects/{other['id']}/tickets/stages", json=stages, headers=headers
        )
    ).status_code == 403
    permissions.ensure_user(BOB)
    permissions.grant(BOB, source.id, LEVEL_EDIT)
    assert (await client.get(path, headers=headers)).status_code == 403
    assert (
        await client.post(path, json={"title": "Shared writer"}, headers=headers)
    ).status_code == 403
    assert (await client.get(path + "/stages", headers=headers)).status_code == 403
    assert (await client.put(path + "/stages", json=stages, headers=headers)).status_code == 403


async def test_links_require_same_project_and_preserve_history(project_client, db_uri):
    project = (await project_client.post("/v1/projects", json={"name": "Links"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Keep history"})).json()
    path = f"{base}/{ticket['id']}"
    store = SqlAlchemyConversationStore(db_uri)
    source = store.create_conversation(project_id=project["id"])
    foreign = store.create_conversation()
    assert (
        await project_client.post(
            path + "/sessions", json={"session_id": foreign.id, "involvement": "Not this project"}
        )
    ).status_code == 400
    assert (
        await project_client.post(
            path + "/sessions", json={"session_id": source.id, "involvement": " Plan the work "}
        )
    ).status_code == 200
    assert (await project_client.get(path + "/sessions")).json()["data"][0][
        "session_id"
    ] == source.id
    assert (await project_client.get(path + "/sessions")).json()["data"][0][
        "involvement"
    ] == "Plan the work"
    assert (
        await project_client.post(
            path + "/sessions", json={"session_id": source.id, "involvement": "Build the plan"}
        )
    ).status_code == 200
    assert (await project_client.get(path + "/sessions")).json()["data"][0][
        "involvement"
    ] == "Build the plan"
    await store.delete_conversation(source.id)
    assert (await project_client.get(path)).json()["stage_id"] == "open"
    assert len((await project_client.get(path + "/events")).json()["data"]) == 3


@pytest.mark.parametrize(
    ("persisted", "cached", "archived", "expected"),
    [
        ("running", None, False, True),
        ("running", "idle", False, False),
        ("idle", "running", False, True),
        ("waiting", None, False, False),
        ("failed", None, False, False),
        ("running", None, True, False),
        (None, None, False, None),
        ("running", None, None, None),
        ("idle", "unknown", False, None),
    ],
)
def test_ticket_running_projection_uses_only_known_live_activity(
    monkeypatch, persisted, cached, archived, expected
):
    session_id = uuid4().hex
    monkeypatch.setattr(
        ticket_routes, "_session_status_cache", {session_id: cached} if cached else {}
    )
    sessions = {
        session_id: SessionActivity(updated_at=0, live_status=persisted, archived=archived)
    }
    assert ticket_routes._has_running_agents([session_id], sessions, has_more=False) is expected
    assert ticket_routes._has_running_agents([session_id], sessions, has_more=True) is (
        True if expected is True else None
    )
    assert ticket_routes._has_running_agents([session_id], {}, has_more=False) is None


async def test_ticket_running_projection_batches_links_and_respects_access(
    multi_user_client, db_uri, monkeypatch
):
    client = multi_user_client
    headers = _as_user(ALICE)
    project = (
        await client.post("/v1/projects", json={"name": "Activity"}, headers=headers)
    ).json()
    base = f"/v1/projects/{project['id']}/tickets"
    active = (await client.post(base, json={"title": "Working"}, headers=headers)).json()
    quiet = (await client.post(base, json={"title": "Unassigned"}, headers=headers)).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    worker = conversations.create_conversation(
        project_id=project["id"], agent_id=PROJECT_AGENT_ID, harness_override="codex"
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(ALICE, worker.id, LEVEL_OWNER)
    assert (
        await client.post(
            f"{base}/{active['id']}/sessions", json={"session_id": worker.id}, headers=headers
        )
    ).status_code == 200
    conversations.set_session_live_status(worker.id, "running")
    monkeypatch.setattr(
        ticket_routes, "_session_status_cache", {project["main_session_id"]: "running"}
    )
    original = SqlAlchemyConversationStore.get_session_activity
    original_access = SqlAlchemyPermissionStore.session_access
    batches = []
    grant_batches = []

    def capture(store, session_ids):
        batches.append(session_ids)
        return original(store, session_ids)

    def capture_access(store, user_id, session_ids):
        grant_batches.append((list(session_ids), user_id))
        return original_access(store, user_id, session_ids)

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_session_activity", capture)
    monkeypatch.setattr(SqlAlchemyPermissionStore, "session_access", capture_access)
    page = (await client.get(base, headers=headers)).json()["data"]
    assert {row["id"]: row["has_running_agents"] for row in page} == {
        active["id"]: True,
        quiet["id"]: False,
    }
    assert batches == [[worker.id]]
    # The viewer's grants, the public ones, the admin flag and project levels: one read.
    assert grant_batches == [([worker.id], ALICE)]
    active_row = next(row for row in page if row["id"] == active["id"])
    identity = {"agent_name": "project-agent", "harness": "codex", "persona": None}
    assert active_row["agents"] == [identity] and active_row["agents_has_more"] is False
    assert next(row for row in page if row["id"] == quiet["id"])["agents"] == []
    ticket_routes._session_status_cache[worker.id] = "idle"
    page = (await client.get(base, headers=headers)).json()["data"]
    assert all(row["has_running_agents"] is False for row in page)
    ticket_routes._session_status_cache[worker.id] = "running"
    permissions.revoke(ALICE, worker.id)
    page = (await client.get(base, headers=headers)).json()["data"]
    assert next(row for row in page if row["id"] == active["id"])["has_running_agents"] is None
    assert next(row for row in page if row["id"] == active["id"])["agents"] == []
    permissions.grant(RESERVED_USER_PUBLIC, worker.id, LEVEL_EDIT)
    page = (await client.get(base, headers=headers)).json()["data"]
    assert next(row for row in page if row["id"] == active["id"])["has_running_agents"] is True
    # Several linked conversations on one agent/harness render one identity.
    duplicate = conversations.create_conversation(
        project_id=project["id"], agent_id=PROJECT_AGENT_ID, harness_override="codex"
    )
    permissions.grant(ALICE, duplicate.id, LEVEL_OWNER)
    assert (
        await client.post(
            f"{base}/{active['id']}/sessions", json={"session_id": duplicate.id}, headers=headers
        )
    ).status_code == 200
    detail = (await client.get(f"{base}/{active['id']}", headers=headers)).json()
    assert detail["agents"] == [identity] and detail["agents_has_more"] is False
    assert (await client.get(base, headers=_as_user(BOB))).status_code == 404


async def test_ticket_cards_show_a_renamed_role_and_a_new_session_on_the_next_read(
    multi_user_client, db_uri, monkeypatch
):
    """Role names are kept per project until a role changes, then read again."""
    client = multi_user_client
    headers = _as_user(ALICE)
    project = (await client.post("/v1/projects", json={"name": "Roles"}, headers=headers)).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": "Build it"}, headers=headers)).json()
    role = (
        await client.post(
            f"/v1/projects/{project['id']}/identities",
            json={"name": "Builder", "instructions": "Build what the ticket asks for."},
            headers=headers,
        )
    ).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)

    async def link_session(**fields):
        session = conversations.create_conversation(
            project_id=project["id"], agent_id=PROJECT_AGENT_ID, harness_override="codex", **fields
        )
        permissions.grant(ALICE, session.id, LEVEL_OWNER)
        linked = await client.post(
            f"{base}/{ticket['id']}/sessions", json={"session_id": session.id}, headers=headers
        )
        assert linked.status_code == 200

    async def card_agents():
        page = (await client.get(base, headers=headers)).json()["data"]
        return next(row for row in page if row["id"] == ticket["id"])["agents"]

    def kept_role_names():
        # What the cards' role names come from; failing here means they weren't kept.
        return project_status_cache.get_or_compute(
            project["id"], "roles", None, lambda: pytest.fail("role names weren't kept")
        )

    await link_session(labels={PROJECT_IDENTITY_LABEL_KEY: role["id"]})
    builder = {"agent_name": "project-agent", "harness": "codex", "persona": "Builder"}
    assert await card_agents() == [builder]
    assert kept_role_names()[role["id"]] == "Builder"
    assert await card_agents() == [builder]

    renamed = await client.patch(
        f"/v1/projects/{project['id']}/identities/{role['id']}",
        json={"name": "Shipper"},
        headers=headers,
    )
    assert renamed.status_code == 200, renamed.text
    shipper = {**builder, "persona": "Shipper"}
    assert await card_agents() == [shipper]
    assert kept_role_names()[role["id"]] == "Shipper"

    # A session linked since the last read shows on the next one.
    await link_session()
    unnamed = {**builder, "persona": None}
    assert sorted(await card_agents(), key=str) == sorted([shipper, unnamed], key=str)


async def test_viewers_share_one_card_activity_build_but_see_only_their_own_sessions(
    multi_user_client, db_uri, monkeypatch
):
    from omnigent.stores import project_ticket_store

    client = multi_user_client
    alice, bob = _as_user(ALICE), _as_user(BOB)
    project = (await client.post("/v1/projects", json={"name": "Shared"}, headers=alice)).json()
    await client.post(f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=alice)
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": "Linked"}, headers=alice)).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    worker, personal = (
        conversations.create_conversation(
            project_id=project["id"], agent_id=PROJECT_AGENT_ID, harness_override="codex"
        )
        for _ in range(2)
    )
    for session in (worker, personal):
        permissions.grant(ALICE, session.id, LEVEL_OWNER)
        assert (
            await client.post(
                f"{base}/{ticket['id']}/sessions", json={"session_id": session.id}, headers=alice
            )
        ).status_code == 200
    # The running one leaves the project as Alice's own chat: Bob has no access to it.
    conversations.set_conversation_project(personal.id, None)
    conversations.set_session_live_status(worker.id, "idle")
    conversations.set_session_live_status(personal.id, "running")
    monkeypatch.setattr(ticket_routes, "_session_status_cache", {})
    builds = []
    original_links = ProjectTicketStore.activity_sessions
    original_activity = SqlAlchemyConversationStore.get_session_activity
    write_during_build = False

    def capture_links(store, project_id, ticket_ids, *, user_id):
        if write_during_build:
            project_ticket_store._bump_ticket_version(
                project_ticket_store.current_workspace_id(), project_id
            )
        return original_links(store, project_id, ticket_ids, user_id=user_id)

    slow_build = False

    def capture_activity(store, session_ids):
        builds.append(sorted(session_ids))
        if slow_build:
            # custom-lint: disable-next=sleep-then-assert -- holds a build open for a second read
            time.sleep(0.3)
        return original_activity(store, session_ids)

    monkeypatch.setattr(ProjectTicketStore, "activity_sessions", capture_links)
    monkeypatch.setattr(SqlAlchemyConversationStore, "get_session_activity", capture_activity)

    async def card(headers):
        rows = (await client.get(base, headers=headers)).json()["data"]
        row = next(row for row in rows if row["id"] == ticket["id"])
        return row["has_running_agents"], row["agents"]

    identity = [{"agent_name": "project-agent", "harness": "codex", "persona": None}]
    with meter_checkouts() as building:
        assert await card(alice) == (True, identity)
    # A linked session the viewer can't open leaves its running state unknown.
    with meter_checkouts() as kept:
        assert await card(bob) == (None, identity)
    # One build for both viewers, over every linked session.
    assert builds == [sorted([worker.id, personal.id])]
    # One connection each for the page with the board's team, the shared card build, and
    # the viewer's session access with their unread marks. Sharing the project cleared the
    # kept team, so the first read rebuilt it on a fresh one.
    page, cards, viewer = (
        "omnigent.project_tickets.list_tickets",
        "omnigent.project_tickets.read_ticket_activity_sessions",
        "omnigent.permission_store.read_session_access",
    )
    assert building.names == [page, "omnigent.project_store.select_project_team", cards, viewer]
    assert kept.names == [page, viewer]
    # Losing access takes effect at once, without a new build.
    permissions.revoke(ALICE, personal.id)
    assert await card(alice) == (None, identity)
    assert len(builds) == 1
    # A ticket write starts a new build; one spanning a write isn't kept.
    await client.post(f"{base}/{ticket['id']}/comments", json={"text": "Progress."}, headers=alice)
    write_during_build = True
    assert await card(bob) == (None, identity)
    write_during_build = False
    assert await card(bob) == (None, identity)
    assert len(builds) == 3
    # Viewers whose lanes went stale together wait for one build.
    await client.post(f"{base}/{ticket['id']}/comments", json={"text": "More."}, headers=alice)
    slow_build = True
    assert await asyncio.gather(card(alice), card(bob)) == [(None, identity)] * 2
    assert len(builds) == 4
    with meter_checkouts() as refused:
        outsider = await client.get(base, headers=_as_user("carol@example.com"))
    assert (outsider.status_code, refused.checkouts) == (404, 1), refused.names


def test_card_activity_is_kept_for_its_version_and_a_few_seconds(monkeypatch):
    key = (0, uuid4().hex, ("ticket",))
    activity = ticket_routes._CardActivity({}, {}, {})
    ticket_routes._keep_card_activity(key, (3, 0), activity)
    assert ticket_routes._kept_card_activity(key, (3, 0)) is activity
    # A ticket write or a role change each make a new version.
    assert ticket_routes._kept_card_activity(key, (4, 0)) is None
    assert ticket_routes._kept_card_activity(key, (3, 1)) is None
    later = time.monotonic() + ticket_routes._CARD_ACTIVITY_TTL_S + 0.1
    monkeypatch.setattr(ticket_routes.time, "monotonic", lambda: later)
    assert ticket_routes._kept_card_activity(key, (3, 0)) is None


async def test_ticket_cards_resolve_each_agents_harness_once_not_per_card(
    multi_user_client, db_uri, monkeypatch
):
    """Cards on one agent bundle share one harness lookup, across reads; an override needs none.

    A lookup may load the agent's bundle from storage, so it runs with no connection held.
    """
    from omnigent.db import utils as db_utils

    client = multi_user_client
    headers = _as_user(ALICE)
    project = (await client.post("/v1/projects", json={"name": "Harness"}, headers=headers)).json()
    base = f"/v1/projects/{project['id']}/tickets"
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for index in range(4):
        ticket = (await client.post(base, json={"title": f"T{index}"}, headers=headers)).json()
        override = {"harness_override": "codex"} if index == 3 else {}
        session = conversations.create_conversation(
            project_id=project["id"], agent_id=PROJECT_AGENT_ID, **override
        )
        permissions.grant(ALICE, session.id, LEVEL_OWNER)
        linked = await client.post(
            f"{base}/{ticket['id']}/sessions", json={"session_id": session.id}, headers=headers
        )
        assert linked.status_code == 200
    resolve = ticket_routes._resolve_harness
    lookups = []
    connection_held = []

    def counted(row, **kwargs):
        lookups.append(row.agent_id)
        connection_held.append(db_utils._shared_read_sessions.get() is not None)
        return resolve(row, **kwargs)

    monkeypatch.setattr(ticket_routes, "_resolve_harness", counted)

    def rebuild_cards() -> None:
        # Shared card activity would otherwise answer from its own short-lived copy.
        ticket_routes._card_activity.clear()
        ticket_routes._card_harnesses.clear()

    rebuild_cards()
    first = (await client.get(base, headers=headers)).json()["data"]
    harnesses = sorted(row["agents"][0]["harness"] or "" for row in first)
    assert lookups == [PROJECT_AGENT_ID]
    assert connection_held == [False]
    ticket_routes._card_activity.clear()  # rebuild the cards, keeping the harness memo
    second = (await client.get(base, headers=headers)).json()["data"]
    assert sorted(row["agents"][0]["harness"] or "" for row in second) == harnesses
    assert lookups == [PROJECT_AGENT_ID]
    assert "codex" in harnesses

    # A bundle that fails to resolve is kept as failed briefly, not retried for every card.
    def failing(row, **_kwargs):
        lookups.append(row.agent_id)

    monkeypatch.setattr(ticket_routes, "_resolve_harness", failing)
    rebuild_cards()
    lookups.clear()
    for _ in range(2):
        ticket_routes._card_activity.clear()
        assert (await client.get(base, headers=headers)).status_code == 200
    assert lookups == [PROJECT_AGENT_ID]
    # Once that expires, it is tried again.
    monkeypatch.setattr(ticket_routes, "_CARD_HARNESS_FAILURE_TTL_S", 0.0)
    rebuild_cards()
    lookups.clear()
    assert (await client.get(base, headers=headers)).status_code == 200
    assert lookups == [PROJECT_AGENT_ID] * 3


async def test_board_cards_carry_a_stall_clock_and_who_is_working(
    project_client, db_uri, monkeypatch
):
    project = (await project_client.post("/v1/projects", json={"name": "Stalls"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Started"})).json()
    backlog = (await project_client.post(base, json={"title": "Not started"})).json()
    await project_client.patch(f"{base}/{ticket['id']}", json={"stage_id": "in_progress"})
    worker = SqlAlchemyConversationStore(db_uri).create_conversation(
        project_id=project["id"], agent_id=PROJECT_AGENT_ID
    )
    await project_client.post(f"{base}/{ticket['id']}/sessions", json={"session_id": worker.id})
    monkeypatch.setattr(ticket_routes, "_session_status_cache", {worker.id: "idle"})
    monkeypatch.setattr(ticket_routes, "_session_running_since", {worker.id: 1_700_000_000.0})

    def card(ticket_id):
        return next(row for row in page if row["id"] == ticket_id)

    page = (await project_client.get(base)).json()["data"]
    assert card(ticket["id"])["stall"]["after_s"] == 2 * 3600
    assert card(ticket["id"])["working"] is None
    # A ticket nobody has started isn't stalled; it's waiting its turn.
    assert card(backlog["id"])["stall"] is None
    assert card(ticket["id"])["wait"] is None
    # Approved work missing its sign-off waits on it instead of stalling.
    gated = {
        "labels": [{"key": "risk", "value": "migration"}, {"key": "approved", "value": "a" * 40}]
    }
    patched = await project_client.patch(f"{base}/{ticket['id']}", json=gated)
    assert patched.status_code == 200, patched.text
    page = (await project_client.get(base)).json()["data"]
    wait = card(ticket["id"])["wait"]
    assert {key: wait[key] for key in ("kind", "on", "after_s")} == {
        "kind": "sign_off",
        "on": ["risk-ok"],
        "after_s": 48 * 3600,
    }
    assert wait["since"] >= ticket["updated_at"]
    assert card(ticket["id"])["stall"] is None
    await project_client.patch(f"{base}/{ticket['id']}", json={"labels": []})
    ticket_routes._session_status_cache[worker.id] = "running"
    page = (await project_client.get(base)).json()["data"]
    assert card(ticket["id"])["stall"] is None
    assert card(ticket["id"])["working"] == {"name": "project-agent", "since": 1_700_000_000}


async def test_lifecycle_related_and_session_links_api(project_client, db_uri):
    project = (await project_client.post("/v1/projects", json={"name": "Lifecycle"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Feature"})).json()
    related = (await project_client.post(base, json={"title": "Related work"})).json()
    path, other_path = f"{base}/{ticket['id']}", f"{base}/{related['id']}"
    planned = await project_client.patch(
        path, json={"stage_id": "in_progress", "description": "## Approach\n\n- Acceptance"}
    )
    assert planned.status_code == 200 and planned.json()["description"].startswith("## Approach")
    assert (await project_client.patch(path, json={"stage_id": "review"})).status_code == 200
    review = await project_client.patch(
        path, json={"stage_id": "review", "comment": "Verify the demo"}
    )
    assert review.status_code == 200
    changed = await project_client.patch(
        path, json={"stage_id": "in_progress", "comment": "Adjust the layout"}
    )
    assert (
        changed.json()["description"] == "## Approach\n\n- Acceptance"
        and changed.json()["comment_count"] == 2
    )
    for source, target in ((path, related["id"]), (other_path, ticket["id"])):
        assert (
            await project_client.post(source + "/related", json={"related_ticket_id": target})
        ).status_code == 200
        assert (await project_client.get(source + "/related")).json()["data"][0]["id"] == target
    assert (
        await project_client.post(path + "/related", json={"related_ticket_id": ticket["id"]})
    ).status_code == 400
    foreign = (await project_client.post("/v1/projects", json={"name": "Elsewhere"})).json()
    foreign_ticket = (
        await project_client.post(f"/v1/projects/{foreign['id']}/tickets", json={"title": "Other"})
    ).json()
    assert (
        await project_client.post(
            path + "/related", json={"related_ticket_id": foreign_ticket["id"]}
        )
    ).status_code == 404
    session = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project["id"])
    assert (
        await project_client.post(path + "/sessions", json={"session_id": session.id})
    ).status_code == 200
    assert (await project_client.get(path + "/sessions")).json()["data"][0][
        "session_id"
    ] == session.id
    SqlAlchemyConversationStore(db_uri).update_conversation(session.id, archived=True)
    assert (
        await project_client.post(path + "/sessions", json={"session_id": session.id})
    ).status_code == 200
    assert (
        await project_client.post(
            path + "/sessions", json={"session_id": session.id, "action": "remove"}
        )
    ).status_code == 200
    assert (
        await project_client.post(
            other_path + "/related", json={"related_ticket_id": ticket["id"], "action": "remove"}
        )
    ).status_code == 200
    assert (await project_client.get(path + "/related")).json()["data"] == []
    assert len((await project_client.get(other_path + "/events")).json()["data"]) == 3


async def test_related_and_session_links_respect_user_and_project_permissions(
    multi_user_client, db_uri
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Private"}, headers=_as_user(ALICE))
    ).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": "Owned"}, headers=_as_user(ALICE))).json()
    related = (await client.post(base, json={"title": "Peer"}, headers=_as_user(ALICE))).json()
    path = f"{base}/{ticket['id']}"
    assert (
        await client.post(
            path + "/related", json={"related_ticket_id": related["id"]}, headers=_as_user(BOB)
        )
    ).status_code == 404
    assert (await client.get(path + "/related", headers=_as_user(BOB))).status_code == 404
    store = SqlAlchemyConversationStore(db_uri)
    foreign = store.create_conversation(project_id=project["id"])
    SqlAlchemyPermissionStore(db_uri).grant(BOB, foreign.id, LEVEL_OWNER)
    response = await client.post(
        path + "/sessions", json={"session_id": foreign.id}, headers=_as_user(ALICE)
    )
    assert response.status_code in (403, 404)
    outside = store.create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, outside.id, LEVEL_OWNER)
    assert (
        await client.post(
            path + "/sessions", json={"session_id": outside.id}, headers=_as_user(ALICE)
        )
    ).status_code == 400
    assert (await client.get(path + "/sessions", headers=_as_user(ALICE))).json()["data"] == []


async def test_notification_enqueue_survives_crash_without_duplicate_message(
    project_client, project_app, db_uri, monkeypatch
):
    project = (await project_client.post("/v1/projects", json={"name": "Outbox"})).json()
    session_id = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(session_id, uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Durable update"})).json()
    mark = service.tickets.mark_notified_many

    def crash(*args):
        raise RuntimeError("crash after durable enqueue")

    monkeypatch.setattr(service.tickets, "mark_notified_many", crash)
    await service.flush_page(project_app)
    queued = store.list_pending_inputs(session_id)
    assert len(queued) == 1
    assert "Durable update" in queued[0].data.content[0]["text"]
    assert service.tickets.pending_notifications()
    monkeypatch.setattr(service.tickets, "mark_notified_many", mark)
    restarted = ProjectTicketNotifications(service.tickets, service.projects, service.inputs)
    await restarted.flush_page(project_app)
    assert len(store.list_pending_inputs(session_id)) == 1
    assert service.tickets.pending_notifications() == []
    await project_client.post(
        f"{base}/{ticket['id']}/comments",
        json={"text": "Own update"},
        headers={ORCHESTRATION_SOURCE_HEADER: session_id},
    )
    assert service.tickets.pending_notifications() == []


async def _review_digest_project(project_client, store) -> SimpleNamespace:
    """A project with a 12-minute role digest, a Reviewer and a Builder linked to a ticket."""
    created = (await project_client.post("/v1/projects", json={"name": "Digest"})).json()
    project_path = f"/v1/projects/{created['id']}"
    setting = {"role_wake_digest": {"minutes": 12}}
    assert (await project_client.patch(project_path, json={"config": setting})).status_code == 200
    roles = f"{project_path}/identities"
    reviewer = (
        await project_client.post(roles, json={"name": "Reviewer", "instructions": "r"})
    ).json()["active_session_id"]
    builder = (
        await project_client.post(roles, json={"name": "Builder", "instructions": "b"})
    ).json()["active_session_id"]
    for session_id in (reviewer, builder):
        store.set_host_id(session_id, uuid4().hex, "/tmp/project")
    as_builder = {ORCHESTRATION_SOURCE_HEADER: builder}
    tickets = f"{project_path}/tickets"
    stages = (await project_client.get(f"{tickets}/stages")).json()["stages"]
    review = {"id": "code_review", "name": "Code review"}
    staged = {"stages": [*stages[:2], review, *stages[2:]]}
    assert (await project_client.put(f"{tickets}/stages", json=staged)).status_code == 200
    ticket = (await project_client.post(tickets, json={"title": "Fix it"})).json()
    path = f"{tickets}/{ticket['id']}"
    await project_client.post(f"{path}/sessions", json={"session_id": builder}, headers=as_builder)
    return SimpleNamespace(
        project_path=project_path,
        path=path,
        reviewer=reviewer,
        as_builder=as_builder,
        roles=roles,
    )


async def _hold_three_review_turns(project_client, digest) -> None:
    """Enter Review and post two notes; each becomes a held turn for the Reviewer."""
    moved = await project_client.patch(
        digest.path,
        json={"stage_id": "code_review", "comment": f"At {'a' * 40}"},
        headers=digest.as_builder,
    )
    assert moved.status_code == 200, moved.text
    for note in ("Note one", "Note two"):
        await project_client.post(
            f"{digest.path}/comments", json={"text": note}, headers=digest.as_builder
        )
    await asyncio.gather(*ticket_routes._mention_tasks)


async def test_a_roles_routine_review_turns_wait_for_one_digest_and_a_person_takes_them_along(
    project_client, project_app, db_uri, monkeypatch
):
    """With the setting on, Review traffic waits; a person's mention goes at once."""
    clock = [time.time()]
    monkeypatch.setattr(notifications_module, "time", SimpleNamespace(time=lambda: clock[0]))
    store = SqlAlchemyConversationStore(db_uri)
    service = project_app.state.project_ticket_notifications
    digest_project = await _review_digest_project(project_client, store)
    project_path, path = digest_project.project_path, digest_project.path
    reviewer, as_builder = digest_project.reviewer, digest_project.as_builder

    def reviewer_turns() -> list[str]:
        return [item.data.content[0]["text"] for item in store.list_pending_inputs(reviewer)]

    before = len(reviewer_turns())
    await _hold_three_review_turns(project_client, digest_project)
    await service.flush_page(project_app)
    assert len(reviewer_turns()) == before

    clock[0] += 12 * 60
    await service.flush_page(project_app)
    [digest] = reviewer_turns()[before:]
    assert "3 routine updates" in digest and "--- 3 of 3 ---" in digest
    assert digest.index("a" * 40) < digest.index("Note one") < digest.index("Note two")

    # A person's mention wakes the role at once and takes the held turn with it.
    await project_client.post(f"{path}/comments", json={"text": "Note three"}, headers=as_builder)
    await asyncio.gather(*ticket_routes._mention_tasks)
    assert len(reviewer_turns()) == before + 1
    await project_client.post(f"{path}/comments", json={"text": "@Reviewer please look now"})
    await asyncio.gather(*ticket_routes._mention_tasks)
    # The held turn goes first, ahead of the turn that may refer to it.
    held, person = reviewer_turns()[before + 1 :]
    assert "Note three" in held and "please look now" in person

    # With the setting off, Review traffic goes at once again.
    assert (await project_client.patch(project_path, json={"config": {}})).status_code == 200
    await project_client.post(f"{path}/comments", json={"text": "Note four"}, headers=as_builder)
    await asyncio.gather(*ticket_routes._mention_tasks)
    assert "Note four" in reviewer_turns()[-1]


async def test_held_turns_for_a_lost_role_session_wait_for_its_restored_one(
    project_client, project_app, db_uri, monkeypatch
):
    """An archived role session is restored, and held turns retry until it can take them."""
    clock = [time.time()]
    monkeypatch.setattr(notifications_module, "time", SimpleNamespace(time=lambda: clock[0]))
    store = SqlAlchemyConversationStore(db_uri)
    service = project_app.state.project_ticket_notifications
    digest_project = await _review_digest_project(project_client, store)
    await _hold_three_review_turns(project_client, digest_project)
    store.update_conversation(digest_project.reviewer, archived=True)

    clock[0] += 12 * 60
    await service.flush_page(project_app)
    roles = (await project_client.get(digest_project.roles)).json()["data"]
    restored = next(role for role in roles if role["name"] == "Reviewer")["active_session_id"]
    assert restored != digest_project.reviewer
    assert service.tickets.held_role_wakes(digest_project.reviewer)

    store.set_host_id(restored, uuid4().hex, "/tmp/project")
    clock[0] += notifications_module.HELD_RETRY_SECONDS
    await service.flush_page(project_app)
    [digest] = [item.data.content[0]["text"] for item in store.list_pending_inputs(restored)][-1:]
    assert "3 routine updates" in digest and "Note two" in digest
    assert service.tickets.held_role_wakes(digest_project.reviewer) == []


def test_a_failing_project_backs_off_exponentially_with_jitter():
    """5 s doubling to a 5 min ceiling, each shortened by at most a fifth."""

    class TopOfRange(random.Random):
        def uniform(self, a: float, b: float) -> float:
            return b

    exact = ProjectTicketNotifications(None, None, None, rng=TopOfRange())  # type: ignore[arg-type]
    assert [exact.retry_delay(n) for n in range(1, 10)] == [5, 10, 20, 40, 80, 160, 300, 300, 300]
    jittered = ProjectTicketNotifications(None, None, None, rng=random.Random(7))  # type: ignore[arg-type]
    for failures in range(1, 10):
        ceiling = exact.retry_delay(failures)
        assert 0.8 * ceiling <= jittered.retry_delay(failures) <= ceiling


async def _project_with_comment(client, name: str) -> tuple[dict, dict]:
    project = (await client.post("/v1/projects", json={"name": name})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": f"{name} task"})).json()
    await client.post(f"{base}/{ticket['id']}/comments", json={"text": "Please look"})
    return project, ticket


def _tracked(service, monkeypatch) -> tuple[list[float], list[str]]:
    """A clock the notifier reads, and the projects each flush tries to deliver."""
    clock, attempts = [time.time()], []
    monkeypatch.setattr(notifications_module, "time", SimpleNamespace(time=lambda: clock[0]))
    deliver = service._deliver_project

    async def counted(app, project_id, *, digest_due):
        attempts.append(project_id)
        return await deliver(app, project_id, digest_due=digest_due)

    monkeypatch.setattr(service, "_deliver_project", counted)
    return clock, attempts


async def test_undeliverable_updates_back_off_and_are_given_up_while_others_arrive(
    project_client, project_app, db_uri, monkeypatch, caplog
):
    """A Lead that can't take a turn backs off and is given up loudly after the cap; a
    healthy project in the same sweep is delivered at once."""
    store = SqlAlchemyConversationStore(db_uri)
    stuck, stuck_ticket = await _project_with_comment(project_client, "Stuck")
    healthy, _ = await _project_with_comment(project_client, "Healthy")
    store.set_host_id(healthy["main_session_id"], uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    service._random = random.Random(3)
    clock, attempts = _tracked(service, monkeypatch)

    def pending(project: dict) -> list[dict]:
        return [
            event
            for event in service.tickets.pending_notifications()
            if event["project_id"] == project["id"]
        ]

    await service.flush_page(project_app)
    assert sorted(attempts) == sorted([stuck["id"], healthy["id"]])
    assert pending(healthy) == [] and pending(stuck)
    # Backing off: not retried at once, retried after the first delay, then later still.
    await service.flush_page(project_app)
    assert attempts.count(stuck["id"]) == 1
    for advance, tries in ((5.1, 2), (5.1, 2), (5.1, 3)):
        clock[0] += advance
        await service.flush_page(project_app)
        assert attempts.count(stuck["id"]) == tries, advance

    service.give_up_seconds = 60
    clock[0] += 120
    with caplog.at_level(logging.WARNING, logger=notifications_module.__name__):
        await service.flush_page(project_app)
    assert pending(stuck) == []
    [warning] = [r for r in caplog.records if "Gave up on" in r.getMessage()]
    assert stuck["id"] in warning.getMessage() and stuck_ticket["id"] in warning.getMessage()
    events = service.tickets.events(stuck["id"], stuck_ticket["id"], user_id=None)["data"]
    assert not any(event["notification_pending"] for event in events)


async def test_an_archived_lead_backs_off_until_heal_replaces_it(
    project_client, project_app, db_uri, monkeypatch
):
    """A router that's gone is retried, not given up: heal installs a new Lead under a new
    session, and the next try reaches it."""
    store = SqlAlchemyConversationStore(db_uri)
    project, _ = await _project_with_comment(project_client, "Healing")
    store.update_conversation(project["main_session_id"], archived=True)
    service = project_app.state.project_ticket_notifications
    clock, attempts = _tracked(service, monkeypatch)

    await service.flush_page(project_app)
    await service.flush_page(project_app)
    assert attempts == [project["id"]]
    assert service.tickets.pending_notifications()

    replacement = store.create_conversation(project_id=project["id"])
    store.set_host_id(replacement.id, uuid4().hex, "/tmp/project")
    service.projects.set_main_session(
        project["id"],
        replacement.id,
        user_id=None,
        expected_main_session_id=project["main_session_id"],
    )
    clock[0] += 5.1
    await service.flush_page(project_app)
    assert attempts == [project["id"], project["id"]]
    assert service.tickets.pending_notifications() == []
    assert len(store.list_pending_inputs(replacement.id)) == 1


async def test_a_replaced_lead_gets_the_updates_without_waiting_out_the_backoff(
    project_client, project_app, db_uri, monkeypatch
):
    """Backing off from a Lead that's gone, a new Lead gets the updates at the next router
    check, well before the backoff ends; between checks the router isn't looked up."""
    store = SqlAlchemyConversationStore(db_uri)
    project, _ = await _project_with_comment(project_client, "Replaced")
    store.update_conversation(project["main_session_id"], archived=True)
    service = project_app.state.project_ticket_notifications
    clock, attempts = _tracked(service, monkeypatch)
    monkeypatch.setattr(service, "retry_delay", lambda _failures: 300.0)
    await service.flush_page(project_app)
    await service.flush_page(project_app)
    assert attempts == [project["id"]]

    replacement = store.create_conversation(project_id=project["id"])
    store.set_host_id(replacement.id, uuid4().hex, "/tmp/project")
    service.projects.set_main_session(
        project["id"],
        replacement.id,
        user_id=None,
        expected_main_session_id=project["main_session_id"],
    )
    lookups = []
    original_get = service.projects.get
    monkeypatch.setattr(
        service.projects, "get", lambda *a, **k: lookups.append(a) or original_get(*a, **k)
    )
    clock[0] += 10
    await service.flush_page(project_app)
    assert (attempts, lookups) == ([project["id"]], [])
    clock[0] += 21
    await service.flush_page(project_app)
    assert attempts == [project["id"], project["id"]]
    assert service.tickets.pending_notifications() == []
    assert len(store.list_pending_inputs(replacement.id)) == 1


async def test_updates_wait_on_the_board_while_the_lead_has_one_unsent(
    project_client, project_app, db_uri
):
    """A second batch isn't queued behind an unsent one: once that goes out, the next
    flush sends everything since in one turn."""
    store = SqlAlchemyConversationStore(db_uri)
    project, ticket = await _project_with_comment(project_client, "Held")
    lead = project["main_session_id"]
    store.set_host_id(lead, uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    await service.flush_page(project_app, force_digest=True)
    assert len(store.list_pending_inputs(lead)) == 1
    base = f"/v1/projects/{project['id']}/tickets/{ticket['id']}/comments"
    for text in ("First follow-up", "Second follow-up"):
        await project_client.post(base, json={"text": text})
        await service.flush_page(project_app, force_digest=True)
    assert len(store.list_pending_inputs(lead)) == 1
    assert len(service.tickets.pending_notifications()) == 2

    _router_takes_its_updates(store, lead)
    await service.flush_page(project_app, force_digest=True)
    turns = store.list_pending_inputs(lead)
    assert len(turns) == 2
    text = turns[-1].data.content[0]["text"]
    assert "First follow-up" in text and "Second follow-up" in text
    assert service.tickets.pending_notifications() == []


def _router_takes_its_updates(store: SqlAlchemyConversationStore, session_id: str) -> None:
    """Mark the session's queued ticket updates sent, as a running router's would be."""
    for item in store.list_pending_inputs(session_id):
        if item.status == "in_progress":
            store.transition_pending_input(
                session_id, item.id, expected="in_progress", status="incomplete"
            )


async def test_a_persons_burst_of_ticket_edits_reaches_the_lead_in_one_turn(
    project_client, project_app, db_uri
):
    """A person's first edit wakes the Lead at once, the rest of a burst arrives together,
    and an ask in the burst still wakes the Lead at once."""
    project = (await project_client.post("/v1/projects", json={"name": "Bulk"})).json()
    lead = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(lead, uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    service.digest_seconds = 3600
    service.person_edit_seconds = 3600
    base = f"/v1/projects/{project['id']}/tickets"

    def turns() -> list[str]:
        return [item.data.content[0]["text"] for item in store.list_pending_inputs(lead)]

    await project_client.post(base, json={"title": "First of the batch"})
    await service.flush_page(project_app)
    assert len(turns()) == 1 and "First of the batch" in turns()[0]

    # Creating and finishing many more tickets wakes nobody while the burst lasts.
    for number in range(5):
        created = (await project_client.post(base, json={"title": f"Bulk {number}"})).json()
        await project_client.patch(f"{base}/{created['id']}", json={"stage_id": "done"})
        await service.flush_page(project_app)
    assert len(turns()) == 1

    # An ask is not routine: it wakes the Lead now, carrying the held edits with it.
    await project_client.patch(
        f"{base}/{created['id']}", json={"labels": [{"key": "needs-human", "value": "Ship?"}]}
    )
    _router_takes_its_updates(store, lead)
    await service.flush_page(project_app)
    assert len(turns()) == 2
    assert all(f"Bulk {number}" in turns()[1] for number in range(5))
    assert service.tickets.pending_notifications() == []

    # The next quiet window delivers what arrived since, in one turn.
    for number in range(3):
        await project_client.post(base, json={"title": f"Late {number}"})
    await service.flush_page(project_app)
    assert len(turns()) == 2
    service.person_edit_seconds = 0
    _router_takes_its_updates(store, lead)
    await service.flush_page(project_app)
    assert len(turns()) == 3
    assert all(f"Late {number}" in turns()[2] for number in range(3))


async def test_worker_notes_wait_for_digest_until_an_urgent_event_flushes_them(
    project_client, project_app, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "Quiet"})).json()
    session_id = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(session_id, uuid4().hex, "/tmp/project")
    worker = store.create_conversation(project_id=project["id"]).id
    service = project_app.state.project_ticket_notifications
    service.digest_seconds = 3600
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Background work"})).json()
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(session_id)) == 1
    owner = (await project_client.get(f"{base}/{ticket['id']}/events")).json()["data"][0]
    tickets = service.tickets
    actor = TicketActor(user_id=owner["user_id"], session_id=worker)
    tickets.create(project["id"], CreateTicket(title="Worker-made ticket"), actor)
    for index in range(3):
        tickets.comment(
            project["id"],
            ticket["id"],
            CommentOnTicket(
                text=f"Worker note {index}",
                outputs=[{"type": "link", "url": f"https://example.com/{index}"}],
            ),
            actor,
        )
    tickets.update(project["id"], ticket["id"], UpdateTicket(description="Edited"), actor)
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(session_id)) == 1

    _router_takes_its_updates(store, session_id)
    await service.flush_page(project_app, force_digest=True)
    digest = store.list_pending_inputs(session_id)[-1].data.content[0]["text"]
    assert digest.startswith("Ticket update digest")
    assert "Digest of 8 background updates" in digest
    assert f'- {ticket["id"]} "Background work": agent note ×3, output ×3, edited description' in (
        digest
    )
    assert '"Worker-made ticket": created' in digest
    assert digest.count(ticket["id"]) == 1 and "https://example.com/2" in digest
    assert tickets.pending_notifications() == []

    tickets.comment(project["id"], ticket["id"], CommentOnTicket(text="Later note"), actor)
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Which option?"),
        actor,
    )
    _router_takes_its_updates(store, session_id)
    await service.flush_page(project_app)
    urgent = store.list_pending_inputs(session_id)[-1].data.content[0]["text"]
    assert urgent.startswith("Automatic ticket update")
    assert "Which option?" in urgent and "Later note" in urgent
    assert tickets.pending_notifications() == []


async def test_the_role_digest_setting_stretches_the_leads_digest_when_it_names_the_lead(
    project_client, project_app, db_uri, monkeypatch
):
    clock = [time.time()]
    monkeypatch.setattr(notifications_module, "time", SimpleNamespace(time=lambda: clock[0]))
    project = (await project_client.post("/v1/projects", json={"name": "Slow Lead"})).json()
    setting = {"role_wake_digest": {"minutes": 12, "lead": True}}
    patched = await project_client.patch(f"/v1/projects/{project['id']}", json={"config": setting})
    assert patched.status_code == 200
    lead = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(lead, uuid4().hex, "/tmp/project")
    worker = store.create_conversation(project_id=project["id"]).id
    service = project_app.state.project_ticket_notifications
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Background work"})).json()
    await service.flush_page(project_app)
    turns = len(store.list_pending_inputs(lead))
    owner = (await project_client.get(f"{base}/{ticket['id']}/events")).json()["data"][0]
    actor = TicketActor(user_id=owner["user_id"], session_id=worker)
    service.tickets.comment(project["id"], ticket["id"], CommentOnTicket(text="Late note"), actor)
    _router_takes_its_updates(store, lead)
    clock[0] += service.digest_seconds + 1
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(lead)) == turns
    clock[0] += 12 * 60
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(lead)) == turns + 1
    assert "Late note" in store.list_pending_inputs(lead)[-1].data.content[0]["text"]


async def test_person_comments_go_to_the_tickets_worker_and_fall_back_to_the_orchestrator(
    project_client, project_app, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "Worker replies"})).json()
    orchestrator = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(orchestrator, uuid4().hex, "/tmp/project")
    worker = store.create_conversation(project_id=project["id"]).id
    store.set_host_id(worker, uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    service.digest_seconds = 3600
    service.worker_reply_seconds = 3600
    tickets = service.tickets
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Owner asks"})).json()
    path = f"{base}/{ticket['id']}"
    await service.flush_page(project_app)
    owner = (await project_client.get(f"{path}/events")).json()["data"][0]["user_id"]
    actor = TicketActor(user_id=owner, session_id=worker)
    tickets.link_session(project["id"], ticket["id"], worker, "attach", actor)
    orchestrator_turns = len(store.list_pending_inputs(orchestrator))

    await project_client.post(f"{path}/comments", json={"text": "Can you also cover B?"})
    await service.flush_page(project_app)
    [handed] = store.list_pending_inputs(worker)
    assert "Can you also cover B?" in handed.data.content[0]["text"]
    # A person's words must fail visibly, not expire like an orchestrator digest.
    assert handed.data.startup_options.automatic is None
    assert len(store.list_pending_inputs(orchestrator)) == orchestrator_turns
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(worker)) == 1

    tickets.comment(project["id"], ticket["id"], CommentOnTicket(text="Yes, B is next."), actor)
    events = (await project_client.get(f"{path}/events")).json()["data"]
    assert events[-1]["payload"]["audience"] == "human"
    _router_takes_its_updates(store, orchestrator)
    await service.flush_page(project_app, force_digest=True)
    digest_input = store.list_pending_inputs(orchestrator)[-1]
    assert digest_input.data.startup_options.automatic == "ticket_update"
    digest = digest_input.data.content[0]["text"]
    assert digest.startswith("Ticket update digest")
    assert "person's comment, answered by its worker, agent note" in digest

    service.worker_reply_seconds = 0
    await project_client.post(f"{path}/comments", json={"text": "Any update?"})
    await service.flush_page(project_app)
    assert len(store.list_pending_inputs(worker)) == 2
    _router_takes_its_updates(store, orchestrator)
    await service.flush_page(project_app)
    escalated = store.list_pending_inputs(orchestrator)[-1].data.content[0]["text"]
    assert "Any update?" in escalated and "No worker linked to this ticket replied" in escalated

    store.update_conversation(worker, archived=True)
    await project_client.post(f"{path}/comments", json={"text": "Anyone there?"})
    _router_takes_its_updates(store, orchestrator)
    await service.flush_page(project_app)
    fallback = store.list_pending_inputs(orchestrator)[-1].data.content[0]["text"]
    assert fallback.startswith("Automatic ticket update") and "Anyone there?" in fallback
    assert tickets.pending_notifications() == []


async def test_a_person_comment_wakes_one_agent_not_every_linked_session(
    project_client, project_app, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "One voice"})).json()
    lead = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    first, second = (store.create_conversation(project_id=project["id"]).id for _ in range(2))
    for session_id in (lead, first, second):
        store.set_host_id(session_id, uuid4().hex, "/tmp/project")
    service = project_app.state.project_ticket_notifications
    service.digest_seconds = service.worker_reply_seconds = 3600
    tickets = service.tickets
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Who answers"})).json()
    path = f"{base}/{ticket['id']}"
    await service.flush_page(project_app)
    owner = (await project_client.get(f"{path}/events")).json()["data"][0]["user_id"]
    as_first = TicketActor(user_id=owner, session_id=first)
    as_second = TicketActor(user_id=owner, session_id=second)
    tickets.link_session(project["id"], ticket["id"], first, "attach", as_first)
    tickets.link_session(project["id"], ticket["id"], second, "attach", as_second)

    def heard(text: str, session_id: str) -> bool:
        return any(
            text in part.get("text", "")
            for pending in store.list_pending_inputs(session_id)
            for part in pending.data.content
        )

    async def person_says(text: str) -> set[str]:
        await project_client.post(f"{path}/comments", json={"text": text})
        _router_takes_its_updates(store, lead)
        await service.flush_page(project_app)
        await asyncio.gather(*ticket_routes._mention_tasks)
        return {s for s in (lead, first, second) if heard(text, s)}

    # Nobody has spoken yet: one linked worker answers alone.
    [alone] = await person_says("Status?")
    assert alone in (first, second)
    # A reply to the older worker's comment goes back to it.
    tickets.comment(project["id"], ticket["id"], CommentOnTicket(text="Tried A"), as_first)
    assert await person_says("Why A?") == {first}
    # An open needs-human ask is answered to the session that raised it.
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=[{"key": "needs-human"}], comment="Ship B or C?"),
        as_second,
    )
    tickets.comment(project["id"], ticket["id"], CommentOnTicket(text="Still on A"), as_first)
    assert await person_says("Ship C.") == {second}
    tickets.update(project["id"], ticket["id"], UpdateTicket(labels=[]), as_second)
    # Answering the Lead's own comment goes to the Lead, not the workers.
    await project_client.post(
        f"{path}/comments",
        json={"text": "Paused this until Friday."},
        headers={ORCHESTRATION_SOURCE_HEADER: lead},
    )
    _router_takes_its_updates(store, lead)
    await service.flush_page(project_app, force_digest=True)
    assert await person_says("Why Friday?") == {lead}
    # An @mention goes only to the named identity, even when workers are linked.
    pm = (
        await project_client.post(
            f"/v1/projects/{project['id']}/identities", json={"name": "PM", "instructions": "x"}
        )
    ).json()["active_session_id"]
    assert await person_says("@PM can you scope C?") == set()
    assert heard("@PM can you scope C?", pm) and heard("A person addressed you", pm)


async def test_final_update_must_read_as_written_for_a_person(project_client):
    project = (await project_client.post("/v1/projects", json={"name": "Finals"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    stages = (await project_client.get(base + "/stages")).json()["stages"]
    done = next(stage["id"] for stage in stages if stage["is_complete"])
    ticket = (await project_client.post(base, json={"title": "Ship it"})).json()
    terse = await project_client.patch(
        f"{base}/{ticket['id']}",
        json={"stage_id": done, "comment": "Done: `c4e5b2546` landed, tests 4/4.", "final": True},
    )
    assert terse.status_code == 400 and "plain-language" in terse.text
    ids = " ".join(uuid4().hex for _ in range(12))
    dump = await project_client.patch(
        f"{base}/{ticket['id']}",
        json={"stage_id": done, "comment": f"Landed {ids} in `src/a.py`.", "final": True},
    )
    assert dump.status_code == 400 and "mostly IDs" in dump.text
    plain = (
        "The board now sends your comments straight to the agent working on the ticket, and "
        "it answers you there. The orchestrator only steps in when nobody replies within ten "
        "minutes. Caveat: replies sent as chat messages don't count yet. Evidence is in the "
        "live check attached to this ticket."
    )
    accepted = await project_client.patch(
        f"{base}/{ticket['id']}", json={"stage_id": done, "comment": plain, "final": True}
    )
    assert accepted.status_code == 200, accepted.text
    assert (await project_client.get(f"{base}/{ticket['id']}")).json()["final_update"]["text"] == (
        plain
    )


@pytest.mark.parametrize("external_host", [False, True])
async def test_notifications_drain_through_normal_dispatch_after_reconnect(
    project_client, project_app, db_uri, monkeypatch, external_host
):
    project = (await project_client.post("/v1/projects", json={"name": "Reconnect"})).json()
    session_id = project["main_session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    host_id, runner_id = uuid4().hex, uuid4().hex
    if external_host:
        store.set_host_id(session_id, host_id, "/work/board")
    store.set_runner_id(session_id, runner_id)
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Persisted task"})).json()
    await project_client.post(f"{base}/{ticket['id']}/comments", json={"text": "First update"})
    service = project_app.state.project_ticket_notifications
    await service.flush_page(project_app)
    # Both urgent events arrive as one batched turn.
    assert len(store.list_pending_inputs(session_id)) == 1
    assert len(service.tickets.pending_notifications()) == (0 if external_host else 2)

    forwarded = []
    runner = _stub_runner(monkeypatch, forwarded)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    inputs = project_app.state.startup_inputs
    finish = inputs._finish
    late_update = False

    async def finish_with_update(current_session_id):
        nonlocal late_update
        await finish(current_session_id)
        if not late_update:
            late_update = True
            response = await project_client.post(
                f"{base}/{ticket['id']}/comments", json={"text": "Arrived while draining"}
            )
            assert response.status_code == 201
            await service.flush_page(project_app)

    monkeypatch.setattr(inputs, "_finish", finish_with_update)

    async def echo_native_receipts():
        # The Lead runs a native CLI: the runner confirms each delivered turn by echoing
        # it from the CLI's transcript, which frees the next queued input.
        echoed = 0
        while True:
            turns = [event for event in forwarded if event.get("type") == "message"]
            for turn in turns[echoed:]:
                text = "".join(
                    part.get("text", "")
                    for part in turn["content"]
                    if part.get("type") == "input_text"
                )
                await _simulate_transcript_forwarder_echo(project_client, session_id, text)
                echoed += 1
            await asyncio.sleep(0.05)

    register_test_runner(project_app, runner_id)
    try:
        if external_host:
            project_app.state.host_registry.register(
                host_id,
                AsyncMock(),
                HostHelloFrame(version="test", frame_protocol_version=1, name="Ticket host"),
                owner=None,
                registered_with_managed_token=False,
            )
            inputs.host_changed(project_app, host_id)
        else:
            # The first flush found nothing to drain it, so the project is backing off;
            # a forced flush stands in for the next try once the backoff expires.
            await service.flush_page(project_app, force_digest=True)
        echoes = asyncio.create_task(echo_native_receipts())
        try:
            await poll_until_async(
                lambda: (
                    late_update
                    and sum(event.get("type") == "message" for event in forwarded) >= 2
                    and not store.list_pending_inputs(session_id)
                ),
                timeout_s=5,
            )
        finally:
            echoes.cancel()
        turns = [event for event in forwarded if event.get("type") == "message"]
        assert len(turns) == 2
        # A native delivery names its saved input by `stable_id`.
        assert len({turn["stable_id"] for turn in turns}) == 2
        assert "Persisted task" in json.dumps(turns[0])
        assert "First update" in json.dumps(turns[0])
        assert "Arrived while draining" in json.dumps(turns[1])
        assert service.tickets.pending_notifications() == []
    finally:
        await inputs.shutdown()
        await runner.aclose()


async def test_delete_tickets_flag_is_owner_only_and_limited_to_throwaway_projects(
    project_client,
):
    async def project_with_ticket(name):
        project = (await project_client.post("/v1/projects", json={"name": name})).json()
        created = await project_client.post(
            f"/v1/projects/{project['id']}/tickets", json={"title": "Probe"}
        )
        assert created.status_code == 201, created.text
        return f"/v1/projects/{project['id']}"

    kept = await project_with_ticket("Real work")
    refused = await project_client.delete(kept, params={"delete_tickets": "true"})
    assert refused.status_code == 409
    assert "throwaway" in refused.text
    assert (await project_client.get(kept)).status_code == 200

    throwaway = await project_with_ticket("zz-probe (throwaway)")
    assert (await project_client.delete(throwaway)).status_code == 409
    agent = await project_client.delete(
        throwaway,
        params={"delete_tickets": "true"},
        headers={ORCHESTRATION_SOURCE_HEADER: uuid4().hex},
    )
    assert agent.status_code in (403, 404)
    assert (await project_client.get(throwaway)).status_code == 200
    deleted = await project_client.delete(throwaway, params={"delete_tickets": "true"})
    assert deleted.status_code == 200, deleted.text
    assert (await project_client.get(throwaway)).status_code == 404


async def test_shared_member_requests_are_attributed_and_approval_stays_the_owners(
    multi_user_client,
):
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Shared"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code == 200, shared.text
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": "From Bob"}, headers=_as_user(BOB))).json()
    assert ticket["requested_by"] == BOB
    sha = "b" * 40
    for key in ("approved", "risk-ok", "owner-ok"):
        refused = await client.patch(
            f"{base}/{ticket['id']}",
            json={"labels": [{"key": key, "value": sha}]},
            headers=_as_user(BOB),
        )
        assert refused.status_code == 403, refused.text
    owner = await client.patch(
        f"{base}/{ticket['id']}",
        json={"labels": [{"key": "owner-ok", "value": sha}]},
        headers=_as_user(ALICE),
    )
    assert owner.status_code == 200, owner.text
    path = f"{base}/{ticket['id']}"
    for labels in ([{"key": "kind", "value": "fix"}], [{"key": "product-ok", "value": "yes"}]):
        member = await client.patch(path, json={"labels": labels}, headers=_as_user(BOB))
        assert member.status_code == 403, member.text
    kinded = await client.patch(
        path, json={"labels": [{"key": "kind", "value": "feature"}]}, headers=_as_user(ALICE)
    )
    assert kinded.status_code == 200, kinded.text
    bad_kind = await client.patch(
        path, json={"labels": [{"key": "kind", "value": "chore"}]}, headers=_as_user(ALICE)
    )
    assert bad_kind.status_code == 400, bad_kind.text
    configured = await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(BOB),
    )
    assert configured.status_code == 403, configured.text
    configured = await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [BOB]}},
        headers=_as_user(ALICE),
    )
    assert configured.status_code == 200, configured.text
    approved_by_bob = await client.patch(
        path,
        json={
            "labels": [{"key": "kind", "value": "feature"}, {"key": "product-ok", "value": "yes"}]
        },
        headers=_as_user(BOB),
    )
    assert approved_by_bob.status_code == 200, approved_by_bob.text

    url = "https://github.com/example-org/example-repo/pull/42"
    record = {
        "number": 42,
        "html_url": url,
        "title": "Fix the widget",
        "user": {"login": "octocat"},
        "base": {"ref": "main"},
        "head": {"ref": "widget", "sha": "a" * 40},
    }
    imported = await client.post(
        f"{base}/import-pr", json={"url": url, "record": record}, headers=_as_user(BOB)
    )
    assert imported.status_code == 201, imported.text
    assert imported.json()["requested_by"] == "github:octocat" and imported.json()["imported"]
    again = await client.post(
        f"{base}/import-pr", json={"url": url, "record": record}, headers=_as_user(ALICE)
    )
    assert again.json()["id"] == imported.json()["id"] and again.json()["imported"] is False
    outputs = (
        await client.get(
            f"{base}/{imported.json()['id']}/events",
            params={"kind": "output"},
            headers=_as_user(ALICE),
        )
    ).json()["data"]
    assert [event["payload"]["url"] for event in outputs] == [url]


async def test_a_persons_sign_off_label_clears_the_ask_and_wakes_the_asker_and_merger(
    project_client, project_app, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "Sign-off"})).json()
    store = SqlAlchemyConversationStore(db_uri)
    worker = store.create_conversation(project_id=project["id"]).id
    for session_id in (project["main_session_id"], worker):
        store.set_host_id(session_id, uuid4().hex, "/tmp/project")
    merger = (
        await project_client.post(
            f"/v1/projects/{project['id']}/identities",
            json={"name": "Merger", "instructions": "x"},
        )
    ).json()["active_session_id"]
    service = project_app.state.project_ticket_notifications
    service.digest_seconds = service.worker_reply_seconds = 3600
    tickets = service.tickets
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Risky"})).json()
    path = f"{base}/{ticket['id']}"
    owner = (await project_client.get(f"{path}/events")).json()["data"][0]["user_id"]
    as_worker = TicketActor(user_id=owner, session_id=worker)
    tickets.link_session(project["id"], ticket["id"], worker, "attach", as_worker)
    sha = "a" * 40
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=[{"key": "risk", "value": "auth"}, {"key": "approved", "value": sha}]),
        TicketActor(user_id=owner),
    )
    asked = [{"key": "risk", "value": "auth"}, {"key": "approved", "value": sha}]
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=[*asked, {"key": "needs-human"}], comment="OK to land? Add risk-ok"),
        as_worker,
    )
    await service.flush_page(project_app, force_digest=True)

    def heard(text: str, session_id: str) -> bool:
        return any(
            text in part.get("text", "")
            for pending in store.list_pending_inputs(session_id)
            for part in pending.data.content
        )

    # An agent can't stand in: the server refuses its sign-off, and nothing clears.
    refused = await project_client.patch(
        path,
        json={"labels": [*asked, {"key": "needs-human"}, {"key": "risk-ok"}]},
        headers={ORCHESTRATION_SOURCE_HEADER: worker},
    )
    assert refused.status_code == 403
    # The owner keeps needs-human in the list they send; adding risk-ok answers the ask.
    signed = await project_client.patch(
        path, json={"labels": [*asked, {"key": "needs-human"}, {"key": "risk-ok"}]}
    )
    assert signed.status_code == 200, signed.text
    await service.flush_page(project_app)

    labels = (await project_client.get(path)).json()["labels"]
    assert {label["key"] for label in labels} == {"risk", "approved", "risk-ok"}
    events = (await project_client.get(f"{path}/events")).json()["data"]
    assert events[-1]["payload"]["cleared_by_label"] == "risk-ok"
    assert events[-2]["payload"]["gate_labels_added"] == ["risk-ok"]
    assert heard("A person added `risk-ok`", worker) and heard("needs-human ask", worker)
    assert heard(f"Its approved commit is `{sha}`", merger)
    assert not heard("A person added `risk-ok`", project["main_session_id"])


async def test_the_owner_sees_a_one_click_sign_off_and_taking_it_answers_the_ask(
    project_client, db_uri
):
    project = (await project_client.post("/v1/projects", json={"name": "One click"})).json()
    store = SqlAlchemyConversationStore(db_uri)
    worker = store.create_conversation(project_id=project["id"]).id
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Risky"})).json()
    path = f"{base}/{ticket['id']}"
    owner = (await project_client.get(f"{path}/events")).json()["data"][0]["user_id"]
    tickets = ProjectTicketStore(db_uri)
    asked = [{"key": "risk", "value": "auth"}, {"key": "needs-human"}]
    tickets.update(
        project["id"],
        ticket["id"],
        UpdateTicket(labels=asked, comment="OK to land?"),
        TicketActor(user_id=owner, session_id=worker),
    )

    shown = (await project_client.get(path)).json()
    assert shown["sign_offs"] == [{"key": "risk-ok", "value": None}]
    as_agent = await project_client.get(path, headers={ORCHESTRATION_SOURCE_HEADER: worker})
    assert "sign_offs" not in as_agent.json()

    # The button sends the current labels plus the offered one, as the owner.
    taken = await project_client.patch(
        path, json={"labels": [*shown["labels"], *shown["sign_offs"]]}
    )
    assert taken.status_code == 200, taken.text
    after = (await project_client.get(path)).json()
    assert {label["key"] for label in after["labels"]} == {"risk", "risk-ok"}
    assert after["sign_offs"] == []


@pytest.mark.parametrize(
    "label",
    [
        {"key": "approved", "value": "a" * 40},
        {"key": "approved", "value": "not-a-sha"},
        # Another repository's approval is gated the same way.
        {"key": "approved-docs", "value": "a" * 40},
        {"key": "approved-docs", "value": "not-a-sha"},
        {"key": "risk-ok"},
        {"key": "product-ok"},
        {"key": "owner-ok"},
    ],
)
async def test_a_new_ticket_meets_the_same_label_rules_as_an_edit(project_client, db_uri, label):
    """Whoever files a ticket can preset a gated label only if they could add it later."""
    project = (await project_client.post("/v1/projects", json={"name": "Preset"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    identities = f"/v1/projects/{project['id']}/identities"
    reviewer = (
        await project_client.post(identities, json={"name": "Reviewer", "instructions": "x"})
    ).json()
    worker = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project["id"]).id
    callers = {
        "worker": {ORCHESTRATION_SOURCE_HEADER: worker},
        "Reviewer": {ORCHESTRATION_SOURCE_HEADER: reviewer["active_session_id"]},
        "owner": {},
    }
    for caller, headers in callers.items():
        plain = (await project_client.post(base, json={"title": "Plain"})).json()
        edited = await project_client.patch(
            f"{base}/{plain['id']}", json={"add_labels": [label]}, headers=headers
        )
        filed = await project_client.post(
            base, json={"title": "Preset", "labels": [label]}, headers=headers
        )
        assert (filed.status_code, edited.status_code) in (
            (201, 200),
            (400, 400),
            (403, 403),
        ), (caller, filed.text, edited.text)
        if label["key"].startswith("approved") and label["value"] == "a" * 40:
            assert filed.status_code == (403 if caller == "worker" else 201), caller


async def test_adding_and_removing_one_label_keeps_the_permission_rules(project_client, db_uri):
    project = (await project_client.post("/v1/projects", json={"name": "Label deltas"})).json()
    store = SqlAlchemyConversationStore(db_uri)
    worker = store.create_conversation(project_id=project["id"]).id
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Deltas"})).json()
    path = f"{base}/{ticket['id']}"
    as_worker = {ORCHESTRATION_SOURCE_HEADER: worker}

    added = await project_client.patch(
        path, json={"add_labels": [{"key": "risk", "value": "auth"}]}, headers=as_worker
    )
    assert added.status_code == 200, added.text
    # An agent still can't add a sign-off or an approval, one label at a time either,
    # nor file a ticket that starts out with one.
    for label in (
        {"key": "risk-ok"},
        {"key": "approved", "value": "a" * 40},
        {"key": "approved", "value": "not-a-sha"},
    ):
        refused = await project_client.patch(path, json={"add_labels": [label]}, headers=as_worker)
        assert refused.status_code == 403, refused.text
        filed = await project_client.post(
            base, json={"title": "Preset", "labels": [label]}, headers=as_worker
        )
        assert filed.status_code == 403, filed.text
    # The owner may file a ticket with a full-SHA approval, but not with a malformed one.
    owner_filed = await project_client.post(
        base, json={"title": "Owner preset", "labels": [{"key": "approved", "value": "a" * 40}]}
    )
    assert owner_filed.status_code == 201, owner_filed.text
    malformed = await project_client.post(
        base, json={"title": "Malformed", "labels": [{"key": "approved", "value": "nope"}]}
    )
    assert malformed.status_code == 400, malformed.text
    # The owner can, and a removal leaves the rest.
    signed = await project_client.patch(path, json={"add_labels": [{"key": "risk-ok"}]})
    assert signed.status_code == 200, signed.text
    trimmed = await project_client.patch(path, json={"remove_labels": ["risk"]})
    assert [label["key"] for label in trimmed.json()["labels"]] == ["risk-ok"]
    both = await project_client.patch(path, json={"labels": [], "remove_labels": ["risk-ok"]})
    assert both.status_code in (400, 422)


async def test_pull_request_statuses_cover_readable_pr_outputs_only(project_client, monkeypatch):
    from typing import Any

    from omnigent.server import github_pr_status

    readable = "https://github.com/example/repo/pull/1"
    unreadable = "https://github.com/example/repo/pull/2"
    asked: list[str] = []

    def fake_status(url: str) -> dict[str, Any] | None:
        asked.append(url)
        return {"url": url, "state": "OPEN"} if url == readable else None

    monkeypatch.setattr(github_pr_status, "pull_request_status", fake_status)
    project = (await project_client.post("/v1/projects", json={"name": "Pills"})).json()
    path = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(path, json={"title": "PRs"})).json()
    path += f"/{ticket['id']}"
    outputs = [
        {"type": "pull_request", "url": readable},
        {"type": "pull_request", "url": unreadable},
        {"type": "link", "url": "https://example.com/docs"},
    ]
    await project_client.post(path + "/comments", json={"text": "PRs", "outputs": outputs})
    await project_client.post(path + "/comments", json={"text": "Again", "outputs": outputs[:1]})
    response = await project_client.get(path + "/pull-requests")
    assert response.status_code == 200
    assert response.json() == {"data": [{"url": readable, "state": "OPEN"}]}
    assert asked == [readable, unreadable]


async def test_only_the_owner_or_a_product_approver_changes_the_boards_stages(
    multi_user_client,
):
    client = multi_user_client
    approver = "carol@example.com"
    project = (
        await client.post("/v1/projects", json={"name": "Stage rules"}, headers=_as_user(ALICE))
    ).json()
    for user in (BOB, approver):
        await client.post(
            f"/v1/projects/{project['id']}/shares", json={"user_id": user}, headers=_as_user(ALICE)
        )
    await client.patch(
        f"/v1/projects/{project['id']}",
        json={"config": {"product_approvers": [approver]}},
        headers=_as_user(ALICE),
    )
    path = f"/v1/projects/{project['id']}/tickets/stages"
    current = (await client.get(path, headers=_as_user(BOB))).json()
    renamed = {
        "stages": [
            {**stage, "instructions": f"{stage['instructions']} Checked."}
            for stage in current["stages"]
        ]
    }

    # A shared member reads the stages but can't change them.
    refused = await client.put(path, json=renamed, headers=_as_user(BOB))
    assert refused.status_code == 403, refused.text
    assert "owner or a product approver" in refused.text
    assert (await client.get(path, headers=_as_user(BOB))).json()["stages"] == current["stages"]

    # The owner and a product approver can.
    for user in (ALICE, approver):
        saved = await client.put(path, json=renamed, headers=_as_user(user))
        assert saved.status_code == 200, (user, saved.text)


async def test_agent_files_someone_elses_work_under_their_name(multi_user_client, db_uri):
    """An agent splitting a member's request credits that member, so their gates apply."""
    client = multi_user_client
    project = (
        await client.post("/v1/projects", json={"name": "Split"}, headers=_as_user(ALICE))
    ).json()
    shared = await client.post(
        f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=_as_user(ALICE)
    )
    assert shared.status_code in (200, 201), shared.text
    path = f"/v1/projects/{project['id']}/tickets"
    source = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project["id"])
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, source.id, LEVEL_OWNER)
    agent = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }

    split = await client.post(path, json={"title": "Step 2", "requested_by": BOB}, headers=agent)
    assert split.status_code == 201, split.text
    assert split.json()["requested_by"] == BOB
    own = await client.post(path, json={"title": "Mine", "requested_by": ALICE}, headers=agent)
    assert own.json()["requested_by"] == ALICE
    # Only project members can be named, and a person can't file as someone else.
    outsider = await client.post(
        path, json={"title": "Nope", "requested_by": "carol@example.com"}, headers=agent
    )
    assert outsider.status_code == 400
    by_hand = await client.post(
        path, json={"title": "Nope", "requested_by": BOB}, headers=_as_user(ALICE)
    )
    assert by_hand.status_code == 403
    self_named = await client.post(
        path, json={"title": "Fine", "requested_by": ALICE}, headers=_as_user(ALICE)
    )
    assert self_named.status_code == 201 and self_named.json()["requested_by"] == ALICE
    # A member's agent can't credit the owner, which would skip product approval.
    member_source = SqlAlchemyConversationStore(db_uri).create_conversation(
        project_id=project["id"]
    )
    SqlAlchemyPermissionStore(db_uri).grant(BOB, member_source.id, LEVEL_OWNER)
    member_agent = {
        **_as_user(BOB),
        **_bind_runner(db_uri, member_source.id),
        ORCHESTRATION_SOURCE_HEADER: member_source.id,
    }
    as_owner = await client.post(
        path, json={"title": "Feature", "requested_by": ALICE}, headers=member_agent
    )
    assert as_owner.status_code == 403
    member_own = await client.post(
        path, json={"title": "Feature", "requested_by": BOB}, headers=member_agent
    )
    assert member_own.status_code == 201 and member_own.json()["requested_by"] == BOB


async def test_a_linked_sessions_pending_approval_shows_on_its_ticket(multi_user_client, db_uri):
    """A prompt shows in full on its ticket; other linked tickets list who is paused.

    A worker's prompt is its one ticket's; a role's is the ticket its tool call names.
    """
    from omnigent.runtime import pending_elicitations

    client = multi_user_client
    headers = _as_user(ALICE)
    project = (
        await client.post("/v1/projects", json={"name": "Approvals"}, headers=headers)
    ).json()
    base = f"/v1/projects/{project['id']}/tickets"
    asking = (await client.post(base, json={"title": "Weekly task"}, headers=headers)).json()
    other = (await client.post(base, json={"title": "Same roles"}, headers=headers)).json()
    solo = (await client.post(base, json={"title": "One worker"}, headers=headers)).json()
    quiet = (await client.post(base, json={"title": "Nothing to approve"}, headers=headers)).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    role = conversations.create_conversation(project_id=project["id"])
    reviewer = conversations.create_conversation(project_id=project["id"])
    worker = conversations.create_conversation(project_id=project["id"])
    for session, tickets in (
        (role, (asking, other)),
        (reviewer, (asking, other)),
        (worker, (solo,)),
    ):
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
        for linked_ticket in tickets:
            linked = await client.post(
                f"{base}/{linked_ticket['id']}/sessions",
                json={"session_id": session.id},
                headers=headers,
            )
            assert linked.status_code == 200

    def prompt(elicitation_id, preview, **extra):
        return {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "method": "elicitation/create",
            "params": {
                "mode": "url",
                "message": "Approve this tool call?",
                "requestedSchema": {},
                "phase": "tool_call",
                "policy_name": "__ask_on_scheduled_task_change",
                "content_preview": preview,
                **extra,
            },
        }

    # The role's tool call names one of its tickets, by the dashed form of its ID.
    dashed = str(UUID(hex=asking["id"]))
    about = prompt(
        "elicit_about",
        json.dumps({"name": "sys_ticket_update", "arguments": {"ticket_id": dashed}}),
    )
    unrelated = prompt("elicit_unrelated", '{"name": "sys_scheduled_task_update"}')
    background = prompt("elicit_background", "A question", is_blocking=False)
    push = prompt("elicit_push", 'Bash({"command": "git push"})')
    pending_elicitations.record_publish(role.id, about)
    pending_elicitations.record_publish(reviewer.id, unrelated)
    pending_elicitations.record_publish(reviewer.id, background)
    pending_elicitations.record_publish(worker.id, push)
    try:
        rows = {row["id"]: row for row in (await client.get(base, headers=headers)).json()["data"]}
        assert rows[asking["id"]]["pending_approvals"] == [{"session_id": role.id, "event": about}]
        assert rows[asking["id"]]["paused_sessions"] == [reviewer.id]
        # The other ticket both roles work on lists each one once, with no prompt in full.
        assert rows[other["id"]]["pending_approvals"] == []
        assert sorted(rows[other["id"]]["paused_sessions"]) == sorted([role.id, reviewer.id])
        # A worker on one ticket needs no ID: its push is that ticket's.
        assert rows[solo["id"]]["pending_approvals"] == [{"session_id": worker.id, "event": push}]
        assert rows[solo["id"]]["paused_sessions"] == []
        assert rows[quiet["id"]]["pending_approvals"] == []
        assert rows[quiet["id"]]["paused_sessions"] == []
        one = (await client.get(f"{base}/{asking['id']}", headers=headers)).json()
        assert [item["event"]["elicitation_id"] for item in one["pending_approvals"]] == [
            "elicit_about"
        ]
        # Answered, it leaves the ticket; a question the agent works past never pauses it.
        for session, elicitation_id in (
            (role, "elicit_about"),
            (reviewer, "elicit_unrelated"),
            (worker, "elicit_push"),
        ):
            pending_elicitations.resolve(session.id, elicitation_id)
        rows = {row["id"]: row for row in (await client.get(base, headers=headers)).json()["data"]}
        assert rows[asking["id"]]["pending_approvals"] == []
        assert rows[other["id"]]["paused_sessions"] == []
        assert rows[solo["id"]]["pending_approvals"] == []
    finally:
        for session, elicitation_id in (
            (role, "elicit_about"),
            (reviewer, "elicit_unrelated"),
            (reviewer, "elicit_background"),
            (worker, "elicit_push"),
        ):
            pending_elicitations.resolve(session.id, elicitation_id)


async def test_a_member_sees_only_approvals_they_can_answer(multi_user_client, db_uri):
    from omnigent.runtime import pending_elicitations

    client = multi_user_client
    alice = _as_user(ALICE)
    project = (await client.post("/v1/projects", json={"name": "Shared"}, headers=alice)).json()
    await client.post(f"/v1/projects/{project['id']}/shares", json={"user_id": BOB}, headers=alice)
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await client.post(base, json={"title": "Linked"}, headers=alice)).json()
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    # Two sessions filed in the project; one later leaves it, as Alice's own chat.
    personal = conversations.create_conversation(project_id=project["id"])
    worker = conversations.create_conversation(project_id=project["id"])
    for session in (personal, worker):
        permissions.grant(ALICE, session.id, LEVEL_OWNER)
        assert (
            await client.post(
                f"{base}/{ticket['id']}/sessions", json={"session_id": session.id}, headers=alice
            )
        ).status_code == 200

    def prompt(elicitation_id, message=f"Approve the update to ticket {ticket['id']}?"):
        return {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": {"mode": "url", "message": message, "requestedSchema": {}},
        }

    conversations.set_conversation_project(personal.id, None)
    pending_elicitations.record_publish(personal.id, prompt("elicit_personal"))
    pending_elicitations.record_publish(personal.id, prompt("elicit_settings", "Change settings?"))
    pending_elicitations.record_publish(worker.id, prompt("elicit_worker"))
    try:

        async def shown(headers):
            row = (await client.get(f"{base}/{ticket['id']}", headers=headers)).json()
            ids = sorted(item["event"]["elicitation_id"] for item in row["pending_approvals"])
            return ids, row["paused_sessions"]

        assert await shown(alice) == (["elicit_personal", "elicit_worker"], [personal.id])
        # Bob, a member, can answer in the project's session but has no grant on Alice's chat.
        assert await shown(_as_user(BOB)) == (["elicit_worker"], [])
        # Reading a session isn't enough to answer its prompt, so read-only viewers see none.
        permissions.grant(BOB, personal.id, LEVEL_READ)
        assert await shown(_as_user(BOB)) == (["elicit_worker"], [])
    finally:
        pending_elicitations.resolve(personal.id, "elicit_personal")
        pending_elicitations.resolve(personal.id, "elicit_settings")
        pending_elicitations.resolve(worker.id, "elicit_worker")


async def test_a_roles_scheduled_run_acts_as_the_role_on_the_board(
    project_client, project_app, db_uri
):
    """While its automation runs, the role's run files and moves tickets; nothing else does.

    A person's side chat of the role stays refused, a Reviewer's run still can't approve,
    and once the run finishes its chat is an ordinary side chat again.
    """
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    scheduled = project_app.state.scheduled_task_store = SqlAlchemyScheduledTaskStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    project = (await project_client.post("/v1/projects", json={"name": "Role runs"})).json()
    identities = f"/v1/projects/{project['id']}/identities"
    base = f"/v1/projects/{project['id']}/tickets"

    def role_run(role: dict) -> tuple[str, str]:
        """A running run of an automation bound to *role*, in a side chat of its session."""
        session = role["active_session_id"]
        task = scheduled.create(
            scheduled_task_id=uuid4().hex,
            name=f"{role['name']} nightly",
            prompt="Do the nightly job.",
            rrule="FREQ=DAILY",
            user_id=None,
            agent_id=conversations.get_conversation(session).agent_id,
            timezone="UTC",
            project_id=project["id"],
            project_identity_id=role["id"],
            session_mode="continue",
            session_id=session,
        )
        run_id = uuid4().hex
        chat = conversations.create_conversation(
            project_id=project["id"],
            side_chat_parent_id=session,
            labels={SIDE_CHAT_SOURCE_LABEL_KEY: session, SCHEDULED_TASK_RUN_LABEL_KEY: run_id},
        ).id
        scheduled.create_run(
            run_id, task.id, "running", scheduled_at=int(time.time()), conversation_id=chat
        )
        return chat, run_id

    comms = (
        await project_client.post(identities, json={"name": "Comms", "instructions": "x"})
    ).json()
    run_chat, run_id = role_run(comms)
    side_chat = conversations.create_conversation(
        project_id=project["id"],
        side_chat_parent_id=comms["active_session_id"],
        labels={SIDE_CHAT_SOURCE_LABEL_KEY: comms["active_session_id"]},
    ).id
    as_run, as_side_chat = ({ORCHESTRATION_SOURCE_HEADER: chat} for chat in (run_chat, side_chat))

    refused = await project_client.post(base, json={"title": "Ad hoc"}, headers=as_side_chat)
    assert refused.status_code == 403 and "side chat of the project's Comms" in refused.text
    filed = await project_client.post(base, json={"title": "What's New"}, headers=as_run)
    assert filed.status_code in (200, 201), filed.text
    ticket = f"{base}/{filed.json()['id']}"
    moved = await project_client.patch(
        ticket, json={"stage_id": "in_progress", "comment": "Drafting."}, headers=as_run
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["stage_id"] == "in_progress"
    refused = await project_client.patch(ticket, json={"stage_id": "open"}, headers=as_side_chat)
    assert refused.status_code == 403

    # Approval stays with the Reviewer's own session, not its scheduled runs.
    reviewer = (
        await project_client.post(identities, json={"name": "Reviewer", "instructions": "y"})
    ).json()
    reviewer_run, _ = role_run(reviewer)
    approve = await project_client.patch(
        ticket,
        json={"labels": [{"key": "approved", "value": "a" * 40}]},
        headers={ORCHESTRATION_SOURCE_HEADER: reviewer_run},
    )
    assert approve.status_code == 403 and "Reviewer persona's session" in approve.text

    # Once the run has finished, its chat no longer holds the role.
    scheduled.update_run(run_id, status="succeeded", finished_at=int(time.time()))
    refused = await project_client.post(base, json={"title": "After"}, headers=as_run)
    assert refused.status_code == 403 and "side chat of the project's Comms" in refused.text


async def test_activity_reads_backwards_from_the_newest_page(project_client):
    """A ticket's activity can open on its newest events and page back to the oldest."""
    project = (await project_client.post("/v1/projects", json={"name": "Newest first"})).json()
    base = f"/v1/projects/{project['id']}/tickets"
    ticket = (await project_client.post(base, json={"title": "Long thread"})).json()
    path = f"{base}/{ticket['id']}/events"
    for number in range(1, 6):
        posted = await project_client.post(
            f"{base}/{ticket['id']}/comments", json={"text": f"Comment {number}"}
        )
        assert posted.status_code == 201, posted.text

    async def page(**params):
        response = await project_client.get(path, params={"limit": 2, **params})
        assert response.status_code == 200, response.text
        body = response.json()
        return [event["position"] for event in body["data"]], body["has_more"]

    assert await page(before=2**31 - 1) == ([4, 5], True)
    assert await page(before=4) == ([2, 3], True)
    assert await page(before=2) == ([0, 1], False)
    assert await page(before=0) == ([], False)
    assert await page(before=4, kind="comment") == ([2, 3], True)
    assert await page(before=2, kind="comment") == ([1], False)
    # Reading forwards is unchanged.
    assert await page() == ([0, 1], True)
    assert (await project_client.get(path, params={"before": 2**31})).status_code == 422
