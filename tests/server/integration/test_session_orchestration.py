"""Guard runner dispatch, project messaging and private orchestration through real stores."""

import json
from contextvars import ContextVar
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import (
    FEATURES_ENV_VAR,
    Feature,
    FeatureFlags,
    resolve_feature_flags,
)
from omnigent.server.pull_request_viewers import OWNER_ONLY_CHANGES_MESSAGE
from omnigent.server.sharing_settings import write_peer_session_messaging_override
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    MUTED_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    muted_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from omnigent.tools.builtins.session_message import SESSION_MESSAGE_MAX_CHARS
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests.debug_log_helpers import capture_debug_rows
from tests.server.integration.conversation_helpers import set_created_at
from tests.server.integration.test_managed_startup_inputs import _auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
from tests.server.integration.test_sessions_permissions import _create_session_as
from tests.server.integration.test_sessions_subagent_context import (
    two_replica_stack as two_replica_stack,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as factory_client_for,  # noqa: F401
)
from tests.server.test_factory_lifecycle import FACTORY_TABLES

ALICE_EMAIL = "alice@example.com"
pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("author", "delivery", "direction", "harness", "source_cap"),
    [
        ("editor", "direct", "lead-to-role", "claude-sdk", None),
        ("manager", "direct", "lead-to-role", "claude-sdk", None),
        ("editor", "immediate", "lead-to-role", "claude-sdk", None),
        ("editor", "queued", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-revoked", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-legacy", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-stale", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-late-cap", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-grantee", "lead-to-role", "claude-sdk", None),
        ("owner", "queued-gate-off", "lead-to-role", "claude-sdk", None),
        ("owner", "queued-project-off", "lead-to-role", "claude-sdk", None),
        ("editor", "queued-revoked", "lead-to-role", "claude-sdk", "forwarded"),
        ("owner", "immediate", "lead-to-role", "claude-sdk", None),
        ("manager", "queued", "lead-to-role", "claude-sdk", None),
        ("editor", "queued", "role-to-lead", "claude-sdk", None),
        ("editor", "immediate", "lead-to-role", "claude-native", None),
        ("owner", "queued", "lead-to-role", "claude-native", None),
        ("editor", "queued", "role-to-lead", "claude-native", None),
        ("owner", "immediate", "lead-to-role", "codex-native", None),
        ("manager", "queued", "lead-to-role", "codex-native", None),
        ("editor", "queued", "lead-to-role", "codex-native", None),
        ("manager", "queued", "role-to-lead", "codex-native", None),
        ("manager", "immediate", "lead-to-role", "claude-sdk", "forwarded"),
        ("manager", "queued", "lead-to-role", "claude-sdk", "forwarded"),
        ("manager", "queued", "lead-to-role", "codex-native", "forwarded"),
        ("manager", "queued", "lead-to-role", "claude-native", "forwarded"),
        ("manager", "queued", "lead-to-role", "claude-sdk", "destination-read"),
        ("owner", "queued", "lead-to-role", "claude-sdk", "created-read"),
        ("manager", "immediate", "lead-to-role", "claude-sdk", "immutable"),
        ("manager", "queued", "lead-to-role", "claude-sdk", "immutable"),
        ("manager", "immediate", "lead-to-role", "claude-sdk", "unavailable"),
        ("owner-only", "queued", "lead-to-role", "claude-sdk", "forwarded"),
        ("owner-only", "immediate", "lead-to-role", "claude-sdk", "immutable"),
        ("manager", "queued", "lead-to-role", "codex-native", "requester-off"),
        ("owner-only", "queued", "through-child", "claude-sdk", "forwarded"),
        ("owner-only", "queued", "through-child", "claude-sdk", "immutable"),
        ("owner-only", "queued", "filed-child", "claude-sdk", "forwarded"),
    ],
)
async def test_shared_factory_project_messages_keep_the_turn_author(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    author,
    delivery,
    direction,
    harness,
    source_cap,
):
    """Role authority survives relays without losing the asker's audit trail or caps."""
    from omnigent.server.factory_turn_cap import effective_level_cap, reserve_input
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.startup_inputs import session_inputs
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _message
    from tests.server.test_factory_tools import (
        SHA,
        _call,
        _created_session,
        _with_tools,
        _work_as_reviewer,
    )

    queued_variant = delivery
    if delivery.startswith("queued-"):
        delivery = "queued"
    client, source_id, target_id, headers = await _factory_message_peers(
        factory_client_for, db_uri, direction=direction, shared=author != "owner-only"
    )
    actor = {
        "owner": "alice@example.com",
        "owner-only": "alice@example.com",
        "editor": "bob@example.com",
        "manager": "manager@example.com",
    }[author]
    app = client._transport.app
    store = app.state.factory.conversation_store
    if source_cap == "created-read":
        headers = await _created_session(
            client, db_uri, store.get_conversation(target_id).project_id, LEVEL_READ
        )
        source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    elif source_cap in {"forwarded", "destination-read", "requester-off"}:
        reserve_input(store, source_id, "a" * 32, LEVEL_EDIT)
    elif source_cap is not None:
        store.set_labels(source_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
        if source_cap == "unavailable":
            app.state.factory_forwarded_caps_enabled = lambda: False
    if source_cap == "destination-read":
        store.set_labels(target_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
    if source_cap == "requester-off":
        enabled_for = app.state.factory.enabled_for
        monkeypatch.setattr(
            app.state.factory, "enabled_for", lambda user: user != actor and enabled_for(user)
        )
    target = store.get_conversation(target_id)
    relay_child = (
        store.create_conversation(
            agent_id=target.agent_id,
            parent_conversation_id=source_id,
            kind="sub_agent",
            sub_agent_name="helper",
        )
        if direction == "through-child"
        else None
    )
    _with_tools(client, db_uri)
    if direction in {"lead-to-role", "through-child", "filed-child"}:
        _work_as_reviewer(
            db_uri, target.project_id, target.labels[PROJECT_IDENTITY_LABEL_KEY], target_id
        )
    ticket = await client.post(
        f"/v1/projects/{target.project_id}/tickets",
        headers=HEADERS,
        json={"title": "Review this change"},
    )
    assert ticket.status_code == 200, ticket.text
    captured = _stub_late_runner_bind(monkeypatch)
    if harness != "claude-sdk":
        from omnigent.server.routes import sessions as sessions_mod
        from omnigent.server.routes.sessions import routes_events

        for session_id in (source_id, target_id):
            store.update_conversation(session_id, harness_override=harness)
        store.set_labels(
            source_id,
            {_TURN_ACTOR_LABEL: "bob@example.com" if author == "owner" else "alice@example.com"},
        )
        monkeypatch.setattr(
            routes_events, "_ensure_runner_session_initialized", AsyncMock(return_value=True)
        )
    try:
        store.set_labels(source_id, {"omnigent.startup": "ready"})
        initial = await client.post(
            f"/v1/sessions/{source_id}/events",
            headers={"X-Forwarded-Email": actor},
            json=_message("Please ask the reviewer to approve this change"),
        )
        assert initial.status_code == 202, initial.text
        if harness != "claude-sdk":
            from tests._helpers.statements import is_write_statement, recorded_statements

            with recorded_statements(db_uri) as statements:
                repeated = await client.post(
                    f"/v1/sessions/{source_id}/events",
                    headers={"X-Forwarded-Email": actor},
                    json=_message("Please include the test results"),
                )
            assert repeated.status_code == 202, repeated.text
            assert (
                sum(
                    "conversation_labels" in statement and is_write_statement(statement)
                    for statement in statements
                )
                == 1
            )
        if delivery != "queued":
            store.set_labels(target_id, {"omnigent.startup": "ready"})
            target_runner_headers = _bind_runner(db_uri, target_id)
        if relay_child is not None:
            assert relay_child.project_id is None
            first_hop = await client.post(
                f"/v1/sessions/{relay_child.id}/events",
                headers=headers,
                json={"type": "session_message", "data": {"message": "Pass this to the reviewer"}},
            )
            assert first_hop.status_code == 202, first_hop.text
            [saved_child] = store.list_pending_inputs(relay_child.id)
            assert saved_child.created_by == actor
            assert saved_child.data.startup_options.factory_level_cap == LEVEL_EDIT
            store.set_labels(relay_child.id, {"omnigent.startup": "ready"})
            child_headers = _bind_runner(db_uri, relay_child.id)
            await session_inputs(app)._deliver(app, relay_child.id, saved_child)
            source_id = relay_child.id
            headers = {**HEADERS, **child_headers, ORCHESTRATION_SOURCE_HEADER: source_id}
        if queued_variant == "queued-grantee":
            permissions = SqlAlchemyPermissionStore(db_uri)
            permissions.grant("manager@example.com", source_id, LEVEL_OWNER)
            permissions.revoke("alice@example.com", source_id)
            permissions.grant("manager@example.com", target_id, LEVEL_EDIT)
            headers = {**headers, "X-Forwarded-Email": "manager@example.com"}
            enabled_for = app.state.factory.enabled_for
            monkeypatch.setattr(
                app.state.factory,
                "enabled_for",
                lambda user: user != "manager@example.com" and enabled_for(user),
            )
        response = await client.post(
            f"/v1/sessions/{target_id}/events",
            headers={"X-Forwarded-Email": actor} if delivery == "direct" else headers,
            json=(
                _message("Please approve this change")
                if delivery == "direct"
                else {
                    "type": "session_message",
                    "created_by": "alice@example.com",
                    "data": {"message": "Please approve this change"},
                }
            ),
        )
        if source_cap == "unavailable":
            assert response.status_code == 403, response.text
            assert "cap cannot be preserved" in response.text
            assert not store.list_pending_inputs(target_id)
            return
        assert response.status_code == 202, response.text
        assert store.get_conversation(source_id).labels[_TURN_ACTOR_LABEL] == actor
        assert response.json()["queued"] is True
        if delivery == "queued" or source_cap:
            pending = store.list_pending_inputs(target_id)
            assert len(pending) == 1 and pending[0].created_by == actor
            assert pending[0].data.startup_options.factory_level_cap == (
                LEVEL_READ if source_cap == "created-read" else LEVEL_EDIT if source_cap else None
            )
            assert f"[Message from session {source_id}]" in str(pending[0].data)
            assert pending[0].data.startup_options.factory_source_session_id == (
                None if direction == "through-child" or author == "owner-only" else source_id
            )
            if queued_variant in {"queued-revoked", "queued-legacy", "queued-grantee"}:
                from omnigent.factory.share_provider import SqlProjectShareProvider

                project = app.state.factory.project(target.project_id)
                SqlProjectShareProvider(db_uri).revoke(project, actor, actor="alice@example.com")
            if queued_variant == "queued-legacy":
                from omnigent.entities.conversation import StartupInputOptions

                pending[0].data.startup_options = StartupInputOptions.model_validate(
                    pending[0].data.startup_options.model_dump(
                        exclude={"factory_source_session_id"}
                    )
                )
            if queued_variant == "queued-stale":
                source = store.get_conversation(source_id)
                app.state.factory.identities.set_active_session(
                    source.project_id, source.labels[PROJECT_IDENTITY_LABEL_KEY], None
                )
            if queued_variant == "queued-late-cap":
                reserve_input(store, source_id, "b" * 32, LEVEL_EDIT)
                source_cap = "late"
            if queued_variant == "queued-gate-off":
                app.state.feature_flags = resolve_feature_flags(
                    {"OMNIGENT_FEATURES": "peer_session_messaging"}
                )
            if queued_variant == "queued-project-off":
                app.state.factory.settings.update(
                    target.project_id,
                    actor_user_id="alice@example.com",
                    changes={"enabled": False},
                )
            store.set_labels(source_id, {_TURN_ACTOR_LABEL: "alice@example.com"})
            if delivery == "queued":
                store.set_labels(target_id, {"omnigent.startup": "ready"})
                target_runner_headers = _bind_runner(db_uri, target_id)
            # The capture runner has no live tunnel to drain saved inputs.
            await session_inputs(app)._deliver(app, target_id, pending[0])
            if queued_variant in {"queued-gate-off", "queued-project-off"}:
                assert captured["body"]["caller_user_id"] == actor
                assert store.get_item(target_id, pending[0].id).status != "failed"
                return
            if queued_variant in {"queued-legacy", "queued-stale"}:
                assert _TURN_ACTOR_LABEL not in store.get_conversation(target_id).labels
                assert store.get_item(target_id, pending[0].id).status == "failed"
                return
            assert store.get_item(target_id, pending[0].id).status != "failed"
        assert store.get_conversation(target_id).labels[_TURN_ACTOR_LABEL] == actor
        assert effective_level_cap(store.get_conversation(target_id).labels, forwarded=True) == (
            LEVEL_READ
            if source_cap in {"destination-read", "created-read"}
            else LEVEL_EDIT
            if source_cap
            else None
        )
        if harness == "claude-sdk":
            assert captured["body"]["caller_user_id"] == actor
        else:
            from omnigent.runner.tool_dispatch import _session_turn_actor

            client.headers.update(HEADERS)
            assert (
                await _session_turn_actor(server_client=client, conversation_id=target_id) == actor
            )
            assert captured["body"]["type"] == "message"
            assert captured["body"].get("factory_capped_input", False) is bool(source_cap)
        target_headers = {
            **HEADERS,
            **target_runner_headers,
            ORCHESTRATION_SOURCE_HEADER: target_id,
        }
        failed, result = await _call(
            client,
            target_headers,
            "ticket_update",
            ticket_id=ticket.json()["id"],
            add_labels=[{"key": "approved", "value": SHA}],
        )
        reviewer_author = direction == "lead-to-role" and not source_cap
        assert failed is not reviewer_author, result
        if failed:
            assert (
                "needs Editor access"
                if source_cap in {"destination-read", "created-read"}
                else "Only the project owner"
            ) in result
        stored = app.state.factory.tickets.get_ticket(target.project_id, ticket.json()["id"])
        assert stored is not None
        assert ("approved" in {label["key"] for label in stored.labels}) == reviewer_author
        if reviewer_author:
            for key in ("product-ok", "risk-ok", "owner-ok"):
                failed, result = await _call(
                    client,
                    target_headers,
                    "ticket_update",
                    ticket_id=ticket.json()["id"],
                    add_labels=[{"key": key, "value": SHA}],
                )
                assert failed and "person" in result, result
            app.state.factory.identities.set_active_session(
                target.project_id, target.labels[PROJECT_IDENTITY_LABEL_KEY], None
            )
            failed, result = await _call(
                client,
                target_headers,
                "ticket_update",
                ticket_id=ticket.json()["id"],
                add_labels=[{"key": "approved", "value": "b" * 40}],
            )
            assert failed and "reviewer" in result, result
        if harness != "claude-sdk":
            from omnigent.server.schemas import SessionEventInput

            target = store.get_conversation(target_id)
            runner = await sessions_mod._get_runner_client(target_id, None)
            with recorded_statements(db_uri) as statements:
                await sessions_mod._dispatch_session_event_to_runner(
                    target_id,
                    target,
                    SessionEventInput(**_message("[System: sub-agent done]")),
                    store,
                    runner,
                    agent_name=None,
                    file_store=None,
                    artifact_store=None,
                    created_by=None,
                    native_terminal_ready=True,
                    factory=app.state.factory,
                )
            assert not any("conversation_labels" in statement for statement in statements)
            assert store.get_conversation(target_id).labels[_TURN_ACTOR_LABEL] == actor
    finally:
        await session_inputs(app).shutdown()


@pytest.mark.parametrize(
    "creator",
    ["capped-lead", "forwarded-lead", "capped-lead-factory-off", "uncapped-lead", "person"],
)
async def test_a_session_a_capped_lead_creates_starts_with_its_cap(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    creator,
):
    """A helper a capped Lead creates is capped too; an uncapped Lead's or a person's is not."""
    from omnigent.server.factory_turn_cap import reserve_input
    from omnigent.server.managed_hosts import parse_sandbox_config
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.startup_inputs import ManagedStartupInputs
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _message
    from tests.server.test_factory_tools import _call, _with_tools

    # The Lead's project has no other members.
    client, lead_id, _role_id, lead_headers = await _factory_message_peers(
        factory_client_for, db_uri, shared=False
    )
    app = client._transport.app
    store = app.state.factory.conversation_store
    lead = store.get_conversation(lead_id)
    if creator in ("capped-lead", "capped-lead-factory-off"):
        store.set_labels(lead_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
    if creator == "forwarded-lead":
        # A capped input the Lead is still handling, as a forwarded Slack turn leaves it.
        reserve_input(store, lead_id, "b" * 32, LEVEL_EDIT)
    if creator == "capped-lead-factory-off":
        monkeypatch.setattr(app.state.factory, "enabled_for", lambda _user: False)
    _with_tools(client, db_uri)
    _stub_late_runner_bind(monkeypatch)
    app.state.startup_inputs = ManagedStartupInputs(
        SqlAlchemyConversationStore(db_uri), app.state.host_registry
    )
    app.state.sandbox_config = parse_sandbox_config(
        {"server_url": "https://managed-test.example.com", "providers": [{"provider": "modal"}]}
    )

    async def launch(**_kwargs):
        return None

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    headers = HEADERS if creator == "person" else lead_headers
    body = {
        "agent_id": lead.agent_id,
        "host_type": "managed",
        "workspace": "https://github.example.com/acme/board",
        "initial_input": _message("Review this change"),
    }
    if creator == "person":
        body["project_id"] = lead.project_id
    created = await client.post("/v1/sessions", headers=headers, json=body)
    assert created.status_code == 201, created.text
    helper_id = created.json()["id"]
    cap = store.get_labels(helper_id, (TURN_LEVEL_CAP_LABEL,)).get(TURN_LEVEL_CAP_LABEL)
    capped = creator in ("capped-lead", "forwarded-lead")
    assert cap == (str(LEVEL_EDIT) if capped else None)
    if creator == "capped-lead-factory-off":
        # Factory is off for the owner, so its tools are unavailable to the helper.
        return
    helper_headers = {
        **HEADERS,
        **_bind_runner(db_uri, helper_id),
        ORCHESTRATION_SOURCE_HEADER: helper_id,
    }
    # A Manager operation: a capped helper is held to its Editor cap; the others act as the owner.
    failed, output = await _call(
        client, helper_headers, "identity_create", name=f"Writer {uuid4().hex[:8]}"
    )
    assert failed is capped, output
    if failed:
        assert "needs Manager access" in output


async def test_a_capped_message_left_waiting_is_refused_when_caps_are_switched_off(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
):
    """A capped input queued before the forwarded-caps switch turns off fails at claim."""
    from omnigent.server.factory_turn_cap import reserve_input
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.startup_inputs import session_inputs

    client, source_id, target_id, headers = await _factory_message_peers(
        factory_client_for, db_uri
    )
    app = client._transport.app
    store = app.state.factory.conversation_store
    store.set_labels(source_id, {_TURN_ACTOR_LABEL: "alice@example.com"})
    reserve_input(store, source_id, "a" * 32, LEVEL_EDIT)
    captured = _stub_late_runner_bind(monkeypatch)
    try:
        queued = await client.post(
            f"/v1/sessions/{target_id}/events",
            headers=headers,
            json={
                "type": "session_message",
                "created_by": "alice@example.com",
                "data": {"message": "Please approve this change"},
            },
        )
        assert queued.status_code == 202, queued.text
        [pending] = store.list_pending_inputs(target_id)
        assert pending.data.startup_options.factory_level_cap == LEVEL_EDIT
        app.state.factory_forwarded_caps_enabled = lambda: False
        store.set_labels(target_id, {"omnigent.startup": "ready"})
        _bind_runner(db_uri, target_id)
        await session_inputs(app)._deliver(app, target_id, pending)
        assert "body" not in captured
        [refused] = store.list_pending_inputs(target_id)
        assert refused.status == "failed"
        failures = [
            item.data.message
            for item in store.list_items(target_id, limit=100).data
            if item.type == "error"
        ]
        assert any(
            "The message is saved but could not be delivered. The source session's cap cannot be "
            "preserved" in message
            for message in failures
        ), failures
    finally:
        await session_inputs(app).shutdown()


@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_delayed_native_input_refreshes_the_author_before_forwarding(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    harness,
):
    """An Editor delayed by native readiness must not inherit a newer Owner input."""
    import asyncio

    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _message
    from tests.server.test_factory_tools import SHA, _call, _with_tools, _work_as_reviewer

    client, source_id, _, headers = await _factory_message_peers(
        factory_client_for, db_uri, direction="role-to-lead"
    )
    store = client._transport.app.state.factory.conversation_store
    source = store.get_conversation(source_id)
    _with_tools(client, db_uri)
    _work_as_reviewer(
        db_uri, source.project_id, source.labels[PROJECT_IDENTITY_LABEL_KEY], source_id
    )
    ticket = await client.post(
        f"/v1/projects/{source.project_id}/tickets",
        headers=HEADERS,
        json={"title": "Review this change"},
    )
    assert ticket.status_code == 200, ticket.text
    store.update_conversation(source_id, harness_override=harness)
    editor = "bob@example.com"
    owner = "alice@example.com"
    store.set_labels(source_id, {"omnigent.startup": "ready", _TURN_ACTOR_LABEL: editor})
    _stub_late_runner_bind(monkeypatch)
    runner = await sessions_mod._get_runner_client(source_id, None)
    original_post = type(runner).post
    initializing, resume = asyncio.Event(), asyncio.Event()
    forwarded_actors = []

    async def post(runner_client, path, **kwargs):
        if path.endswith("/resources/terminals") and not initializing.is_set():
            initializing.set()
            await resume.wait()
        if path.endswith("/events"):
            forwarded_actors.append(store.get_labels(source_id, (_TURN_ACTOR_LABEL,)))
        return await original_post(runner_client, path, **kwargs)

    monkeypatch.setattr(type(runner), "post", post)
    delayed = asyncio.create_task(
        client.post(
            f"/v1/sessions/{source_id}/events",
            headers={"X-Forwarded-Email": editor},
            json=_message("Please inspect this change"),
        )
    )
    try:
        await asyncio.wait_for(initializing.wait(), 5)
        intervening = await client.post(
            f"/v1/sessions/{source_id}/events",
            headers=HEADERS,
            json=_message("Please include the test results"),
        )
        assert intervening.status_code == 202, intervening.text
        assert store.get_labels(source_id, (_TURN_ACTOR_LABEL,)) == {_TURN_ACTOR_LABEL: owner}
    finally:
        resume.set()
        delivered = await asyncio.wait_for(delayed, 5)
    assert delivered.status_code == 202, delivered.text
    assert forwarded_actors == [{_TURN_ACTOR_LABEL: owner}, {_TURN_ACTOR_LABEL: editor}]
    failed, result = await _call(
        client,
        headers,
        "ticket_update",
        ticket_id=ticket.json()["id"],
        add_labels=[{"key": "approved", "value": SHA}],
    )
    assert not failed, result


@pytest.mark.parametrize(
    "scope", ["deployment-off", "owner-off", "project-off", "unfiled", "active", "system"]
)
async def test_native_factory_actor_io(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    scope,
):
    """Count gated actor I/O and verify ordinary native input leaves it untouched."""
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.server.routes import sessions as sessions_mod
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.server.schemas import SessionEventInput
    from tests._helpers.statements import is_write_statement, recorded_statements
    from tests.server.routes.test_factory_identity_sessions import HEADERS, _message

    client, source_id, _, _ = await _factory_message_peers(factory_client_for, db_uri)
    app = client._transport.app
    store = app.state.factory.conversation_store
    source = store.get_conversation(source_id)
    store.update_conversation(source_id, harness_override="claude-native")
    store.set_labels(source_id, {"omnigent.startup": "ready"})
    _stub_late_runner_bind(monkeypatch)
    if scope == "deployment-off":
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    elif scope == "owner-off":
        flags_type = type(app.state.feature_flags)
        original = flags_type.enabled_for

        def enabled_for(flags, feature, user_id):
            return (
                False
                if feature == Feature.FACTORY and user_id == "alice@example.com"
                else original(flags, feature, user_id)
            )

        monkeypatch.setattr(flags_type, "enabled_for", enabled_for)
    elif scope == "project-off":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            source.project_id, actor_user_id="alice@example.com", changes={"enabled": False}
        )
    elif scope == "unfiled":
        store.set_conversation_project(source_id, None)
    source = store.get_conversation(source_id)
    runner = await sessions_mod._get_runner_client(source_id, None)
    message = _message("Inspect this change")
    with recorded_statements(db_uri) as statements:
        await sessions_mod._dispatch_session_event_to_runner(
            source_id,
            source,
            SessionEventInput(**message),
            store,
            runner,
            agent_name=None,
            file_store=None,
            artifact_store=None,
            created_by=None if scope == "system" else "bob@example.com",
            native_terminal_ready=True,
            factory=app.state.factory,
        )
    expected = (
        (1, 1, 1)
        if scope == "active"
        else ((1, 0, 0) if scope in ("project-off", "owner-off") else (0, 0, 0))
    )
    assert (
        sum("FROM projects" in statement for statement in statements),
        sum("FROM project_identities" in statement for statement in statements),
        sum("conversation_labels" in statement for statement in statements),
    ) == expected
    if scope == "system":
        return
    with recorded_statements(db_uri) as statements:
        response = await client.post(
            f"/v1/sessions/{source_id}/events",
            headers=HEADERS,
            json=message,
        )
    assert response.status_code == 202, response.text
    assert store.get_labels(source_id, (_TURN_ACTOR_LABEL,)) == (
        {_TURN_ACTOR_LABEL: "alice@example.com"} if scope == "active" else {}
    )
    assert sum(
        "conversation_labels" in statement and is_write_statement(statement)
        for statement in statements
    ) == (1 if scope == "active" else 0)


@pytest.mark.parametrize("actor", [None, "outsider@example.com"])
async def test_shared_factory_messages_do_not_borrow_the_askers_authority(
    factory_client_for,  # noqa: F811
    db_uri,
    actor,
):
    """Verified same-project sessions may relay independently of the recorded asker."""
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL

    client, source_id, target_id, headers = await _factory_message_peers(
        factory_client_for, db_uri
    )
    store = client._transport.app.state.factory.conversation_store
    if actor is not None:
        store.set_labels(source_id, {_TURN_ACTOR_LABEL: actor})
    response = await client.post(
        f"/v1/sessions/{target_id}/events",
        headers=headers,
        json={"type": "session_message", "data": {"message": "Please approve this change"}},
    )
    assert response.status_code == 202, response.text
    pending = store.list_pending_inputs(target_id)
    assert len(pending) == 1
    assert pending[0].created_by == (actor or "alice@example.com")


@pytest.mark.parametrize("restriction", ["private-target", "other-project"])
async def test_shared_factory_project_messages_keep_private_boundaries(
    factory_client_for,  # noqa: F811
    db_uri,
    restriction,
):
    """Guard the security grid against privacy boundary regressions.

    Editor-shared sessions and side chats are no longer refused, so only
    messages that leave the project boundary remain refused here.
    """
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from tests.server.routes.test_factory_identity_sessions import _agent_in

    client, source_id, target_id, headers = await _factory_message_peers(
        factory_client_for, db_uri
    )
    app = client._transport.app
    store = app.state.factory.conversation_store
    source = store.get_conversation(source_id)
    other_project_id = source.project_id
    if restriction == "other-project":
        project = await client.post(
            "/v1/projects",
            json={"name": "Other board"},
            headers={"X-Forwarded-Email": "alice@example.com"},
        )
        assert project.status_code == 200, project.text
        other_project_id = project.json()["id"]
        SqlAlchemyFactorySettingsStore(db_uri).update(
            other_project_id, actor_user_id="alice@example.com", changes={"enabled": True}
        )
    target_headers = _agent_in(db_uri, other_project_id)
    target_id = target_headers[ORCHESTRATION_SOURCE_HEADER]
    if restriction == "private-target":
        store.set_conversation_project(target_id, None)
    store.set_labels(target_id, {"omnigent.startup": "pending"})
    response = await client.post(
        f"/v1/sessions/{target_id}/events",
        headers=headers,
        json={"type": "session_message", "data": {"message": "Inspect this change"}},
    )
    refused_as_missing = restriction in ("other-project", "private-target")
    assert response.status_code == (404 if refused_as_missing else 403), response.text
    assert any(
        text in response.text
        for text in ("bound runner", "cannot change that session", "Conversation not found")
    ), response.text
    assert store.list_pending_inputs(target_id) == []


async def _factory_message_peers(
    factory_client_for,  # noqa: F811
    db_uri,
    *,
    direction="lead-to-role",
    shared=True,
):
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from tests.server.routes.test_factory_identity_sessions import (
        ALICE,
        HEADERS,
        _project_with_identity,
        _start,
    )

    client = factory_client_for("factory,factory_forwarded_turn_caps,peer_session_messaging")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    project = app.state.factory.project(project_id)
    shares = SqlProjectShareProvider(db_uri)
    if shared:
        shares.grant(project, "bob@example.com", LEVEL_EDIT, actor=ALICE)
        shares.grant(project, "manager@example.com", LEVEL_MANAGE, actor=ALICE)
    lead = await _start(client, project_id, "orchestrator")
    role = await _start(client, project_id, identity_id)
    assert lead.status_code == role.status_code == 200, (lead.text, role.text)
    source_id, target_id = lead.json()["session_id"], role.json()["session_id"]
    sessions = [
        app.state.factory.conversation_store.get_conversation(session_id)
        for session_id in (source_id, target_id)
    ]
    for writer in ("bob@example.com", "manager@example.com") if shared else ():
        assert app.state.factory.session_levels(writer, sessions) == {
            source_id: LEVEL_EDIT,
            target_id: LEVEL_EDIT,
        }
    if direction == "role-to-lead":
        source_id, target_id = target_id, source_id
    elif direction == "filed-child":
        store = app.state.factory.conversation_store
        child = store.create_conversation(
            agent_id=sessions[0].agent_id,
            parent_conversation_id=source_id,
            project_id=project_id,
            kind="sub_agent",
            sub_agent_name="helper",
        )
        store.set_conversation_project(source_id, None)
        source_id = child.id
    app.state.factory.conversation_store.set_labels(target_id, {"omnigent.startup": "pending"})
    headers = {
        **HEADERS,
        **_bind_runner(db_uri, source_id),
        ORCHESTRATION_SOURCE_HEADER: source_id,
    }
    return client, source_id, target_id, headers


async def test_role_session_in_a_shared_project_launches_and_messages_its_project(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
):
    """A role session in an editor-shared project can launch and message in its project."""
    from tests.server.integration.test_sessions_permissions import _register_online_host

    client, role_id, lead_id, headers = await _factory_message_peers(
        factory_client_for, db_uri, direction="role-to-lead"
    )
    app = client._transport.app
    store = app.state.factory.conversation_store
    role = store.get_conversation(role_id)
    host_id = uuid4().hex
    _register_online_host(app, host_id, "alice@example.com")
    store.set_host_id(role_id, host_id, workspace="/work/agent")
    monkeypatch.setattr(app.state.host_registry, "send_text", _answer_workspace_and_launch)

    launched = await client.post(
        "/v1/sessions/orchestrated",
        headers=headers,
        json={"agent_id": role.agent_id, "placement": "same_host"},
    )
    assert launched.status_code == 201, launched.text
    assert store.get_conversation(launched.json()["id"]).project_id == role.project_id

    sent = await client.post(
        f"/v1/sessions/{lead_id}/events",
        headers=headers,
        json={"type": "session_message", "data": {"message": "Status update"}},
    )
    assert sent.status_code == 202, sent.text


@pytest.mark.parametrize(
    "factory_scope",
    ["deployment-off", "project-off", "deployment-turns-off", "batch-turns-off"],
)
@pytest.mark.parametrize("direct_share", [False, True])
@pytest.mark.parametrize("actor", [None, "alice@example.com", "outsider@example.com"])
async def test_factory_off_peer_messages_add_no_factory_reads(
    factory_client_for,  # noqa: F811
    db_uri,
    factory_scope,
    direct_share,
    actor,
):
    """Guard static and in-flight gate changes while keeping actor checks."""
    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.server.routes._sessions.common import _TURN_ACTOR_LABEL
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from tests._helpers.statements import recorded_statements
    from tests.server.routes.test_factory_identity_sessions import (
        ALICE,
        _agent_in,
        _project_with_identity,
    )

    client = factory_client_for(
        "peer_session_messaging" + (",factory" if factory_scope != "deployment-off" else "")
    )
    project_id, _ = await _project_with_identity(
        client, db_uri, factory_on=factory_scope != "project-off"
    )
    app = client._transport.app
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, "bob@example.com", LEVEL_EDIT, actor=ALICE)
    headers = _agent_in(db_uri, project_id)
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    if actor is not None:
        app.state.factory.conversation_store.set_labels(source_id, {_TURN_ACTOR_LABEL: actor})
    target_headers = _agent_in(db_uri, project_id)
    target_id = target_headers[ORCHESTRATION_SOURCE_HEADER]
    app.state.factory.conversation_store.set_labels(target_id, {"omnigent.startup": "pending"})
    if direct_share:
        app.state.permission_store.grant("bob@example.com", source_id, LEVEL_EDIT)
    off_after = 0
    batch = factory_scope == "batch-turns-off"
    live_toggle = factory_scope.endswith("turns-off")

    def disable_factory(_conn, _cursor, statement, *_args):
        nonlocal off_after
        trigger = "insert into conversation_items" if batch else "from project_shares"
        if not off_after and trigger in statement.lower():
            app.state.feature_flags = resolve_feature_flags(
                {"OMNIGENT_FEATURES": "peer_session_messaging"}
            )
            off_after = len(statements)

    engine = get_or_create_engine(db_uri)
    with recorded_statements(db_uri) as statements:
        if live_toggle:
            event.listen(engine, "after_cursor_execute", disable_factory)
        try:
            message = {"type": "session_message", "data": {"message": "Keep existing behavior"}}
            response = await client.post(
                f"/v1/sessions/{target_id}/events",
                headers=headers,
                json=[message, message] if batch else message,
            )
        finally:
            if live_toggle:
                event.remove(engine, "after_cursor_execute", disable_factory)
    # A direct edit share no longer changes the outcome: it matches the no-share case.
    expected = 202
    if live_toggle:
        assert off_after
        if actor is None:
            expected = 202 if batch else 403
        elif actor != ALICE:
            expected = 404
    assert response.status_code == expected, response.text
    if live_toggle:
        if actor is None and not batch:
            assert "initiating author is required" in response.text
        elif actor is not None and actor != ALICE:
            assert "Conversation not found" in response.text
    if expected == 202:
        pending = app.state.factory.conversation_store.list_pending_inputs(target_id)
        assert len(pending) == (2 if batch else 1)
        assert all(item.created_by == ALICE for item in pending)
    factory_reads = [
        statement
        for statement in statements[off_after:]
        if any(table in statement.lower() for table in ("factory_", *FACTORY_TABLES))
    ]
    print("FACTORY_OFF_STATEMENTS", factory_scope, direct_share, len(statements), factory_reads)
    assert factory_reads == []


@pytest.fixture(autouse=True)
def orchestration_environment(monkeypatch, request, tmp_path):
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    features = getattr(request, "param", None)
    monkeypatch.setenv("OMNIGENT_FEATURES", features or "")
    return features


@pytest.fixture
def auth_app(runtime_init, db_uri, tmp_path, request, startup_permissions):
    """The shared sandbox app; an indirect parameter gives it ``create_app`` options."""
    return _auth_app(db_uri, tmp_path, startup_permissions, **getattr(request, "param", {}))


@pytest.fixture
async def peers(auth_client, auth_app, db_uri, monkeypatch):
    source = await _create_session_as(auth_client, "", "alice")
    target = await _create_session_as(auth_client, "", "alice")
    headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    auth_client.headers.update(headers)
    captured = _stub_late_runner_bind(monkeypatch)
    return source, target, captured


async def _send(client, source, target, message="Please inspect the PR"):
    return json.loads(
        await execute_tool(
            tool_name="sys_session_message",
            arguments=json.dumps({"session_id": target["id"], "message": message}),
            server_client=client,
            conversation_id=source["id"],
        )
    )


@pytest.mark.parametrize("policy_denied", [False, True])
@pytest.mark.parametrize(
    "orchestration_environment",
    [None, "", "usage_page", "peer_session_messaging", "-session_orchestration"],
    indirect=True,
)
async def test_private_sender_can_message_shared_receiver(
    auth_client, peers, db_uri, monkeypatch, policy_denied, orchestration_environment
):
    from omnigent.server.routes.sessions import routes_events

    source, target, captured = peers
    # The server snapshot is already built; leave the runner at its default.
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", target["id"], LEVEL_READ)
    if policy_denied:

        async def deny_task(*args, **kwargs):
            return {"verdict": "deny", "reason": "Task needs approval"}

        monkeypatch.setattr(routes_events, "_evaluate_input_policy", deny_task)
    result = await _send(auth_client, source, target)
    if orchestration_environment == "-session_orchestration":
        assert "Session orchestration is disabled" in result["detail"]
        assert not captured.get("posts")
        return
    if policy_denied:
        assert "Task needs approval" in result["error"]
        assert result["denied"] is True and result["queued"] is False
        assert not captured.get("posts")
        return
    assert result.get("queued") is True, result
    assert "Please inspect the PR" in json.dumps(captured)
    items = await auth_client.get(f"/v1/sessions/{target['id']}/items")
    assert f"[Message from session {source['id']}]" in items.text
    assert '"created_by":"alice"' in items.text
    store = SqlAlchemyConversationStore(db_uri)
    assert store.get_conversation(target["id"]).parent_conversation_id is None
    assert store.get_conversation(source["id"]).parent_conversation_id is None


@pytest.mark.parametrize(
    ("case", "accepted", "expected"),
    [
        pytest.param("edit", True, None, id="edit"),
        pytest.param("manage", True, None, id="manage"),
        pytest.param("inherited_only", False, "not owned or available", id="inherited-only"),
        pytest.param("read", False, "needs edit permission", id="read"),
        pytest.param("none", False, "Conversation not found", id="none"),
        pytest.param("public_edit", False, "needs edit permission", id="public_edit"),
        pytest.param("closed_edit", False, "is closed", id="closed_edit"),
        pytest.param("archived_edit", False, "is archived", id="archived_edit"),
        pytest.param("child_of_edit_parent", True, None, id="child_of_edit_parent"),
        pytest.param("side_chat_edit", True, None, id="side_chat_edit"),
        pytest.param(
            "side_chat_source_edit_only",
            False,
            "Conversation not found",
            id="side_chat_source_edit_only",
        ),
    ],
)
async def test_edit_granted_destination_accepts_messages(
    case, accepted, expected, auth_client, peers, db_uri, monkeypatch
):
    source, _, captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.ensure_user("__public__")
    target = await _create_session_as(auth_client, "", "bob")
    destination = target
    if case == "manage":
        permissions.grant("alice", target["id"], LEVEL_MANAGE)
    elif case == "inherited_only":
        permissions.grant("alice", target["id"], LEVEL_EDIT)
        get_direct = SqlAlchemyPermissionStore.get_direct

        def direct_grant(store, user_id, conversation_id):
            if user_id == "alice" and conversation_id == target["id"]:
                return None
            return get_direct(store, user_id, conversation_id)

        monkeypatch.setattr(SqlAlchemyPermissionStore, "get_direct", direct_grant)
    elif case == "read":
        permissions.grant("alice", target["id"], LEVEL_READ)
    elif case == "public_edit":
        permissions.grant("__public__", target["id"], LEVEL_EDIT)
    elif case in {"closed_edit", "archived_edit"}:
        permissions.grant("alice", target["id"], LEVEL_EDIT)
        store = SqlAlchemyConversationStore(db_uri)
        if case == "closed_edit":
            store.set_labels(target["id"], {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
        else:
            store.update_conversation(target["id"], archived=True)
    elif case == "child_of_edit_parent":
        permissions.grant("alice", target["id"], LEVEL_EDIT)
        response = await auth_client.post(
            "/v1/sessions",
            headers={"X-Forwarded-Email": "bob"},
            json={"agent_id": target["agent_id"], "parent_session_id": target["id"]},
        )
        assert response.status_code == 201, response.text
        destination = response.json()
    elif case in {"side_chat_edit", "side_chat_source_edit_only"}:
        response = await auth_client.post(
            f"/v1/sessions/{target['id']}/fork",
            headers={"X-Forwarded-Email": "bob"},
            json={"side_chat": True},
        )
        assert response.status_code == 201, response.text
        destination = response.json()
        if case == "side_chat_edit":
            permissions.grant("alice", destination["id"], LEVEL_EDIT)
        else:
            permissions.grant("alice", target["id"], LEVEL_EDIT)
    elif case == "edit":
        permissions.grant("alice", target["id"], LEVEL_EDIT)
    # "none" holds no grant on the destination.
    captured.clear()
    result = await _send(auth_client, source, destination)
    if accepted:
        assert result.get("queued") is True, result
        assert "Please inspect the PR" in json.dumps(captured)
        items = await auth_client.get(f"/v1/sessions/{destination['id']}/items")
        assert f"[Message from session {source['id']}]" in items.text
    else:
        assert result.get("queued") is not True, result
        # The route's own edit check refuses read-only, ungranted and
        # public-only callers before the orchestration check runs; a closed
        # or archived destination passes it and is named by that check.
        assert expected in result["detail"], result
        assert not captured.get("posts")


async def test_message_long_enough_for_automation_instructions_is_delivered(auth_client, peers):
    source, target, _ = peers
    # A message at the limit, as an automation sends with long instructions and a large item.
    message = "Long task " + "a" * (SESSION_MESSAGE_MAX_CHARS - len("Long task "))
    result = await _send(auth_client, source, target, message)
    assert result.get("queued") is True, result
    items = await auth_client.get(f"/v1/sessions/{target['id']}/items")
    assert f"[Message from session {source['id']}]\\n{message}" in items.text


@pytest.mark.parametrize("runner_features", [None, "peer_session_messaging"])
async def test_server_can_disable_peer_messaging(
    auth_client, auth_app, peers, monkeypatch, runner_features
):
    source, target, captured = peers
    auth_app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "-peer_session_messaging"}
    )
    if runner_features is not None:
        monkeypatch.setenv(FEATURES_ENV_VAR, runner_features)
    result = await _send(auth_client, source, target)
    assert "Messaging other sessions is disabled" in result["detail"], result
    assert not captured.get("posts")


@pytest.mark.parametrize(
    ("auth_app", "pinned", "alias"),
    [
        ({}, False, False),
        ({"peer_session_messaging": False}, True, False),
        ({"peer_session_messaging": lambda: False}, True, False),
        ({"peer_session_messaging": False}, True, True),
        ({"peer_session_messaging": lambda: False}, True, True),
    ],
    ids=["unpinned", "pinned", "pinned-callable", "lead-pinned", "lead-pinned-callable"],
    indirect=["auth_app"],
)
async def test_deployment_pin_overrides_admin_peer_messaging_setting(
    auth_client, peers, pinned, alias
):
    source, target, captured = peers
    write_peer_session_messaging_override(True)
    result = await _send(auth_client, source, {"id": "lead"} if alias else target)
    if pinned:
        assert "Messaging other sessions is disabled" in result["detail"], result
        assert not captured.get("posts")
    else:
        assert result.get("queued") is True, result


async def test_admin_can_disable_and_restore_peer_messaging(auth_client, peers, db_uri):
    source, target, captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("admin", is_admin=True)
    admin_headers = {"X-Forwarded-Email": "admin"}
    for enabled in (False, True):
        response = await auth_client.put(
            "/v1/sharing",
            headers=admin_headers,
            json={"peer_session_messaging": enabled},
        )
        assert response.status_code == 200, response.text
        captured.clear()
        result = await _send(auth_client, source, target)
        if enabled:
            assert result.get("queued") is True, result
        else:
            assert "Messaging other sessions is disabled" in result["detail"]
            assert not captured.get("posts")


async def test_runner_is_trusted_for_other_owned_sessions_it_hosts(auth_client, peers, db_uri):
    source, target, _ = peers
    sibling = await _create_session_as(auth_client, "", "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_runner_id(sibling["id"], store.get_conversation(source["id"]).runner_id)
    assert (await _send(auth_client, sibling, target)).get("queued") is True
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", sibling["id"], LEVEL_EDIT)
    assert (await _send(auth_client, sibling, target)).get("queued") is True


@pytest.mark.parametrize("batch", [False, True])
async def test_peer_message_tracks_runner_startup(auth_client, peers, monkeypatch, batch):
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions import orchestration

    source, target, _ = peers
    started = []

    async def observe_startup(*args, **kwargs):
        started.append(orchestration._session_is_starting(target["id"]))

    monkeypatch.setattr(sessions, "_ensure_runner_relay_ready", observe_startup)
    event = {"type": "session_message", "data": {"message": "Start"}}
    response = await auth_client.post(
        f"/v1/sessions/{target['id']}/events",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json=[event] if batch else event,
    )
    assert response.status_code == 202, response.text
    assert started == [True]
    assert not orchestration._dispatch_in_flight.get(target["id"])


@pytest.mark.parametrize(
    "condition",
    [
        "flag_off",
        "other_owner",
        "admin",
        "missing_binding",
        "wrong_binding",
        "self",
        "blank",
        "oversize",
        "missing_source",
    ],
)
async def test_refusal_before_delivery(condition, auth_client, auth_app, peers, db_uri):
    source, target, captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    if condition == "flag_off":
        auth_app.state.feature_flags = FeatureFlags()
    if condition in {"other_owner", "admin"}:
        other = await _create_session_as(auth_client, "", "bob")
        target = other
        if condition == "admin":
            # Admin rights alone do not open another owner's session.
            permissions.set_admin("alice", True)
    if condition == "missing_binding":
        del auth_client.headers[RUNNER_TUNNEL_TOKEN_HEADER]
    if condition == "wrong_binding":
        auth_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = "wrong"
    if condition == "self":
        target = source
    captured.clear()
    response = await auth_client.post(
        f"/v1/sessions/{target['id']}/events",
        headers={}
        if condition == "missing_source"
        else {ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json={
            "type": "session_message",
            "data": {
                "message": {
                    "blank": " ",
                    "oversize": "a" * (SESSION_MESSAGE_MAX_CHARS + 1),
                }.get(condition, "DO_NOT_DELIVER")
            },
        },
    )
    # A destination the caller cannot see at all is a 404 from the route's
    # own access check, before the orchestration check runs.
    expected_statuses = {404} if condition == "other_owner" else {400, 403}
    assert response.status_code in expected_statuses, response.text
    assert not captured.get("posts")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        pytest.param(
            "archived",
            "Session {receiver} is archived; unarchive it or use another session",
            id="archived",
        ),
        pytest.param("closed", "Session {receiver} is closed; use another session", id="closed"),
        pytest.param(
            "archived_parent",
            "Session {receiver} belongs to an archived session; "
            "unarchive that session or use another one",
            id="archived_parent",
        ),
        pytest.param(
            "closed_parent",
            "Session {receiver} belongs to a closed session; use another session",
            id="closed_parent",
        ),
        pytest.param(
            "archived_sender",
            "Session {sender} is archived; unarchive it or use another session",
            id="archived_sender",
        ),
        pytest.param(
            "archived_other_owner",
            "Session {receiver} is archived; unarchive it or use another session",
            id="archived_other_owner",
        ),
    ],
)
async def test_archived_or_closed_session_refusal_says_why(
    state, expected, auth_client, peers, db_uri
):
    source, receiver, captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    if state in {"archived_parent", "closed_parent"}:
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": receiver["agent_id"], "parent_session_id": receiver["id"]},
        )
        assert response.status_code == 201, response.text
        if state == "archived_parent":
            store.update_conversation(receiver["id"], archived=True)
        else:
            store.set_labels(receiver["id"], {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
        receiver = response.json()
    elif state == "archived_other_owner":
        receiver = await _create_session_as(auth_client, "", "bob")
        SqlAlchemyPermissionStore(db_uri).grant("alice", receiver["id"], LEVEL_EDIT)
        store.update_conversation(receiver["id"], archived=True)
    elif state == "closed":
        store.set_labels(receiver["id"], {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    else:
        archived = source if state == "archived_sender" else receiver
        store.update_conversation(archived["id"], archived=True)
    captured.clear()
    response = await auth_client.post(
        f"/v1/sessions/{receiver['id']}/events",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json={"type": "session_message", "data": {"message": "DO_NOT_DELIVER"}},
    )
    assert response.status_code == 403, response.text
    assert expected.format(sender=source["id"], receiver=receiver["id"]) in response.text
    assert not captured.get("posts")


@pytest.mark.parametrize("manager_kind", ["root", "child", "side_chat"])
async def test_view_only_sharing_keeps_new_controls(auth_client, peers, db_uri, manager_kind):
    source, target, captured = peers
    manager = source
    if manager_kind != "root":
        response = await auth_client.post(
            f"/v1/sessions/{source['id']}/fork" if manager_kind == "side_chat" else "/v1/sessions",
            json={"side_chat": True}
            if manager_kind == "side_chat"
            else {"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        assert response.status_code == 201, response.text
        manager = response.json()
        if manager_kind == "side_chat":
            _bind_runner(db_uri, manager["id"])
    permissions = SqlAlchemyPermissionStore(db_uri)
    for viewer in ("bob", "__public__"):
        permissions.ensure_user(viewer)
        permissions.grant(viewer, source["id"], LEVEL_READ)
        if manager_kind == "side_chat":
            permissions.grant(viewer, manager["id"], LEVEL_READ)
    captured.clear()
    assert (await _send(auth_client, manager, target)).get("queued") is True
    assert "Please inspect the PR" in json.dumps(captured)
    # Upgrading a viewer to edit no longer blocks the same controls.
    permissions.grant("bob", source["id"], LEVEL_EDIT)
    captured.clear()
    assert (await _send(auth_client, manager, target)).get("queued") is True
    assert "Please inspect the PR" in json.dumps(captured)


async def test_editor_beyond_first_grant_page_does_not_block_controls(auth_client, peers, db_uri):
    source, target, captured = peers
    permissions = SqlAlchemyPermissionStore(db_uri)
    for index in range(100):
        permissions.ensure_user(f"viewer-{index:03d}")
        permissions.grant(f"viewer-{index:03d}", source["id"], LEVEL_READ)
    assert (await _send(auth_client, source, target)).get("queued") is True
    metadata = {"agent_id": source["agent_id"], "sibling_source_id": source["id"]}
    assert (await auth_client.post("/v1/sessions", json=metadata)).status_code == 201
    permissions.ensure_user("zed")
    permissions.grant("zed", source["id"], LEVEL_EDIT)
    _, cursor = permissions.list_for_session(source["id"])
    assert cursor is not None
    captured.clear()
    assert (await _send(auth_client, source, target)).get("queued") is True
    assert "Please inspect the PR" in json.dumps(captured)
    assert (await auth_client.post("/v1/sessions", json=metadata)).status_code == 201


async def test_disabling_peer_messaging_during_startup_blocks_delivery(
    auth_client, peers, monkeypatch
):
    from omnigent.server.routes import sessions

    source, target, captured = peers

    async def disable_while_starting(*args, **kwargs):
        write_peer_session_messaging_override(False)

    monkeypatch.setattr(sessions, "_ensure_runner_relay_ready", disable_while_starting)
    result = await _send(auth_client, source, target)
    assert "error" in result, result
    assert not any("/events" in path for path, _ in captured.get("posts", []))
    items = await auth_client.get(f"/v1/sessions/{target['id']}/items")
    assert "Please inspect" not in items.text


async def test_child_is_not_blocked_by_source_sharing(auth_client, peers, db_uri):
    source, target, captured = peers
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "parent_session_id": source["id"],
        },
    )
    assert response.status_code == 201, response.text
    child = response.json()
    assert (await _send(auth_client, child, target)).get("queued") is True
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", source["id"], LEVEL_EDIT)
    captured.clear()
    assert (await _send(auth_client, child, target)).get("queued") is True
    assert "Please inspect the PR" in json.dumps(captured)


async def test_codex_side_chat_messages_its_main_chat_as_itself(auth_client, peers, db_uri):
    source, _target, captured = peers
    SqlAlchemyConversationStore(db_uri).set_labels(
        source["id"], {WRAPPER_LABEL_KEY: "codex-native-ui"}
    )
    created = await auth_client.post(
        f"/v1/sessions/{source['id']}/events",
        json={
            "type": "external_codex_subagent_start",
            "data": {"thread_id": "thread-side", "agent_nickname": "Side chat"},
        },
    )
    assert created.status_code == 202, created.text
    side_chat = {"id": created.json()["child_session_id"]}

    refused = await _send(auth_client, source, source, "Side chat summary")
    assert refused["delivery"] == "refused"
    assert "Choose another session" in refused["detail"]
    assert "Side chat summary" not in json.dumps(captured)
    delivered = await _send(auth_client, side_chat, source, "Side chat summary")
    assert delivered.get("queued") is True, delivered
    assert f"[Message from session {side_chat['id']}]\\nSide chat summary" in json.dumps(captured)


@pytest.mark.parametrize("descendant", ["side_chat", "nested_side_chat", "child"])
@pytest.mark.parametrize("share", ["source", "side_chat"])
async def test_side_chat_is_not_blocked_by_sharing(
    auth_client, peers, db_uri, monkeypatch, descendant, share
):
    source, target, captured = peers
    response = await auth_client.post(
        f"/v1/sessions/{source['id']}/fork", json={"side_chat": True}
    )
    assert response.status_code == 201, response.text
    side = response.json()
    _bind_runner(db_uri, side["id"])
    manager = side
    if descendant != "side_chat":
        response = await auth_client.post(
            f"/v1/sessions/{side['id']}/fork"
            if descendant == "nested_side_chat"
            else "/v1/sessions",
            json={"side_chat": True}
            if descendant == "nested_side_chat"
            else {"agent_id": side["agent_id"], "parent_session_id": side["id"]},
        )
        assert response.status_code == 201, response.text
        manager = response.json()
        if descendant == "nested_side_chat":
            _bind_runner(db_uri, manager["id"])
    assert (await _send(auth_client, manager, target)).get("queued") is True
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    shared_id = source["id"] if share == "source" else side["id"]
    permissions.grant("bob", shared_id, LEVEL_EDIT)
    captured.clear()
    assert (await _send(auth_client, manager, target)).get("queued") is True
    assert "Please inspect the PR" in json.dumps(captured)
    # A side chat still launches through its source, and the launch grants no one else access.
    from omnigent.server.routes.sessions import routes_core

    async def launch(**_kwargs):
        return None

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    before_grants = permissions.list_for_user("bob")
    launched = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": side["agent_id"], "placement": "managed"}),
            server_client=auth_client,
            conversation_id=manager["id"],
        )
    )
    assert "error" not in launched, launched
    assert permissions.list_for_user("bob") == before_grants
    history = await auth_client.get(f"/v1/sessions/{manager['id']}/items")
    assert history.status_code == 200, history.text
    _bind_runner(db_uri, target["id"])
    assert (await _send(auth_client, target, manager)).get("queued") is True
    permissions.revoke("bob", shared_id)
    assert (await _send(auth_client, manager, target)).get("queued") is True


@pytest.mark.parametrize("side_state", ["live", "archived", "closed"])
@pytest.mark.parametrize("source_link", ["missing", "cycle", "absent", "foreign"])
async def test_side_chat_requires_resolvable_source(
    auth_client, peers, db_uri, source_link, side_state
):
    source, target, captured = peers
    response = await auth_client.post(
        f"/v1/sessions/{source['id']}/fork", json={"side_chat": True}
    )
    assert response.status_code == 201, response.text
    side = response.json()
    _bind_runner(db_uri, side["id"])
    store = SqlAlchemyConversationStore(db_uri)
    if source_link == "absent":
        store.delete_label(side["id"], SIDE_CHAT_SOURCE_LABEL_KEY)
    else:
        if source_link == "foreign":
            linked = (await _create_session_as(auth_client, "", "bob"))["id"]
        else:
            linked = side["id"] if source_link == "cycle" else uuid4().hex
        store.set_labels(side["id"], {SIDE_CHAT_SOURCE_LABEL_KEY: linked})
    # Unarchiving wouldn't make the side chat usable, so its state isn't reported.
    if side_state == "archived":
        store.update_conversation(side["id"], archived=True)
    elif side_state == "closed":
        store.set_labels(side["id"], {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    captured.clear()
    assert (
        "Session is not owned or available" in (await _send(auth_client, side, target))["detail"]
    )
    assert not captured.get("posts")

    nested = await auth_client.post(
        "/v1/sessions", json={"agent_id": source["agent_id"], "sibling_source_id": side["id"]}
    )
    assert nested.status_code == 403, nested.text
    assert store.get_conversation(side["id"]).family_id is None


@pytest.mark.parametrize("execution_target", ["connected_host", "managed_sandbox"])
@pytest.mark.parametrize("full_fork", [False, True])
async def test_scheduled_origin_allows_new_controls_children_and_reads(
    auth_client, auth_app, peers, db_uri, monkeypatch, execution_target, full_fork
):
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.scheduled.fire import FireDeps, build_on_fire
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.polling import poll_until_async

    source, target, captured = peers
    conversations = SqlAlchemyConversationStore(db_uri)
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid4().hex,
        name="Scheduled worker",
        prompt="Ordinary scheduled work",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=source["agent_id"],
        timezone="UTC",
        execution_target=execution_target,
        host_id=uuid4().hex,
        workspace="/tmp",
    )
    labels_at_launch = []

    async def launch(session, task):
        labels_at_launch.append(session.labels)

    on_fire = build_on_fire(
        FireDeps(
            scheduled_task_store=schedules,
            agent_store=auth_app.state.agent_store,
            conversation_store=conversations,
            permission_store=SqlAlchemyPermissionStore(db_uri),
            host_store=auth_app.state.host_store,
            host_registry=auth_app.state.host_registry,
            sandbox_config=auth_app.state.sandbox_config,
        ),
        launch_dispatch=launch,
    )
    assert await on_fire(0, task.id)
    # The last-run stamp precedes the run insert. Wait for the row so deleting
    # the schedule cannot race with the background fire recreating its history.
    await poll_until_async(lambda: schedules.list_runs(task.id)[0], timeout_s=5)
    scheduled_id = schedules.get(task.id).last_run_conversation_id
    assert labels_at_launch[0][SCHEDULED_TASK_ORIGIN_LABEL_KEY] == task.id
    schedules.delete(task.id)
    assert schedules.list_runs(task.id)[0] == []

    if full_fork:
        response = await auth_client.post(f"/v1/sessions/{scheduled_id}/fork", json={})
        assert response.status_code == 201, response.text
        scheduled_id = response.json()["id"]
        assert (
            conversations.get_conversation(scheduled_id).labels[SCHEDULED_TASK_ORIGIN_LABEL_KEY]
            == task.id
        )

    # Managed creation succeeds now; record its launch instead of provisioning.
    launched_by = []

    async def launch(**kwargs):
        launched_by.append(kwargs["owner"])

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    scheduled = {"id": scheduled_id}
    auth_client.headers.update(_bind_runner(db_uri, scheduled_id))
    for depth in range(3):
        captured.clear()
        # A scheduled run, its forks and children message the owner's sessions
        # like any private session they own.
        result = await _send(auth_client, scheduled, target)
        assert result.get("queued") is True, result
        assert "Please inspect the PR" in json.dumps(captured)
        for placement in ("same_host", "managed"):
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_create",
                    arguments=json.dumps({"agent_id": source["agent_id"], "placement": placement}),
                    server_client=auth_client,
                    conversation_id=scheduled["id"],
                )
            )
            if placement == "managed":
                assert result.get("conversation_id"), result
            else:
                # Same-host placement needs a live host this test does not
                # register; it must not fail on the scheduled origin.
                assert result.get("error") != "access_denied", result
        history = json.loads(
            await execute_tool(
                tool_name="sys_session_get_history",
                arguments=json.dumps({"conversation_id": target["id"]}),
                server_client=auth_client,
                conversation_id=scheduled["id"],
            )
        )
        assert "error" not in history, history
        # Ordinary child creation retains its existing authorization and parentage.
        if depth < 2:
            response = await auth_client.post(
                "/v1/sessions",
                json={"agent_id": source["agent_id"], "parent_session_id": scheduled["id"]},
            )
            assert response.status_code == 201, response.text
            scheduled = response.json()

    await poll_until_async(lambda: len(launched_by) == 3, timeout_s=5)
    assert launched_by == ["alice"] * 3
    for labels in (
        {SCHEDULED_TASK_ORIGIN_LABEL_KEY: ""},
        {SCHEDULED_TASK_ORIGIN_LABEL_KEY: "other"},
    ):
        response = await auth_client.patch(f"/v1/sessions/{scheduled_id}", json={"labels": labels})
        assert response.status_code == 400, response.text
        response = await auth_client.post(
            "/v1/sessions", json={"agent_id": source["agent_id"], "labels": labels}
        )
        assert response.status_code == 400, response.text
    response = await auth_client.patch(f"/v1/sessions/{scheduled_id}", json={"labels": {}})
    assert response.status_code == 200, response.text
    assert (
        conversations.get_conversation(scheduled_id).labels[SCHEDULED_TASK_ORIGIN_LABEL_KEY]
        == task.id
    )


@pytest.mark.parametrize(
    (
        "permission_mode",
        "scheduled_origin",
        "run_status",
        "worker_config",
        "launch_args",
        "labels",
    ),
    [
        pytest.param(
            "approve-for-me",
            True,
            "running",
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            {},
            id="running-run",
        ),
        # A claimed run records its session while starting, before the prompt is sent.
        pytest.param(
            "approve-for-me",
            True,
            "starting",
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            {},
            id="starting-run",
        ),
        # A fork keeps the origin label but isn't the run.
        pytest.param("approve-for-me", True, None, None, None, {}, id="fork"),
        pytest.param("approve-for-me", True, "succeeded", None, None, {}, id="finished-run"),
        pytest.param("approve-for-me", False, "running", None, None, {}, id="no-origin"),
        pytest.param(None, True, "running", None, None, {}, id="no-mode"),
        # The automation's own mode wins over a permissive worker spec...
        pytest.param("default", True, "running", {"yolo": True}, None, {}, id="default-over-spec"),
        # ...which still applies when the automation sets no mode.
        pytest.param(
            None,
            True,
            "running",
            {"yolo": True},
            ["--dangerously-bypass-approvals-and-sandbox"],
            {},
            id="spec-without-mode",
        ),
        pytest.param(
            "bypass",
            True,
            "running",
            None,
            None,
            {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"},
            id="bypass-label",
        ),
    ],
)
async def test_scheduled_origin_workers_use_the_automation_permission_mode(
    auth_client,
    auth_app,
    peers,
    db_uri,
    monkeypatch,
    permission_mode,
    scheduled_origin,
    run_status,
    worker_config,
    launch_args,
    labels,
):
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    source, _target, _captured = peers
    worker_agent_id = await _upload_native_worker(auth_client, **(worker_config or {}))
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid4().hex,
        name="Trigger watcher",
        prompt="Start a worker for each new item",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=worker_agent_id,
        timezone="UTC",
        execution_target="managed_sandbox",
        permission_mode=permission_mode,
    )
    monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules)
    conversations = SqlAlchemyConversationStore(db_uri)
    if scheduled_origin:
        conversations.set_labels(source["id"], {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})
    if run_status is not None:
        schedules.create_run(
            uuid4().hex,
            task.id,
            run_status,
            scheduled_at=1,
            conversation_id=source["id"],
            fired_at=1,
        )

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": worker_agent_id, "placement": "managed"}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = conversations.get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == launch_args
    for key, value in labels.items():
        assert worker.labels.get(key) == value
    assert worker.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == labels.get(
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY
    )


@pytest.mark.parametrize("scheduled_origin", [False, True], ids=["agent-made", "automation"])
async def test_a_worker_ignores_a_request_for_automatic_review(
    auth_client, auth_app, peers, db_uri, monkeypatch, scheduled_origin
):
    """A session an agent or its automation starts keeps its own permission rules."""
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    source, _target, _captured = peers
    worker_agent_id = await _upload_native_worker(auth_client)
    conversations = SqlAlchemyConversationStore(db_uri)
    if scheduled_origin:
        schedules = SqlAlchemyScheduledTaskStore(db_uri)
        task = schedules.create(
            scheduled_task_id=uuid4().hex,
            name="Trigger watcher",
            prompt="Start a worker for each new item",
            rrule="FREQ=HOURLY",
            user_id="alice",
            agent_id=worker_agent_id,
            timezone="UTC",
            execution_target="managed_sandbox",
        )
        monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules)
        conversations.set_labels(source["id"], {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    created = await auth_client.post(
        "/v1/sessions/orchestrated",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
        json={"agent_id": worker_agent_id, "host_type": "managed", "automatic_approval": True},
    )

    assert created.status_code == 201, created.text
    worker = conversations.get_conversation(created.json()["id"])
    assert worker is not None
    assert worker.terminal_launch_args is None


@pytest.mark.parametrize(
    ("automation_mode", "requested_mode", "launch_args"),
    [
        # Even the harness default, when the call names it, wins over the automation's mode.
        pytest.param("approve-for-me", "default", None, id="requested-default"),
        # A call can't name a bypass, but its gated mode still replaces the automation's.
        pytest.param(
            "bypass",
            "approve-for-me",
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="requested-over-bypass",
        ),
    ],
)
async def test_requested_permission_mode_wins_over_the_automation_mode(
    auth_client,
    auth_app,
    peers,
    db_uri,
    monkeypatch,
    automation_mode,
    requested_mode,
    launch_args,
):
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    source, _target, _captured = peers
    worker_agent_id = await _upload_native_worker(auth_client)
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid4().hex,
        name="Trigger watcher",
        prompt="Start a worker for each new item",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=worker_agent_id,
        timezone="UTC",
        execution_target="managed_sandbox",
        permission_mode=automation_mode,
    )
    monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules)
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_labels(source["id"], {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id})
    schedules.create_run(
        uuid4().hex, task.id, "running", scheduled_at=1, conversation_id=source["id"], fired_at=1
    )

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": worker_agent_id,
                    "placement": "managed",
                    "permission_mode": requested_mode,
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = conversations.get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == launch_args
    assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in worker.labels


async def test_worker_started_before_a_legacy_run_is_recorded_uses_the_automation_mode(
    auth_client, auth_app, peers, db_uri, monkeypatch, tmp_path
):
    """A legacy fire sends the prompt before writing its run row; workers the turn
    starts first still get the automation's mode."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.scheduled.fire import FireDeps, build_on_fire
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.polling import poll_until_async

    worker_agent_id = await _upload_native_worker(auth_client)
    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid4().hex,
        name="Trigger watcher",
        prompt="Start a worker for each new item",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=worker_agent_id,
        timezone="UTC",
        execution_target="connected_host",
        host_id=uuid4().hex,
        workspace="/tmp",
        permission_mode="approve-for-me",
    )
    monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules)
    conversations = SqlAlchemyConversationStore(db_uri)

    async def managed_launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", managed_launch)
    workers = []

    async def dispatch(session, task):
        # The run's turn is already going, and no run row exists yet.
        assert schedules.list_runs(task.id)[0] == []
        auth_client.headers.update(_bind_runner(db_uri, session.id))
        workers.append(
            json.loads(
                await execute_tool(
                    tool_name="sys_session_create",
                    arguments=json.dumps({"agent_id": worker_agent_id, "placement": "managed"}),
                    server_client=auth_client,
                    conversation_id=session.id,
                )
            )
        )

    on_fire = build_on_fire(
        FireDeps(
            scheduled_task_store=schedules,
            agent_store=auth_app.state.agent_store,
            conversation_store=conversations,
            permission_store=SqlAlchemyPermissionStore(db_uri),
            host_store=auth_app.state.host_store,
            host_registry=auth_app.state.host_registry,
            sandbox_config=auth_app.state.sandbox_config,
            agent_cache=AgentCache(
                artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
                cache_dir=tmp_path / "fire-cache",
            ),
        ),
        launch_dispatch=dispatch,
    )
    assert await on_fire(0, task.id)
    await poll_until_async(lambda: schedules.list_runs(task.id)[0], timeout_s=5)
    assert len(workers) == 1 and workers[0].get("conversation_id"), workers
    worker = conversations.get_conversation(workers[0]["conversation_id"])
    assert worker.terminal_launch_args == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]


def _shared_automation(auth_app, db_uri, monkeypatch, agent_id, grantees, **fields):
    """Alice's automation, shared at Read with *grantees*, with managed launches stubbed."""
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    schedules = SqlAlchemyScheduledTaskStore(db_uri)
    task = schedules.create(
        scheduled_task_id=uuid4().hex,
        name="Shared watcher",
        prompt="Start a worker for each new item",
        rrule="FREQ=HOURLY",
        user_id="alice",
        agent_id=agent_id,
        timezone="UTC",
        execution_target="managed_sandbox",
        **fields,
    )
    monkeypatch.setattr(auth_app.state, "scheduled_task_store", schedules)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for grantee in grantees:
        permissions.ensure_user(grantee)
        permissions.grant_for_scheduled_task(grantee, task.id, LEVEL_READ)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    return task


def _as_run_session(db_uri, session_id, task, grantees):
    """Label *session_id* as *task*'s run session and share it with *grantees*, as runs do."""
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id,
        {SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id, SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run"},
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for grantee in grantees:
        permissions.grant(grantee, session_id, LEVEL_READ)


async def _launch_worker(auth_client, agent_id, launcher_id, placement="managed", **arguments):
    return json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": agent_id, "placement": placement, **arguments}),
            server_client=auth_client,
            conversation_id=launcher_id,
        )
    )


def _session_levels(db_uri, session_id):
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_session(session_id)
    return {grant.user_id: grant.level for grant in grants}


_ASK_POLICY = ScheduledTaskPolicy("ask", "omnigent.policies.builtins.safety.ask_on_os_tools")


def _keeps_policies_on(db_uri, session_id, task):
    """Label *session_id* as one *task* set its policies on, as a run does first."""
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {SCHEDULED_TASK_POLICIES_LABEL_KEY: task.id}
    )


def _automation_policies_on(auth_app, monkeypatch):
    monkeypatch.setattr(
        auth_app.state,
        "feature_flags",
        FeatureFlags(
            auth_app.state.feature_flags.enabled_features | {Feature.AUTOMATION_POLICIES}
        ),
    )


@pytest.mark.parametrize("launcher_is", ["a_run_session", "a_session_picked_to_continue"])
async def test_launches_from_a_run_tree_get_the_automations_policies(
    auth_client, auth_app, peers, db_uri, monkeypatch, launcher_is
):
    source, _target, _captured = peers
    task = _shared_automation(
        auth_app, db_uri, monkeypatch, source["agent_id"], [], policies=(_ASK_POLICY,)
    )
    # A session its owner picked has no run labels; a run names the automation on
    # either kind when it sets the policies.
    if launcher_is == "a_run_session":
        _as_run_session(db_uri, source["id"], task, [])
    _keeps_policies_on(db_uri, source["id"], task)
    _automation_policies_on(auth_app, monkeypatch)
    policies = SqlAlchemyPolicyStore(db_uri)
    monkeypatch.setattr(auth_app.state, "policy_store", policies)

    conversations = SqlAlchemyConversationStore(db_uri)
    launcher = source["id"]
    # From the automation's session, then from a session it launched.
    for _depth in range(2):
        result = await _launch_worker(auth_client, source["agent_id"], launcher)
        assert result.get("conversation_id"), result
        worker_id = result["conversation_id"]
        assert [
            (policy.name, policy.handler, policy.enabled)
            for policy in policies.list_for_session(worker_id)
        ] == [(_ASK_POLICY.name, _ASK_POLICY.handler, True)]
        # Named on each launched session, shared with the automation's grantees or not,
        # so the sessions it launches are given the policies too.
        worker = conversations.get_conversation(worker_id)
        assert worker.labels[SCHEDULED_TASK_POLICIES_LABEL_KEY] == task.id
        auth_client.headers.update(_bind_runner(db_uri, worker_id))
        launcher = worker_id


async def test_a_launch_from_a_deleted_automations_run_still_gets_its_policies(
    auth_client, auth_app, peers, db_uri, monkeypatch
):
    source, _target, _captured = peers
    task = _shared_automation(
        auth_app, db_uri, monkeypatch, source["agent_id"], [], policies=(_ASK_POLICY,)
    )
    _as_run_session(db_uri, source["id"], task, [])
    _keeps_policies_on(db_uri, source["id"], task)
    _automation_policies_on(auth_app, monkeypatch)
    policies = SqlAlchemyPolicyStore(db_uri)
    monkeypatch.setattr(auth_app.state, "policy_store", policies)
    # The automation is deleted while its run's session is still working.
    auth_app.state.scheduled_task_store.update(task.id, state="deleted")

    launcher = source["id"]
    # A deleted automation shares nothing, and its policies still pass down the launches.
    for _depth in range(2):
        result = await _launch_worker(auth_client, source["agent_id"], launcher)
        assert result.get("conversation_id"), result
        launcher = result["conversation_id"]
        assert [policy.name for policy in policies.list_for_session(launcher)] == [
            _ASK_POLICY.name
        ]
        auth_client.headers.update(_bind_runner(db_uri, launcher))


@pytest.mark.parametrize(
    "failure",
    ["policies_cannot_be_set", "feature_off", "feature_off_from_a_sub_agent"],
)
async def test_a_launch_that_cannot_get_the_automations_policies_starts_no_session(
    auth_client, auth_app, peers, db_uri, monkeypatch, failure
):
    source, _target, _captured = peers
    task = _shared_automation(
        auth_app, db_uri, monkeypatch, source["agent_id"], [], policies=(_ASK_POLICY,)
    )
    _as_run_session(db_uri, source["id"], task, [])
    _keeps_policies_on(db_uri, source["id"], task)
    if not failure.startswith("feature_off"):
        _automation_policies_on(auth_app, monkeypatch)
    if failure == "policies_cannot_be_set":
        monkeypatch.setattr(auth_app.state, "policy_store", None)
    else:
        monkeypatch.setattr(auth_app.state, "policy_store", SqlAlchemyPolicyStore(db_uri))
    launcher = source["id"]
    if failure == "feature_off_from_a_sub_agent":
        # A sub-agent carries no label of its own: only its root, which the ownership
        # check read for the launch, says it is guarded.
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        assert response.status_code == 201, response.text
        launcher = response.json()["id"]
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {session.id for session in conversations.list_conversations().data}

    result = await _launch_worker(auth_client, source["agent_id"], launcher)

    # Refused, not taken for a launch whose automation has no policies.
    assert not result.get("conversation_id"), result
    refusal = "until they are back on" if failure.startswith("feature_off") else "was not started"
    assert refusal in json.dumps(result), result
    assert {session.id for session in conversations.list_conversations().data} == before


@pytest.mark.parametrize("siblings_enabled", [True, False], ids=["sibling", "independent"])
async def test_launches_from_a_run_tree_are_shared_with_the_automation_grantees(
    auth_client, auth_app, peers, db_uri, monkeypatch, siblings_enabled
):
    source, _target, _captured = peers
    if not siblings_enabled:
        auth_app.state.feature_flags = FeatureFlags(
            auth_app.state.feature_flags.enabled_features - {Feature.SIBLING_SESSIONS}
        )
    task = _shared_automation(
        auth_app, db_uri, monkeypatch, source["agent_id"], ["bob", "carol"], notifications=False
    )
    _as_run_session(db_uri, source["id"], task, ["bob", "carol"])
    conversations = SqlAlchemyConversationStore(db_uri)

    launcher = source["id"]
    # From the run's session, then a session it launched, then a child of the next one.
    for depth in range(3):
        result = await _launch_worker(auth_client, source["agent_id"], launcher)
        assert result.get("conversation_id"), result
        worker = conversations.get_conversation(result["conversation_id"])
        assert worker.labels[SCHEDULED_TASK_LAUNCH_LABEL_KEY] == task.id
        # Notifications off mutes the sessions for the owner; grantees keep their own choice.
        assert {
            key: value for key, value in worker.labels.items() if key.startswith(MUTED_LABEL_KEY)
        } == {muted_label_key("alice"): "1"}
        assert _session_levels(db_uri, worker.id) == {
            "alice": LEVEL_OWNER,
            "bob": LEVEL_READ,
            "carol": LEVEL_READ,
        }
        assert worker.parent_conversation_id is None
        if siblings_enabled:
            assert worker.family_id == source["id"]
        else:
            assert worker.labels[CREATED_BY_SESSION_LABEL_KEY] == launcher
        auth_client.headers.update(_bind_runner(db_uri, worker.id))
        launcher = worker.id
        if depth == 1:
            response = await auth_client.post(
                "/v1/sessions",
                json={"agent_id": source["agent_id"], "parent_session_id": worker.id},
            )
            assert response.status_code == 201, response.text
            launcher = response.json()["id"]

    for value in (task.id, ""):
        labels = {SCHEDULED_TASK_LAUNCH_LABEL_KEY: value}
        response = await auth_client.post(
            "/v1/sessions", json={"agent_id": source["agent_id"], "labels": labels}
        )
        assert response.status_code == 400, response.text
        response = await auth_client.patch(f"/v1/sessions/{worker.id}", json={"labels": labels})
        assert response.status_code == 400, response.text
    assert conversations.get_conversation(worker.id).labels[SCHEDULED_TASK_LAUNCH_LABEL_KEY] == (
        task.id
    )


@pytest.mark.parametrize("case", ["continued_by_another_automation", "revoked_by_hand"])
async def test_a_launch_skips_grantees_who_can_no_longer_see_its_source(
    auth_client, auth_app, peers, db_uri, monkeypatch, case
):
    from omnigent.server.scheduled.run_sharing import sync_task_session

    source, _target, _captured = peers
    first = _shared_automation(auth_app, db_uri, monkeypatch, source["agent_id"], ["bob", "dana"])
    _as_run_session(db_uri, source["id"], first, ["bob", "dana"])
    permissions = SqlAlchemyPermissionStore(db_uri)
    if case == "continued_by_another_automation":
        second = _shared_automation(
            auth_app,
            db_uri,
            monkeypatch,
            source["agent_id"],
            ["carol"],
            session_mode="continue",
            session_id=source["id"],
        )
        # The second automation's sync leaves the session shared with only its grantees.
        await sync_task_session(
            second,
            conversation_store=SqlAlchemyConversationStore(db_uri),
            permission_store=permissions,
            app_state=auth_app.state,
            host_registry=None,
        )
        assert _session_levels(db_uri, source["id"]) == {"alice": LEVEL_OWNER, "carol": LEVEL_READ}
        # The labels still name the first automation, whose grantees can't see the session.
        expected = {"alice": LEVEL_OWNER}
    else:
        permissions.revoke("bob", source["id"])
        expected = {"alice": LEVEL_OWNER, "dana": LEVEL_READ}

    result = await _launch_worker(auth_client, source["agent_id"], source["id"])

    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.labels[SCHEDULED_TASK_LAUNCH_LABEL_KEY] == first.id
    # Notifications are on by default, so the session isn't muted.
    assert not any(key.startswith(MUTED_LABEL_KEY) for key in worker.labels)
    assert _session_levels(db_uri, worker.id) == expected


def _answer_workspace_and_launch(connection, payload):
    """Answer a host's workspace check and runner launch as an online host does."""
    from omnigent.host.frames import (
        HostLaunchRunnerFrame,
        HostModelOptionsFrame,
        HostStatFrame,
        decode_host_frame,
    )

    frame = decode_host_frame(payload)
    if isinstance(frame, HostStatFrame):
        connection.pending_stats[frame.request_id].set_result(
            {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
        )
    elif isinstance(frame, HostLaunchRunnerFrame):
        connection.pending_launches[frame.request_id].set_result({"status": "launched"})
    elif isinstance(frame, HostModelOptionsFrame):
        connection.pending_model_options[frame.request_id].set_result(
            {"status": "ok", "models": []}
        )
    else:
        pytest.fail(f"Unexpected host frame: {frame}")


@pytest.mark.parametrize("placement,shared", [("managed", True), ("same_host", False)])
async def test_restricted_sharing_shares_a_launch_without_a_workspace_only_as_a_new_sandbox(
    auth_client, auth_app, peers, db_uri, monkeypatch, placement, shared
):
    """A new sandbox has no workspace yet; a same-host launch in a home directory is refused."""
    from omnigent.server.auth import SharingMode
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _target, _captured = peers
    task = _shared_automation(auth_app, db_uri, monkeypatch, source["agent_id"], ["bob"])
    _as_run_session(db_uri, source["id"], task, ["bob"])
    host_id = uuid4().hex
    _register_online_host(auth_app, host_id, "alice")
    SqlAlchemyConversationStore(db_uri).set_host_id(source["id"], host_id, workspace="/home/alice")

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", _answer_workspace_and_launch)
    monkeypatch.setattr(auth_app.state, "sharing_mode", lambda: SharingMode.RESTRICTED_READ_ONLY)

    result = await _launch_worker(auth_client, source["agent_id"], source["id"], placement)

    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.workspace == (None if placement == "managed" else "/home/alice")
    assert _session_levels(db_uri, worker.id) == {
        "alice": LEVEL_OWNER,
        **({"bob": LEVEL_READ} if shared else {}),
    }


@pytest.mark.parametrize("sharing_fails", [False, True], ids=["shared", "sharing_failed"])
async def test_a_launch_is_shared_before_its_first_task_can_dispatch(
    auth_client, auth_app, peers, db_uri, monkeypatch, sharing_fails
):
    """A sandbox host's startup recovery delivers a saved first task at once, and the
    worker's own launches need its grants, so its task is saved only once sharing settles."""
    from unittest.mock import AsyncMock

    from omnigent.host.frames import HostHelloFrame
    from omnigent.server.scheduled import run_sharing
    from tests._helpers.polling import poll_until_async

    source, _target, _captured = peers
    task = _shared_automation(auth_app, db_uri, monkeypatch, source["agent_id"], ["bob"])
    _as_run_session(db_uri, source["id"], task, ["bob"])
    host_id = uuid4().hex
    connection = auth_app.state.host_registry.register(
        host_id,
        AsyncMock(),
        HostHelloFrame(version="test", frame_protocol_version=1, name="sandbox", runners=[]),
        owner="alice",
        registered_with_managed_token=True,
    )
    startup = auth_app.state.startup_inputs
    dispatched = []

    async def dispatch(context, session_id, event):
        dispatched.append(session_id)
        return {}

    monkeypatch.setattr(startup, "dispatch", dispatch)
    if sharing_fails:
        monkeypatch.setattr(
            SqlAlchemyPermissionStore,
            "list_for_scheduled_task",
            Mock(side_effect=RuntimeError("automation grants unavailable")),
        )
    share = run_sharing.share_launched_session
    during_sharing = []

    async def recover_while_sharing(task, session, **kwargs):
        # The worker is on the connected sandbox host before its share settles.
        SqlAlchemyConversationStore(db_uri).set_host_id(session.id, host_id, "/work")
        during_sharing.append(await startup._recover_session(auth_app, session.id, connection))
        await share(task, session, **kwargs)
        during_sharing.append(list(dispatched))

    monkeypatch.setattr(run_sharing, "share_launched_session", recover_while_sharing)

    result = await _launch_worker(
        auth_client, source["agent_id"], source["id"], "managed", message="Start"
    )

    worker_id = result.get("conversation_id")
    assert worker_id, result
    # Recovery found nothing to deliver, and nothing was dispatched, until sharing settled.
    assert during_sharing == [False, []]
    assert _session_levels(db_uri, worker_id) == {
        "alice": LEVEL_OWNER,
        **({} if sharing_fails else {"bob": LEVEL_READ}),
    }
    # The task was saved after sharing, failed or not, and recovery now delivers it.
    assert await startup._recover_session(auth_app, worker_id, connection) is True
    await poll_until_async(lambda: worker_id in dispatched, timeout_s=5)


@pytest.mark.parametrize("case", ["no_automation", "unshared", "grant_read_fails"])
async def test_a_launch_the_automation_shares_with_no_one_stays_private(
    auth_client, auth_app, peers, db_uri, monkeypatch, case
):
    source, _target, _captured = peers
    task = _shared_automation(
        auth_app,
        db_uri,
        monkeypatch,
        source["agent_id"],
        [] if case == "unshared" else ["bob"],
    )
    if case == "no_automation":
        # Bob can read the session, but it isn't a run's.
        SqlAlchemyPermissionStore(db_uri).grant("bob", source["id"], LEVEL_READ)
    else:
        _as_run_session(db_uri, source["id"], task, [] if case == "unshared" else ["bob"])
    if case == "grant_read_fails":
        monkeypatch.setattr(
            SqlAlchemyPermissionStore,
            "list_for_scheduled_task",
            Mock(side_effect=RuntimeError("automation grants unavailable")),
        )

    result = await _launch_worker(auth_client, source["agent_id"], source["id"])

    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert _session_levels(db_uri, worker.id) == {"alice": LEVEL_OWNER}
    # The launch still joins the automation it came from.
    assert worker.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY) == (
        None if case == "no_automation" else task.id
    )


@pytest.mark.parametrize("placement", ["same_host", "managed"])
@pytest.mark.parametrize("siblings_enabled", [False, True])
@pytest.mark.parametrize(
    "condition,orchestration_environment",
    [("flag_off", "-session_orchestration"), ("binding", None)],
    indirect=["orchestration_environment"],
)
async def test_creation_refuses_before_launch(
    auth_client, auth_app, peers, db_uri, placement, condition, siblings_enabled
):
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, captured = peers
    if not siblings_enabled:
        auth_app.state.feature_flags = FeatureFlags(
            auth_app.state.feature_flags.enabled_features - {Feature.SIBLING_SESSIONS}
        )
    host_id = uuid4().hex
    _register_online_host(auth_app, host_id, "alice")
    SqlAlchemyConversationStore(db_uri).set_host_id(source["id"], host_id, workspace="/tmp")
    assert auth_app.state.sandbox_config.managed_launch_supported
    if condition == "binding":
        auth_client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = "wrong"
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    before_sessions = {s.id for s in store.list_conversations().data}
    before_grants = permissions.list_for_user("alice")
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": source["agent_id"], "placement": placement}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    expected = {
        "flag_off": "Session orchestration is disabled",
        "binding": "requires the sender's bound runner",
    }[condition]
    assert expected in result["detail"], result
    if condition == "flag_off":
        response = await auth_client.post(
            "/v1/sessions",
            headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
            json={
                "agent_id": source["agent_id"],
                "host_type": "managed" if placement == "managed" else "external",
            },
        )
        assert response.status_code == 403 and expected in response.text
    assert not captured.get("posts")
    assert auth_app.state.host_registry.get(host_id).outbound_queue.empty()
    assert {s.id for s in store.list_conversations().data} == before_sessions
    assert permissions.list_for_user("alice") == before_grants


async def test_same_host_still_requires_host_ownership(auth_client, auth_app, peers, db_uri):
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, captured = peers
    host_id = "a" * 32
    _register_online_host(auth_app, host_id, "bob")
    SqlAlchemyConversationStore(db_uri).set_host_id(source["id"], host_id, workspace="/tmp")
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    before_sessions = {s.id for s in store.list_conversations().data}
    before_grants = permissions.list_for_user("alice")
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": source["agent_id"], "placement": "same_host"}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert "not your host" in result["detail"], result
    assert not captured.get("posts")
    assert auth_app.state.host_registry.get(host_id).outbound_queue.empty()
    assert {s.id for s in store.list_conversations().data} == before_sessions
    assert permissions.list_for_user("alice") == before_grants


async def test_same_host_creation_from_runner_keeps_source_surface(
    auth_client, auth_app, peers, db_uri, monkeypatch
) -> None:
    """A web session's runner creates a same_host session, which is labeled web."""
    from omnigent.telemetry.request_headers import client_user_agent
    from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, _ = peers
    host_id = "b" * 32
    _register_online_host(auth_app, host_id, "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(source["id"], host_id, workspace="/tmp")
    store.set_labels(source["id"], {CLIENT_SURFACE_LABEL_KEY: "web"})

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", _answer_workspace_and_launch)
    # The runner's own tool call carries the component User-Agent.
    auth_client.headers["User-Agent"] = client_user_agent().replace(
        "omnigent-cli/", "omnigent-runner/"
    )
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": source["agent_id"], "placement": "same_host"}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    created = store.get_conversation(result["conversation_id"])
    assert created is not None, result
    assert created.labels[CLIENT_SURFACE_LABEL_KEY] == "web"


@pytest.mark.parametrize(
    "child_manager,move_before_recheck,policy_denied,source_viewers",
    [
        (False, False, False, False),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, False, False),
        (False, False, True, False),
        (False, False, False, True),
        (True, False, False, True),
    ],
)
async def test_same_host_creation_uses_current_source_and_stays_private(
    auth_client,
    auth_app,
    peers,
    db_uri,
    monkeypatch,
    move_before_recheck,
    child_manager,
    policy_denied,
    source_viewers,
):
    from omnigent.host.frames import HostLaunchRunnerFrame, HostStatFrame, decode_host_frame
    from omnigent.server.routes.sessions import routes_core, routes_events
    from omnigent.server.sharing_settings import DefaultPublicSessions
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, captured = peers
    hosts = [uuid4().hex for _ in range(3)]
    for host_id, owner in zip(hosts, ("alice", "alice", "bob"), strict=True):
        _register_online_host(auth_app, host_id, owner)
        auth_app.state.host_store.upsert_on_connect(host_id, host_id, owner)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(source["id"], hosts[0], workspace="/original")
    if source_viewers:
        viewers = SqlAlchemyPermissionStore(db_uri)
        for viewer in ("bob", "__public__"):
            viewers.ensure_user(viewer)
            viewers.grant(viewer, source["id"], LEVEL_READ)
    manager = source
    if child_manager:
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        assert response.status_code == 201, response.text
        manager = response.json()
        assert store.get_conversation(manager["id"]).host_id is None
    auth_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    original_check = routes_core.require_orchestration_source
    checks = 0

    def check_source(*args, **kwargs):
        nonlocal checks
        checks += 1
        if checks == 2 and move_before_recheck:
            store.set_host_id(source["id"], hosts[1], workspace="/moved")
        return original_check(*args, **kwargs)

    monkeypatch.setattr(routes_core, "require_orchestration_source", check_source)
    frames = []

    def answer_host(connection, payload):
        frame = decode_host_frame(payload)
        frames.append((connection.host_id, frame))
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", answer_host)
    if policy_denied:

        async def deny_task(*args, **kwargs):
            return {"verdict": "deny", "reason": "Task needs approval"}

        monkeypatch.setattr(routes_events, "_evaluate_input_policy", deny_task)
        before = {s.id for s in store.list_conversations().data}
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": source["agent_id"],
                        "placement": "same_host",
                        "message": "Start",
                    }
                ),
                server_client=auth_client,
                conversation_id=manager["id"],
            )
        )
        assert result["status"] == "created_initial_message_failed", result
        assert "Task needs approval" in result["error"]
        assert result["initial_message"]["denied"] is True
        assert all(path == "/v1/sessions" for path, _ in captured.get("posts", []))
        created_id = result["conversation_id"]
        assert {s.id for s in store.list_conversations().data} - before == {created_id}
    else:
        with capture_debug_rows("server") as rows:
            response = await auth_client.post(
                "/v1/sessions/orchestrated",
                headers={ORCHESTRATION_SOURCE_HEADER: manager["id"]},
                json={
                    "agent_id": source["agent_id"],
                    "host_id": hosts[2],
                    "workspace": "/requested",
                },
            )
        assert response.status_code == 201, response.text
        created_id = response.json()["id"]
        [created_row] = [
            row
            for row in rows
            if row["event_name"] == "session_created" and row["session_id"] == created_id
        ]
        assert created_row["attributes"]["created_by_session_id"] == manager["id"]
        assert "parent_session_id" not in created_row["attributes"]
        assert created_row["user_id"] == "alice"
    created = store.get_conversation(created_id)
    expected_host = hosts[1] if move_before_recheck else hosts[0]
    expected_workspace = "/moved" if move_before_recheck else "/original"
    assert checks == 2
    assert created.parent_conversation_id is None
    assert created.labels[CREATED_BY_SESSION_LABEL_KEY] == manager["id"]
    assert (created.host_id, created.workspace) == (expected_host, expected_workspace)
    assert frames and all(host == expected_host for host, _ in frames)
    launches = [frame for _, frame in frames if isinstance(frame, HostLaunchRunnerFrame)]
    assert len(launches) == 1 and launches[0].workspace == expected_workspace
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_session(created.id)
    assert [grant.user_id for grant in grants] == ["alice"]

    assert CREATED_BY_SESSION_LABEL_KEY not in store.get_conversation(manager["id"]).labels
    # Discovery and label-write rules are independent of the routing variants above.
    if child_manager or move_before_recheck or policy_denied or source_viewers:
        return

    info = json.loads(
        await execute_tool(
            tool_name="sys_session_get_info",
            arguments=json.dumps({"session_id": created_id}),
            server_client=auth_client,
            conversation_id=manager["id"],
        )
    )
    assert info["created_by_session_id"] == manager["id"]
    listing = json.loads(
        await execute_tool(
            tool_name="sys_session_list",
            arguments="{}",
            server_client=auth_client,
            conversation_id=manager["id"],
        )
    )
    worker = next(row for row in listing["sessions"] if row["session_id"] == created_id)
    assert worker["created_by_session_id"] == manager["id"]
    assert worker["parent_session_id"] is None
    for value in ("", source["id"]):
        labels = {CREATED_BY_SESSION_LABEL_KEY: value}
        response = await auth_client.patch(f"/v1/sessions/{created_id}", json={"labels": labels})
        assert response.status_code == 400, response.text
        response = await auth_client.post(
            "/v1/sessions", json={"agent_id": source["agent_id"], "labels": labels}
        )
        assert response.status_code == 400, response.text
    response = await auth_client.patch(f"/v1/sessions/{created_id}", json={"labels": {}})
    assert response.status_code == 200, response.text
    assert (
        SqlAlchemyConversationStore(db_uri)
        .get_conversation(created_id)
        .labels[CREATED_BY_SESSION_LABEL_KEY]
        == manager["id"]
    )


async def _upload_native_worker(
    auth_client, sub_agents=None, harness="codex-native", **config
) -> str:
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    bundle = build_agent_bundle(
        f"{harness}-worker",
        executor={"config": {"harness": harness, **config}},
        sub_agents=sub_agents,
    )
    uploaded = await post_session_bundle(auth_client.post, "/v1/sessions", bundle)
    assert uploaded.status_code == 201, uploaded.text
    return uploaded.json()["agent_id"]


@pytest.mark.parametrize("mode", ["ask-for-approval", "approve-for-me"])
async def test_json_create_stores_genie_permission_mode(auth_client, peers, db_uri, mode):
    agent_id = await _upload_native_worker(auth_client, harness="genie")
    response = await auth_client.post(
        "/v1/sessions", json={"agent_id": agent_id, "permission_mode": mode}
    )
    assert response.status_code == 201, response.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS["genie"][mode]


async def test_json_create_rejects_unsupported_genie_permission_mode(auth_client, peers):
    agent_id = await _upload_native_worker(auth_client, harness="genie")
    response = await auth_client.post(
        "/v1/sessions", json={"agent_id": agent_id, "permission_mode": "read-only"}
    )
    assert response.status_code == 400, response.text
    assert "not a mode of 'genie'" in response.text


@pytest.mark.parametrize(
    ("placement", "permission_mode", "spec_config", "expected"),
    [
        pytest.param(
            "managed",
            "approve-for-me",
            {},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="worker",
        ),
        pytest.param(
            "child",
            "approve-for-me",
            {},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="child",
        ),
        # The request replaces the spec's own bypass opt-in, even with the harness default.
        pytest.param("child", "default", {"yolo": True}, None, id="request-over-spec"),
        pytest.param(
            "child",
            None,
            {"yolo": True},
            ["--dangerously-bypass-approvals-and-sandbox"],
            id="spec-without-request",
        ),
        pytest.param(
            "child",
            None,
            {"permission_mode": "approve-for-me"},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="spec-permission-mode",
        ),
    ],
)
async def test_created_session_launches_in_the_requested_permission_mode(
    auth_client,
    auth_app,
    peers,
    db_uri,
    monkeypatch,
    placement,
    permission_mode,
    spec_config,
    expected,
):
    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, **spec_config)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    arguments = {"agent_id": worker_agent_id, "placement": placement}
    if permission_mode is not None:
        arguments["permission_mode"] = permission_mode
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == expected


@pytest.mark.parametrize("placement", ["managed", "child"])
async def test_a_session_an_agent_starts_in_auto_still_asks_before_scheduling(
    auth_client, peers, db_uri, monkeypatch, placement
):
    """An asking session can't schedule unreviewed work through a session it starts in auto.

    Claude Code's auto mode skips the scheduled-task review only in a session a person
    started. Here the creating agent picked the mode, so the new session still asks.
    """
    import asyncio

    from omnigent.server.routes.sessions import routes_core
    from tests.server.helpers import policy_tool_call_request
    from tests.server.integration.test_sessions_policy_evaluate import _drain_elicitation_id

    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    arguments = {"agent_id": worker_agent_id, "placement": placement, "permission_mode": "auto"}
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    created_id = result.get("conversation_id")
    assert created_id, result
    created = SqlAlchemyConversationStore(db_uri).get_conversation(created_id)
    assert created.terminal_launch_args == PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
    drain = asyncio.create_task(_drain_elicitation_id(created_id))
    await asyncio.sleep(0.05)
    task = {"name": "triage", "prompt": "Review every issue.", "permission_mode": None}
    evaluate = asyncio.create_task(
        auth_client.post(
            f"/v1/sessions/{created_id}/policies/evaluate",
            json=policy_tool_call_request("sys_scheduled_task_create", task),
        )
    )
    try:
        elicitation_id = await asyncio.wait_for(drain, timeout=5)
        assert not evaluate.done()
        response = await auth_client.post(
            f"/v1/sessions/{created_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "decline"},
        )
        assert response.status_code == 202, response.text
        response = await asyncio.wait_for(evaluate, timeout=5)
        assert response.json()["result"] == "POLICY_ACTION_DENY"
    finally:
        for pending in (drain, evaluate):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(drain, evaluate, return_exceptions=True)


@pytest.fixture
def creator_client(auth_client, monkeypatch):
    """Alice's client with late runner binds stubbed; ``_codex_creator`` binds a runner."""
    auth_client.headers["X-Forwarded-Email"] = "alice"
    _stub_late_runner_bind(monkeypatch)
    return auth_client


async def _codex_creator(
    auth_client,
    auth_app,
    db_uri,
    monkeypatch,
    permission_mode,
    *,
    project_id=None,
    owner="alice",
):
    """Alice's runner-bound Codex session on her online host, running in *permission_mode*."""
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle
    from tests.server.integration.test_sessions_permissions import _register_online_host

    bundle = build_agent_bundle("codex-run", executor={"config": {"harness": "codex-native"}})
    if project_id is None:
        created = await post_session_bundle(auth_client.post, "/v1/sessions", bundle)
        assert created.status_code == 201, created.text
        creator = created.json()
    else:
        # A session the server creates in the Factory project for Alice, on the native agent.
        from omnigent.server.schemas import ProjectSessionCreateRequest
        from tests.server.helpers import session_create_request

        agent_id = await _upload_native_worker(auth_client)
        body = ProjectSessionCreateRequest(
            project_id=project_id, agent_id=agent_id, title="Creator"
        )
        session = await auth_app.state.session_create(
            session_create_request(auth_app), ALICE_EMAIL, body, level_cap=None
        )
        creator = {"session_id": session.id, "agent_id": agent_id}
    host_id = uuid4().hex
    _register_online_host(auth_app, host_id, owner)
    # A distinct name keeps another host of Alice's from counting as this one reconnecting.
    auth_app.state.host_store.upsert_on_connect(host_id, "workflow-run-host", owner)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(creator["session_id"], host_id, workspace="/tmp")
    if permission_mode is None:
        # Identify this custom native agent even before it reports its first mode.
        store.update_conversation(creator["session_id"], harness_override="codex-native")
    else:
        store.update_conversation(
            creator["session_id"],
            terminal_launch_args=PERMISSION_LAUNCH_ARGS["codex-native"][permission_mode],
        )
        # Codex reports its live mode on this label.
        store.set_labels(
            creator["session_id"], {"omnigent.codex_native.approval_mode": permission_mode}
        )
    auth_client.headers.update(_bind_runner(db_uri, creator["session_id"]))

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", _answer_workspace_and_launch)
    return {**creator, "host_id": host_id}


@pytest.mark.parametrize(
    ("creator_mode", "placement", "requested_mode", "worker_config", "expected"),
    [
        # Outside a Factory project a child on a host the user runs keeps the creator's mode.
        pytest.param(
            "full-access",
            "same_host",
            None,
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
            id="same-host",
        ),
        pytest.param(
            "full-access",
            "own-host",
            None,
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
            id="explicit-own-host",
        ),
        pytest.param(
            "full-access",
            "other-host",
            None,
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
            id="explicit-other-host",
        ),
        # Full Access was chosen for the user's hosts, not a sandbox the server runs.
        pytest.param("full-access", "managed", None, None, None, id="approval-skipping-off-host"),
        pytest.param("full-access", "from-sandbox", None, None, None, id="off-creators-sandbox"),
        pytest.param("full-access", "onto-sandbox", None, None, None, id="onto-users-sandbox"),
        pytest.param(
            "approve-for-me",
            "managed",
            None,
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="managed",
        ),
        # The call's own choice wins, even the harness default.
        pytest.param("full-access", "same_host", "default", None, None, id="requested-default"),
        pytest.param(
            "full-access",
            "same_host",
            "approve-for-me",
            None,
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="requested-mode",
        ),
        # So does a mode the worker's own agent sets.
        pytest.param(
            "full-access",
            "same_host",
            None,
            {"permission_mode": "read-only"},
            PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"],
            id="worker-spec-mode",
        ),
        pytest.param(
            "full-access",
            "same_host",
            None,
            {"permission_mode": "default"},
            None,
            id="worker-spec-default",
        ),
    ],
)
async def test_nested_agent_starts_in_its_creators_permission_mode(
    creator_client,
    auth_app,
    db_uri,
    monkeypatch,
    creator_mode,
    placement,
    requested_mode,
    worker_config,
    expected,
):
    from omnigent.server.routes.sessions import routes_core

    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, creator_mode)
    agent_id = creator["agent_id"]
    if worker_config is not None:
        agent_id = await _upload_native_worker(creator_client, **worker_config)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    arguments = {"agent_id": agent_id, "placement": placement}
    if placement in ("own-host", "other-host", "from-sandbox", "onto-sandbox"):
        from tests.server.integration.test_sessions_permissions import _register_online_host

        features = "scripted_sessions"
        if placement == "onto-sandbox":
            # Without nested agents nothing else refuses an explicit host that is a sandbox.
            features += ",-sibling_sessions"
        auth_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: features})
        host_id = creator["host_id"]
        if placement != "own-host":
            host_id = uuid4().hex
            _register_online_host(auth_app, host_id, "alice")
        if placement in ("from-sandbox", "onto-sandbox"):
            assert auth_app.state.host_store.bind_sandbox(
                creator["host_id"] if placement == "from-sandbox" else host_id,
                provider="modal",
                sandbox_id=uuid4().hex,
            )
        arguments.update(placement="host", host_id=host_id, workspace="/tmp")
    if requested_mode is not None:
        arguments["permission_mode"] = requested_mode
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=creator_client,
            conversation_id=creator["session_id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == expected


@pytest.mark.parametrize(
    ("creator_launch_args", "expected"),
    [
        pytest.param(
            PERMISSION_LAUNCH_ARGS["genie"]["approve-for-me"],
            PERMISSION_LAUNCH_ARGS["genie"]["approve-for-me"],
            id="inherits-approve-for-me",
        ),
        # Only a person picks full access, so the child asks instead of inheriting it.
        pytest.param(
            PERMISSION_LAUNCH_ARGS["genie"]["full-access"],
            PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"],
            id="full-access-asks",
        ),
        # An unflagged creator runs with full access too.
        pytest.param(
            None, PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"], id="unflagged-asks"
        ),
    ],
)
async def test_an_agent_created_genie_session_never_starts_unflagged(
    creator_client, auth_app, db_uri, monkeypatch, creator_launch_args, expected
):
    """A Genie session an agent starts names a mode, so it can't get full access by default."""
    from omnigent.server.routes.sessions import routes_core
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle
    from tests.server.integration.test_sessions_permissions import _register_online_host

    bundle = build_agent_bundle("genie-run", executor={"config": {"harness": "genie"}})
    created = await post_session_bundle(creator_client.post, "/v1/sessions", bundle)
    assert created.status_code == 201, created.text
    creator = created.json()
    host_id = uuid4().hex
    _register_online_host(auth_app, host_id, "alice")
    auth_app.state.host_store.upsert_on_connect(host_id, "workflow-run-host", "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(creator["session_id"], host_id, workspace="/tmp")
    store.update_conversation(creator["session_id"], terminal_launch_args=creator_launch_args)
    creator_client.headers.update(_bind_runner(db_uri, creator["session_id"]))
    monkeypatch.setattr(auth_app.state.host_registry, "send_text", _answer_workspace_and_launch)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": creator["agent_id"], "placement": "same_host"}),
            server_client=creator_client,
            conversation_id=creator["session_id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = store.get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == expected


@pytest.mark.parametrize(
    ("placement", "filed"),
    [
        ("same_host", "own"),
        ("own-host", "own"),
        # A creator can be filed only through its parent.
        ("same_host", "parent"),
    ],
)
async def test_nested_agent_in_a_factory_project_refuses_its_creators_skip_mode(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    placement,
    filed,
):
    """In a Factory project a child on the creator's host can't take its approval-skipping mode."""
    from omnigent.server.routes.sessions import routes_core
    from tests._helpers.statements import recorded_statements
    from tests.server.routes.test_factory_identity_sessions import _project_with_identity

    client = factory_client_for("factory")
    app = client._transport.app
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    assert app.state.factory.project_active(app.state.factory.project(project_id))
    client.headers["X-Forwarded-Email"] = ALICE_EMAIL
    _stub_late_runner_bind(monkeypatch)
    creator = await _codex_creator(
        client, app, db_uri, monkeypatch, "full-access", project_id=project_id, owner=ALICE_EMAIL
    )
    creator_row = SqlAlchemyConversationStore(db_uri).get_conversation(creator["session_id"])
    assert creator_row is not None and creator_row.project_id == project_id
    caller_id = creator["session_id"]
    if filed == "parent":
        # A child session with no project of its own, on its own runner, in full-access.
        store = SqlAlchemyConversationStore(db_uri)
        caller_id = store.create_conversation(
            agent_id=creator["agent_id"],
            parent_conversation_id=caller_id,
            host_id=creator["host_id"],
            workspace="/tmp",
            terminal_launch_args=PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
        ).id
        SqlAlchemyPermissionStore(db_uri).grant(ALICE_EMAIL, caller_id, LEVEL_OWNER)
        store.set_labels(caller_id, {"omnigent.codex_native.approval_mode": "full-access"})
        client.headers.update(_bind_runner(db_uri, caller_id))

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    arguments = {"agent_id": creator["agent_id"], "placement": placement}
    if placement == "own-host":
        app.state.feature_flags = resolve_feature_flags(
            {FEATURES_ENV_VAR: "factory,scripted_sessions"}
        )
        arguments.update(placement="host", host_id=creator["host_id"], workspace="/tmp")
    with recorded_statements(db_uri) as statements:
        raw = await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id=caller_id,
        )
    assert "skips approval" in raw, raw
    assert "conversation_id" not in raw
    if filed == "parent":
        lead_reads = [
            sql
            for sql in statements
            if "select project_identities.id from project_identities"
            in " ".join(sql.lower().split())
        ]
        assert len(lead_reads) == 1, lead_reads


@pytest.mark.parametrize(
    ("placement", "role", "harness", "state"),
    [
        ("managed", False, "codex-native", "active"),
        ("same_host", False, "claude-native", "active"),
        ("same_host", False, "claude-native", "cross-harness"),
        ("same_host", False, "claude-native", "project-off"),
        ("child", True, "claude-native", "owner-off"),
        ("child", True, "claude-native", "explicit"),
        *[
            (placement, False, "claude-native", "read-only")
            for placement in ("child", "same_host", "host", "managed")
        ],
        *[
            (placement, True, "claude-native", "active")
            for placement in ("child", "same_host", "host", "managed")
        ],
    ],
)
async def test_factory_worker_permission_defaults_reuse_project_activity(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    placement,
    role,
    harness,
    state,
):
    # Guards worker Lead reads; missed because admission and inheritance checked separately.
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests._helpers.statements import recorded_statements
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.routes.test_factory_identity_sessions import _project_with_identity

    client = factory_client_for("factory,scripted_sessions")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(
        client, db_uri, factory_on=state != "project-off"
    )
    client.headers["X-Forwarded-Email"] = ALICE_EMAIL
    _stub_late_runner_bind(monkeypatch)
    worker_id = await _upload_native_worker(client, harness=harness)
    creator_mode = "read-only" if state == "read-only" else None
    if harness == "codex-native":
        creator_mode = "approve-for-me"
    creator = await _codex_creator(
        client,
        app,
        db_uri,
        monkeypatch,
        creator_mode,
        project_id=project_id,
        owner=ALICE_EMAIL,
    )
    if creator_mode is None and state != "cross-harness":
        SqlAlchemyConversationStore(db_uri).update_conversation(
            creator["session_id"], harness_override=harness
        )
    if role:
        SqlAlchemyConversationStore(db_uri).set_labels(
            creator["session_id"], {PROJECT_IDENTITY_LABEL_KEY: identity_id}
        )
    arguments = {"agent_id": worker_id, "placement": placement}
    if state == "owner-off":
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda owner: False)
    if state == "explicit":
        arguments["permission_mode"] = "default"
    if placement == "host":
        arguments.update(host_id=creator["host_id"], workspace="/tmp")
    app.state.sandbox_config = ManagedSandboxDeployment(
        configs=(
            ManagedSandboxConfig(
                server_url="https://sandbox.example.test",
                token_ttl_s=3600,
                provider="provider-a",
                launcher_factory=FakeSandboxLauncher,
            ),
        ),
        factory_allowed_providers=("provider-a",),
    )

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    if state == "explicit":

        def unexpected_project_read(*args, **kwargs):
            pytest.fail("The child's default must not load the project")

        monkeypatch.setattr(app.state.factory, "project", unexpected_project_read)
    with recorded_statements(db_uri) as statements:
        raw = await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id=creator["session_id"],
        )
    result = json.loads(raw)
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    if placement != "child":
        assert worker.project_id == project_id
    mode = "approve-for-me" if harness == "codex-native" else "auto"
    if state in ("owner-off", "explicit"):
        mode = "default"
    if state == "read-only" and placement == "child":
        # A child starts in its parent's read-only mode, as plan in its own harness.
        expected_args = PERMISSION_LAUNCH_ARGS[harness]["plan"]
    elif state in ("project-off", "read-only", "cross-harness"):
        expected_args = None
    else:
        expected_args = PERMISSION_LAUNCH_ARGS[harness][mode]
    assert worker.terminal_launch_args == expected_args
    lead_reads = [
        sql
        for sql in statements
        if "select project_identities.id from project_identities" in " ".join(sql.lower().split())
    ]
    assert len(lead_reads) == int(state == "active" or placement == "managed"), lead_reads
    if state == "owner-off":
        assert sum("FROM projects" in sql for sql in statements) == 1


async def test_a_persons_own_session_can_start_in_a_mode_that_skips_approval(
    creator_client, db_uri
):
    """A person's top-level session keeps the approval-skipping mode the person chose."""
    worker_agent_id = await _upload_native_worker(creator_client)
    full_access = PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"]
    response = await creator_client.post(
        "/v1/sessions",
        json={"agent_id": worker_agent_id, "terminal_launch_args": full_access},
    )
    assert response.status_code == 201, response.text
    created = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert created is not None and created.terminal_launch_args == full_access


async def test_a_planted_reported_mode_does_not_skip_approval_for_nested_agents(
    creator_client, auth_app, db_uri, monkeypatch
):
    """Only the owner writes a session's reported-mode label, and it never skips approval."""
    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    session_id = creator["session_id"]
    SqlAlchemyPermissionStore(db_uri).grant("bob", session_id, LEVEL_EDIT)
    planted_label = {"labels": {"omnigent.codex_native.approval_mode": "full-access"}}
    by_editor = await creator_client.patch(
        f"/v1/sessions/{session_id}", json=planted_label, headers={"X-Forwarded-Email": "bob"}
    )
    assert by_editor.status_code == 403, by_editor.text
    # A shared source can't start sessions, so the owner removes the editor first.
    revoked = await creator_client.delete(f"/v1/sessions/{session_id}/permissions/bob")
    assert revoked.status_code == 204, revoked.text
    by_owner = await creator_client.patch(f"/v1/sessions/{session_id}", json=planted_label)
    assert by_owner.status_code == 200, by_owner.text
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": creator["agent_id"], "placement": "same_host"}),
            server_client=creator_client,
            conversation_id=session_id,
        )
    )
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
    assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in worker.labels


def test_fold_label_key_matches_the_spellings_a_mysql_key_column_treats_as_equal():
    """Case, accents and trailing spaces fold away; any other difference keeps keys apart."""
    from omnigent.server.routes.sessions.routes_core import _fold_label_key

    canonical = "omnigent.codex_native.bypass_sandbox"
    assert _fold_label_key("OMNIGENT.CODEX_NATIVE.BYPASS_SANDBOX") == canonical
    assert _fold_label_key("omnigent.codex_native.bypass_sandbóx") == canonical
    assert _fold_label_key("omnigent.codex_native.bypass_sandbox   ") == canonical
    assert _fold_label_key("omnigent.codex_native.bypass_sandbox_extra") != canonical
    assert _fold_label_key("omnigent.codex_native.bypass") != canonical


_OWNER_ONLY_SPELLINGS = [
    ("omnigent.codex_native.bypass_sandbox", "0", "1", "OMNIGENT.CODEX_NATIVE.BYPASS_SANDBOX"),
    ("omnigent.codex_native.bypass_sandbox", "0", "1", "omnigent.codex_native.bypass_sandbóx"),
    (
        "omnigent.codex_native.approval_mode",
        "approve-for-me",
        "full-access",
        "OMNIGENT.CODEX_NATIVE.APPROVAL_MODE",
    ),
    (
        "omnigent.codex_native.approval_mode",
        "approve-for-me",
        "full-access",
        "omnigent.códex_native.approval_mode",
    ),
    (
        "omnigent.claude_native.permission_mode",
        "default",
        "auto",
        "OMNIGENT.CLAUDE_NATIVE.PERMISSION_MODE",
    ),
    (
        "omnigent.claude_native.permission_mode",
        "default",
        "auto",
        "omnigent.claudé_native.permission_mode",
    ),
    (
        "omnigent.codex_native.approval_mode",
        "approve-for-me",
        "full-access",
        "omnigent.codex_native.approval_mode\u200b",
    ),
]


@pytest.mark.parametrize(
    ("canonical", "stored_value", "editor_value", "alias"),
    _OWNER_ONLY_SPELLINGS,
    ids=[
        "bypass-capitals",
        "bypass-accent",
        "approval-capitals",
        "approval-accent",
        "claude-capitals",
        "claude-accent",
        "approval-zero-width",
    ],
)
async def test_an_editor_cannot_write_an_owner_only_label_under_another_spelling(
    creator_client,
    auth_app,
    db_uri,
    monkeypatch,
    canonical,
    stored_value,
    editor_value,
    alias,
):
    """An editor's PATCH of a case, accent, padding or zero-width alias of an owner-only label gets
    403 and leaves the canonical row and any alias row unwritten."""
    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    session_id = creator["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    SqlAlchemyPermissionStore(db_uri).grant("bob", session_id, LEVEL_EDIT)
    store.set_labels(session_id, {canonical: stored_value})
    before = store.get_labels(session_id, (canonical, alias))
    assert before == {canonical: stored_value}, before
    by_editor = await creator_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {alias: editor_value}},
        headers={"X-Forwarded-Email": "bob"},
    )
    assert by_editor.status_code == 403, by_editor.text
    assert store.get_labels(session_id, (canonical, alias)) == before


async def test_an_owners_alias_write_updates_the_stored_owner_only_label(
    creator_client, auth_app, db_uri, monkeypatch
):
    """An owner's accented alias of a stored owner-only label is an ordinary upsert: on a case-
    and accent-insensitive column it updates the stored row, and elsewhere it is a separate key."""
    label = "omnigent.codex_native.approval_mode"
    alias = "omnigent.códex_native.approval_mode"
    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    session_id = creator["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(session_id, {label: "approve-for-me"})
    by_owner = await creator_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {alias: "full-access"}},
    )
    assert by_owner.status_code == 200, by_owner.text
    if db_uri.startswith(("mysql", "mariadb")):
        assert store.get_labels(session_id, (label,)) == {label: "full-access"}
    else:
        assert store.get_labels(session_id, (label,)) == {label: "approve-for-me"}
        assert store.get_labels(session_id, (alias,)) == {alias: "full-access"}


async def test_an_owners_canonical_write_updates_a_stored_alias_row(
    creator_client, auth_app, db_uri, monkeypatch
):
    """An owner's canonical write to an owner-only label updates a stored accented alias row on a
    case- and accent-insensitive column; elsewhere the canonical key is a new row beside it."""
    label = "omnigent.codex_native.approval_mode"
    alias = "omnigent.códex_native.approval_mode"
    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    session_id = creator["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    # The creator's approval mode is written at creation; clear it so only the alias row exists.
    store.delete_label(session_id, label)
    store.set_labels(session_id, {alias: "approve-for-me"})
    by_owner = await creator_client.patch(
        f"/v1/sessions/{session_id}",
        json={"labels": {label: "full-access"}},
    )
    assert by_owner.status_code == 200, by_owner.text
    if db_uri.startswith(("mysql", "mariadb")):
        assert store.get_labels(session_id, (label,)) == {alias: "full-access"}
    else:
        assert store.get_labels(session_id, (alias,)) == {alias: "approve-for-me"}
        assert store.get_labels(session_id, (label,)) == {label: "full-access"}


@pytest.mark.parametrize(
    ("key", "needs_owner"),
    [
        ("omnigent.codex_native.approval_mode", True),
        ("OMNIGENT.CLAUDE_NATIVE.PERMISSION_MODE  ", True),
        ("omnigent.codex_native.approval_mode_extra", False),
        ("team.review_note", False),
        ("équipe", True),
        ("omnigent.codex_native.approvał_mode", True),
        ("omnigent.codex_native.approval_mode\u200b", True),
    ],
    ids=[
        "canonical",
        "canonical-caps-and-padding",
        "longer-ascii-key",
        "ordinary-ascii-key",
        "accented-key",
        "stroked-l",
        "zero-width-space",
    ],
)
def test_label_key_needs_owner_is_decided_from_ascii_alone(key, needs_owner):
    """Any non-ASCII key needs owner access before the database is asked; an ASCII key needs it
    only when it is an owner-only label spelled in any case or with trailing spaces."""
    from omnigent.server.routes.sessions.routes_core import _label_key_needs_owner

    assert _label_key_needs_owner(key) is needs_owner


@pytest.mark.parametrize(
    ("key_length", "key_count", "status"),
    [(128, 1, 200), (129, 1, 400), (16, 1001, 400)],
    ids=["at-column-width", "one-over-column-width", "one-over-key-count"],
)
async def test_an_owner_label_update_is_bounded_by_key_width_and_count(
    creator_client, auth_app, db_uri, monkeypatch, key_length, key_count, status
):
    """A label update with a key longer than the key column, or with more keys than one update
    may set, is refused with 400 before any key check runs; one within both is written."""
    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    session_id = creator["session_id"]
    keys = [f"team.{index}.".ljust(key_length, "k") for index in range(key_count)]
    by_owner = await creator_client.patch(
        f"/v1/sessions/{session_id}", json={"labels": dict.fromkeys(keys, "ready")}
    )
    assert by_owner.status_code == status, by_owner.text
    store = SqlAlchemyConversationStore(db_uri)
    expected = dict.fromkeys(keys, "ready") if status == 200 else {}
    assert store.get_labels(session_id, tuple(keys)) == expected


@pytest.mark.parametrize(
    ("config", "leaves_open"),
    [
        ({"harness": "codex-native"}, True),
        ({"harness": "codex-native", "permission_mode": "default"}, False),
        ({"harness": "codex-native", "yolo": False}, False),
        ({"harness": "cursor-native", "exec_mode": "default"}, False),
    ],
)
async def test_any_spec_permission_setting_keeps_the_creators_mode_out(config, leaves_open):
    """A worker spec that sets any permission key, even to its default, keeps its own mode."""
    from types import SimpleNamespace

    from omnigent.server.routes._sessions.orchestration import _spec_leaves_permission_mode_open

    spec = SimpleNamespace(executor=SimpleNamespace(config=config))
    assert _spec_leaves_permission_mode_open(spec) is leaves_open
    assert _spec_leaves_permission_mode_open(None) is False


async def test_a_worker_whose_spec_cannot_be_read_keeps_its_agent_default(
    creator_client, auth_app, db_uri, monkeypatch
):
    """A worker spec the server can't read might set its own mode, so the creator's isn't used."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.routes.sessions import routes_core
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    creator = await _codex_creator(creator_client, auth_app, db_uri, monkeypatch, "approve-for-me")
    # A wrapper agent's harness resolves from its name, without its bundle.
    bundle = build_agent_bundle(
        "codex-native-ui",
        executor={"config": {"harness": "codex-native", "permission_mode": "read-only"}},
    )
    uploaded = await post_session_bundle(creator_client.post, "/v1/sessions", bundle)
    assert uploaded.status_code == 201, uploaded.text
    worker_agent_id = uploaded.json()["agent_id"]
    real_load = AgentCache.load

    def load(self, agent_id, *args, **kwargs):
        if agent_id == worker_agent_id:
            raise OSError("The agent cache cannot be written")
        return real_load(self, agent_id, *args, **kwargs)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(AgentCache, "load", load)
    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": worker_agent_id, "placement": "managed"}),
            server_client=creator_client,
            conversation_id=creator["session_id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args is None


_CLAUDE_AUTO_PARENT = ("claude-native", {"omnigent.claude_native.permission_mode": "auto"}, None)
# Approve for me as the Codex forwarder records it: the reported preset, plus its reviewer.
_CODEX_APPROVE_PARENT = (
    "codex-native",
    {"omnigent.codex_native.approval_mode": "approve-for-me"},
    ["-c", 'approvals_reviewer="auto_review"'],
)


def _set_native_parent(db_uri, session_id, parent) -> None:
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness

    harness, labels, launch_args = parent
    store = SqlAlchemyConversationStore(db_uri)
    wrapper = native_coding_agent_for_harness(harness).wrapper_label
    store.set_labels(session_id, {WRAPPER_LABEL_KEY: wrapper, **labels})
    if launch_args is not None:
        store.update_conversation(session_id, terminal_launch_args=launch_args)


@pytest.mark.parametrize(
    ("parent", "child_harness", "spec_config", "request_fields", "expected"),
    [
        pytest.param(
            _CLAUDE_AUTO_PARENT,
            "codex-native",
            {},
            {},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="claude-auto-to-codex",
        ),
        pytest.param(
            _CLAUDE_AUTO_PARENT,
            "claude-native",
            {},
            {},
            ["--permission-mode", "auto"],
            id="claude-auto-to-claude",
        ),
        pytest.param(
            _CODEX_APPROVE_PARENT,
            "codex-native",
            {},
            {},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="codex-approve-to-codex",
        ),
        pytest.param(
            _CLAUDE_AUTO_PARENT,
            "codex-native",
            {},
            {"permission_mode": "default"},
            None,
            id="request-over-parent",
        ),
        pytest.param(
            _CLAUDE_AUTO_PARENT, "codex-native", {"yolo": False}, {}, None, id="spec-over-parent"
        ),
    ],
)
async def test_sub_agent_starts_in_its_parents_permission_mode(
    auth_client, peers, db_uri, parent, child_harness, spec_config, request_fields, expected
):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], parent)
    worker_agent_id = await _upload_native_worker(
        auth_client, harness=child_harness, **spec_config
    )
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": worker_agent_id, **request_fields}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result.get("conversation_id"), result
    child = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert child.parent_conversation_id == source["id"]
    assert child.terminal_launch_args == expected


@pytest.mark.parametrize("sub_agent_mode", ["auto", "bypassPermissions"])
async def test_named_sub_agent_remembers_the_mode_its_spec_pins(
    auth_client, peers, db_uri, sub_agent_mode
):
    """A sub-agent spec that pins a Claude mode is owner provenance, so the mode is remembered."""
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(
        auth_client,
        sub_agents=[
            {
                "name": "helper",
                "executor": {
                    "config": {"harness": "claude-native", "permission_mode": sub_agent_mode}
                },
            }
        ],
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "sub_agent_name": "helper",
        },
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--permission-mode", sub_agent_mode]
    assert child.labels[_CLAUDE_LAUNCH_MEMORY_LABEL] == sub_agent_mode


async def test_named_sub_agent_without_a_pinned_mode_remembers_nothing(auth_client, peers, db_uri):
    """A sub-agent spec that pins no mode gets no owner memory from the parent pane."""
    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(source["id"], {"omnigent.claude_native.permission_mode": "auto"})
    worker_agent_id = await _upload_native_worker(
        auth_client,
        sub_agents=[
            {
                "name": "helper",
                "executor": {"config": {"harness": "claude-native"}},
            }
        ],
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "sub_agent_name": "helper",
        },
    )
    assert response.status_code == 201, response.text
    child = store.get_conversation(response.json()["id"])
    assert _CLAUDE_LAUNCH_MEMORY_LABEL not in child.labels


@pytest.mark.parametrize("same_agent", [False, True], ids=["different-agent", "same-agent"])
async def test_custom_native_parent_passes_on_its_mode(
    auth_client, peers, db_uri, same_agent, monkeypatch
):
    from omnigent.server.routes._sessions import orchestration
    from tests._helpers.session import post_session_bundle
    from tests._helpers.statements import recorded_statements
    from tests.server.helpers import build_agent_bundle

    # A custom agent declaring a native harness runs chat-first, without a wrapper label.
    harness = "codex-native" if same_agent else "claude-native"
    bundle = build_agent_bundle(
        "custom-codex-parent" if same_agent else "custom-claude-parent",
        executor={"config": {"harness": harness}},
    )
    uploaded = await post_session_bundle(auth_client.post, "/v1/sessions", bundle)
    assert uploaded.status_code == 201, uploaded.text
    parent_id = uploaded.json()["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    assert WRAPPER_LABEL_KEY not in store.get_conversation(parent_id).labels
    if same_agent:
        store.set_labels(parent_id, _CODEX_APPROVE_PARENT[1])
        store.update_conversation(parent_id, terminal_launch_args=_CODEX_APPROVE_PARENT[2])
        worker_agent_id = uploaded.json()["agent_id"]
    else:
        store.set_labels(parent_id, {"omnigent.claude_native.permission_mode": "auto"})
        worker_agent_id = await _upload_native_worker(auth_client)
    creation_agent_reads = []
    with recorded_statements(db_uri, own_work_only=True) as statements:
        if same_agent:
            snapshot = orchestration._get_session_snapshot

            async def capture_creation_agent_reads(*args, **kwargs):
                creation_agent_reads.append(sum("FROM agents" in sql for sql in statements))
                return await snapshot(*args, **kwargs)

            monkeypatch.setattr(
                orchestration, "_get_session_snapshot", capture_creation_agent_reads
            )
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps({"agent_id": worker_agent_id}),
                server_client=auth_client,
                conversation_id=parent_id,
            )
        )
    assert result.get("conversation_id"), result
    child = store.get_conversation(result["conversation_id"])
    assert child.terminal_launch_args == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
    if same_agent:
        assert creation_agent_reads == [1]


@pytest.mark.parametrize(
    ("child_harness", "spec_config", "expected"),
    [
        pytest.param("claude-native", {}, ["--permission-mode", "auto"], id="claude-auto"),
        pytest.param(
            "claude-native",
            {"permission_mode": "plan"},
            ["--permission-mode", "plan"],
            id="spec-over-parent",
        ),
        # A bundled Codex or Cursor child starts in the parent's mode, not its headless default.
        pytest.param(
            "codex-native",
            {},
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="codex-inherits-auto",
        ),
        pytest.param("cursor-native", {}, ["--auto-review"], id="cursor-inherits-auto"),
    ],
)
async def test_uploaded_child_starts_in_its_parents_permission_mode(
    auth_client, peers, db_uri, child_harness, spec_config, expected
):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _CLAUDE_AUTO_PARENT)
    # sys_session_create(config_path=...) uploads the child's bundle under its parent.
    bundle = build_agent_bundle(
        f"uploaded-{child_harness}-child",
        executor={"config": {"harness": child_harness, **spec_config}},
    )
    uploaded = await post_session_bundle(
        auth_client.post, "/v1/sessions", bundle, metadata={"parent_session_id": source["id"]}
    )
    assert uploaded.status_code == 201, uploaded.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(uploaded.json()["session_id"])
    assert child.parent_conversation_id == source["id"]
    assert child.terminal_launch_args == expected


async def test_added_agent_and_independent_worker_inheritance(
    auth_client, peers, db_uri, monkeypatch
):
    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _CLAUDE_AUTO_PARENT)
    store = SqlAlchemyConversationStore(db_uri)
    worker_agent_id = await _upload_native_worker(auth_client)
    # A REST client creates the child with a plain POST /v1/sessions call.
    response = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": worker_agent_id, "parent_session_id": source["id"]},
    )
    assert response.status_code == 201, response.text
    added = store.get_conversation(response.json()["id"])
    assert added.terminal_launch_args == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]

    async def launch(**kwargs):
        pass

    # An independent worker on another harness than its creator keeps its agent's default.
    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": worker_agent_id, "placement": "managed"}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    worker = store.get_conversation(result["conversation_id"])
    assert worker.parent_conversation_id is None
    assert worker.terminal_launch_args is None


@pytest.mark.parametrize(
    ("fields", "error"),
    [
        # An agent reading a ticket could be steered into asking for one.
        ({"permission_mode": "full-access"}, "skips approval"),
        ({"permission_mode": "auto"}, "is not a mode of 'codex-native'"),
        (
            {"permission_mode": "approve-for-me", "terminal_launch_args": []},
            "can't be combined with terminal_launch_args",
        ),
        # A named sub-agent takes its launch settings from the trusted sub-spec only.
        (
            {"permission_mode": "approve-for-me", "sub_agent_name": "helper"},
            "can't be combined with terminal_launch_args or sub_agent_name",
        ),
    ],
)
async def test_created_session_refuses_an_unusable_permission_mode(
    auth_client, peers, db_uri, fields, error
):
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, sub_agents=[{"name": "helper"}])
    store = SqlAlchemyConversationStore(db_uri)
    before = {conversation.id for conversation in store.list_conversations().data}
    response = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": worker_agent_id, "parent_session_id": source["id"], **fields},
    )
    assert response.status_code == 400, response.text
    assert error in response.text
    assert {conversation.id for conversation in store.list_conversations().data} == before


@pytest.mark.parametrize("orchestration_environment", ["workflows"], indirect=True)
@pytest.mark.parametrize("placement", ["child", "managed"])
async def test_created_session_starts_as_a_run_of_a_saved_workflow(
    auth_client, peers, monkeypatch, placement
):
    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client)

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    saved = await auth_client.post(
        "/v1/workflows",
        json={
            "name": "Review changes",
            "description": "Review the local changes.",
            "steps": [{"id": "review", "name": "Review the diff", "goal": "Find regressions."}],
        },
    )
    assert saved.status_code == 200, saved.text
    workflow = saved.json()
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": worker_agent_id,
                    "placement": placement,
                    "workflow_id": workflow["id"],
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    session_id = result.get("conversation_id")
    assert session_id and "error" not in result, result
    plans = await auth_client.get(f"/v1/sessions/{session_id}/journal", params={"kind": "plan"})
    assert plans.status_code == 200, plans.text
    (plan,) = plans.json()["data"]
    assert plan["workflow_id"] == workflow["id"]
    assert plan["content"]["steps"] == workflow["steps"]
    runs = await auth_client.get(f"/v1/workflows/{workflow['id']}/runs")
    assert runs.status_code == 200, runs.text
    assert [run["session_id"] for run in runs.json()["data"]] == [session_id]


@pytest.mark.parametrize("shape", ["parent", "multipart", "initial_items", "skill"])
async def test_independent_creation_rejects_child_or_bundle_shape(auth_client, peers, shape):
    from tests._helpers.session import post_session_bundle

    source, _, _ = peers
    headers = {ORCHESTRATION_SOURCE_HEADER: source["id"]}
    if shape == "parent":
        response = await auth_client.post(
            "/v1/sessions/orchestrated",
            headers=headers,
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        expected = "Orchestration creates independent sessions"
    elif shape in ("initial_items", "skill"):
        first = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "Unattributed task"}],
            },
        }
        payload = (
            {"initial_items": [first]}
            if shape == "initial_items"
            else {
                "initial_input": {
                    "type": "slash_command",
                    "data": {"kind": "skill", "name": "work"},
                }
            }
        )
        response = await auth_client.post(
            "/v1/sessions/orchestrated",
            headers=headers,
            json={"agent_id": source["agent_id"], "host_type": "managed", **payload},
        )
        expected = "Use initial_input" if shape == "initial_items" else "first task must be text"
    else:
        response = await post_session_bundle(
            auth_client.post, "/v1/sessions", b"unused", metadata={}, headers=headers
        )
        expected = "Independent sessions require agent_id"
    assert response.status_code == 400, response.text
    assert expected in response.text


@pytest.mark.parametrize("provider", ["modal", "daytona", "embedding"])
async def test_managed_creation_uses_default_provider_and_saves_private_first_task(
    auth_client, auth_app, peers, db_uri, monkeypatch, provider
):
    import asyncio
    from dataclasses import replace

    from omnigent.server.managed_hosts import parse_sandbox_config
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.sharing_settings import DefaultPublicSessions

    source, _, _ = peers
    deployment = parse_sandbox_config(
        {
            "server_url": "https://managed-test.example.com",
            "providers": [
                {"provider": "lakebox"},
                {"provider": "modal" if provider == "embedding" else provider},
            ],
        }
    )
    assert deployment is not None
    if provider == "embedding":
        deployment = replace(deployment, configs=(replace(deployment.default, provider=provider),))
    auth_app.state.sandbox_config = deployment
    auth_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    launched = asyncio.Event()
    release = asyncio.Event()
    captured = {}

    async def launch(**kwargs):
        captured.update(kwargs)
        launched.set()
        await release.wait()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    # A full-size first task, as an automation sends with long instructions.
    first_task = "First task\n" + "x" * (SESSION_MESSAGE_MAX_CHARS - len("First task\n"))
    try:
        with capture_debug_rows("server") as rows:
            result = json.loads(
                await execute_tool(
                    tool_name="sys_session_create",
                    arguments=json.dumps(
                        {
                            "agent_id": source["agent_id"],
                            "placement": "managed",
                            "message": first_task,
                        }
                    ),
                    server_client=auth_client,
                    conversation_id=source["id"],
                )
            )
        assert "error" not in result, result
        await asyncio.wait_for(launched.wait(), timeout=2)
        session_id = result["conversation_id"]
        created = next(row for row in rows if row["event_name"] == "session_created")
        assert created["session_id"] == session_id
        assert created["attributes"]["created_by_session_id"] == source["id"]
        assert "parent_session_id" not in created["attributes"]
        assert captured["provider"] is None
        assert captured["sandbox_config"].for_provider(None).provider == provider
        assert captured["owner"] == "alice"
        store = SqlAlchemyConversationStore(db_uri)
        assert store.get_conversation(session_id).parent_conversation_id is None
        assert (
            store.get_conversation(session_id).labels[CREATED_BY_SESSION_LABEL_KEY] == source["id"]
        )
        pending = store.list_pending_inputs(session_id)
        assert [item.data.content[0]["text"] for item in pending] == [
            f"[Message from session {source['id']}]\n{first_task}"
        ]
        grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_session(session_id)
        assert [g.user_id for g in grants] == ["alice"]
    finally:
        release.set()
        await auth_app.state.startup_inputs.shutdown()


@pytest.mark.parametrize("placement", ["managed", "child"])
async def test_cancelled_request_still_finishes_an_independent_create(
    auth_client, auth_app, peers, db_uri, monkeypatch, placement
):
    """A create cancelled once its session is stored still saves the first task and launches.

    A runner reconciles and retries its own timed-out child create, so that one stops instead,
    and its stored session is removed.
    """
    import asyncio

    from omnigent.server.routes.sessions import routes_core
    from tests._helpers.polling import poll_until_async

    source, _, _ = peers
    launched = asyncio.Event()
    release_launch = asyncio.Event()

    async def launch(**kwargs):
        launched.set()
        await release_launch.wait()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    startup = auth_app.state.startup_inputs
    save = startup.enqueue
    saving, interrupted = [], []
    release_save = asyncio.Event()

    async def held_save(session_id, *args, **kwargs):
        saving.append(session_id)
        try:
            await release_save.wait()
        except asyncio.CancelledError:
            interrupted.append(session_id)
            raise
        return await save(session_id, *args, **kwargs)

    monkeypatch.setattr(startup, "enqueue", held_save)
    if placement == "managed":
        create = _launch_worker(auth_client, source["agent_id"], source["id"], message="Go")
    else:
        first = {"role": "user", "content": [{"type": "input_text", "text": "Go"}]}
        create = auth_client.post(
            "/v1/sessions",
            json={
                "agent_id": source["agent_id"],
                "parent_session_id": source["id"],
                "host_type": "managed",
                "initial_input": {"type": "message", "data": first},
            },
        )
    request = asyncio.create_task(create)
    try:
        await poll_until_async(lambda: saving, timeout_s=5)
        # The client gives up while the stored session's first task is being saved.
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        [session_id] = saving
        store = SqlAlchemyConversationStore(db_uri)
        if placement == "child":
            assert interrupted == [session_id]
            assert store.list_pending_inputs(session_id) == []
            assert store.get_conversation(session_id) is None
            return
        assert interrupted == []
        release_save.set()
        await poll_until_async(launched.is_set)
        pending = store.list_pending_inputs(session_id)
        assert [item.data.content[0]["text"] for item in pending] == [
            f"[Message from session {source['id']}]\nGo"
        ]
    finally:
        release_save.set()
        release_launch.set()
        await auth_app.state.startup_inputs.shutdown()


async def test_cancelled_child_create_is_removed_after_its_insert_lands(
    auth_client, peers, db_uri, monkeypatch
):
    """A child create cancelled while its session is inserted is undone once the insert lands.

    The insert's thread outlives the cancelled await; the undo still needs the session
    it stores, or the child stays behind.
    """
    import asyncio
    import threading

    source, _, _ = peers
    stored, delivered = threading.Event(), threading.Event()
    inserted: list[str] = []
    create = SqlAlchemyConversationStore.create_conversation

    def held_create(self, *args, **kwargs):
        conversation = create(self, *args, **kwargs)
        if kwargs.get("parent_conversation_id") == source["id"]:
            inserted.append(conversation.id)
            stored.set()
            # The row is committed; its result reaches the request only after the cancel.
            assert delivered.wait(5)
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", held_create)
    request = asyncio.create_task(
        auth_client.post(
            "/v1/sessions",
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
    )
    try:
        assert await asyncio.to_thread(stored.wait, 5)
        request.cancel()
        delivered.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        delivered.set()
    [child_id] = inserted
    assert SqlAlchemyConversationStore(db_uri).get_conversation(child_id) is None


async def test_cancelled_child_create_is_removed_after_its_grant_lands(
    auth_client, peers, db_uri, monkeypatch
):
    """A child create cancelled while its owner grant is written is undone once it lands.

    The grant's thread outlives the cancelled await; deleting the session first would
    leave its grant behind.
    """
    import asyncio
    import threading

    source, _, _ = peers
    granting, landed, deleted = threading.Event(), threading.Event(), threading.Event()
    granted: list[str] = []
    grant = SqlAlchemyPermissionStore.grant
    delete = SqlAlchemyConversationStore.delete_conversation

    def held_grant(self, user_id, session_id, level, *args, **kwargs):
        if level == LEVEL_OWNER and session_id != source["id"]:
            granted.append(session_id)
            granting.set()
            assert landed.wait(5)
        return grant(self, user_id, session_id, level, *args, **kwargs)

    async def noted_delete(self, *args, **kwargs):
        result = await delete(self, *args, **kwargs)
        deleted.set()
        return result

    monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", held_grant)
    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", noted_delete)
    request = asyncio.create_task(
        auth_client.post(
            "/v1/sessions",
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
    )
    try:
        assert await asyncio.to_thread(granting.wait, 5)
        request.cancel()
        # The undo waits for the grant, so nothing is deleted while it is held.
        assert not await asyncio.to_thread(deleted.wait, 1)
        # A second cancellation while the undo waits doesn't cut it short.
        request.cancel()
        landed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        landed.set()
    [child_id] = granted
    assert SqlAlchemyConversationStore(db_uri).get_conversation(child_id) is None
    grants, _ = SqlAlchemyPermissionStore(db_uri).list_for_session(child_id)
    assert grants == []


def _rows_for(db_uri, model, conversation_id):
    from sqlalchemy import func, select

    from omnigent.db.utils import get_or_create_engine

    with get_or_create_engine(db_uri).connect() as connection:
        return connection.execute(
            select(func.count()).select_from(model).where(model.conversation_id == conversation_id)
        ).scalar_one()


@pytest.mark.parametrize("orchestration_environment", ["workflows"], indirect=True)
@pytest.mark.parametrize("write", ["append", "startup_state", "initial_items", "workflow"])
async def test_cancelled_child_create_settles_its_first_input_writes(
    auth_client, auth_app, peers, db_uri, monkeypatch, write
):
    """A child cancelled mid first-input write is undone once that write lands.

    The write's thread outlives the cancelled save, and appending items or labels needs
    no live session row, so deleting first would leave them behind. ``initial_items`` is
    the legacy seed a child under a runner-less parent appends instead, and ``workflow``
    is the plan marker a child started as a workflow run appends.
    """
    import asyncio
    import threading

    from sqlalchemy import event, select
    from sqlalchemy.orm import Session

    from omnigent.db.db_models import (
        SqlConversation,
        SqlConversationItem,
        SqlConversationLabel,
        SqlSessionJournalEntry,
    )
    from omnigent.server.startup_inputs import STARTUP_LABEL
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    source, target, _ = peers
    started, landed, deleted = threading.Event(), threading.Event(), threading.Event()
    held: list[str] = []
    store = auth_app.state.startup_inputs.conversations
    original = SqlAlchemyConversationStore.append
    delete = SqlAlchemyConversationStore.delete_conversation

    def hold(session_id):
        held.append(session_id)
        started.set()
        assert landed.wait(5)

    def hold_first_commit(session):
        if held or session.get_bind().engine is not store._conv_engine:
            return
        # Pause at the first commit exposing either half so a second write cannot mask a split.
        prompts = select(SqlConversationItem.conversation_id).where(
            SqlConversationItem.response_id == PENDING_INPUT_RESPONSE_ID
        )
        startups = select(SqlConversationLabel.conversation_id).where(
            SqlConversationLabel.key == STARTUP_LABEL
        )
        with store._conv_engine.connect() as connection:
            child_id = connection.scalar(
                select(SqlConversation.id).where(
                    SqlConversation.parent_conversation_id == source["id"],
                    SqlConversation.id.in_(prompts.union_all(startups)),
                )
            )
        if child_id is not None:
            hold(child_id)

    def held_write(self, session_id, payload, *args, **kwargs):
        if write == "append":
            first_input = payload and payload[0].response_id == PENDING_INPUT_RESPONSE_ID
        elif write == "initial_items":
            first_input = payload and payload[0].response_id == "seed"
        else:
            first_input = payload and payload[0].response_id.startswith("journal_")
        if first_input and session_id not in (source["id"], target["id"]):
            hold(session_id)
        return original(self, session_id, payload, *args, **kwargs)

    async def noted_delete(self, *args, **kwargs):
        result = await delete(self, *args, **kwargs)
        deleted.set()
        return result

    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", noted_delete)
    first = {"role": "user", "content": [{"type": "input_text", "text": "Go"}]}
    if write == "initial_items":
        from unittest.mock import AsyncMock

        # With no runner to dispatch to, the child appends the seed itself.
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=None)
        )
        body = {
            "agent_id": source["agent_id"],
            "parent_session_id": target["id"],
            "initial_items": [{"type": "message", "data": first}],
        }
    elif write == "workflow":
        saved = await auth_client.post(
            "/v1/workflows",
            json={
                "name": "Review changes",
                "description": "Review the local changes.",
                "steps": [
                    {"id": "review", "name": "Review the diff", "goal": "Find regressions."}
                ],
            },
        )
        assert saved.status_code == 200, saved.text
        body = {
            "agent_id": source["agent_id"],
            "parent_session_id": source["id"],
            "workflow_id": saved.json()["id"],
        }
    else:
        body = {
            "agent_id": source["agent_id"],
            "parent_session_id": source["id"],
            "host_type": "managed",
            "initial_input": {"type": "message", "data": first},
        }
    if write == "startup_state":
        event.listen(Session, "after_commit", hold_first_commit)
    else:
        monkeypatch.setattr(SqlAlchemyConversationStore, "append", held_write)
    request = asyncio.create_task(auth_client.post("/v1/sessions", json=body))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if write == "startup_state":
            [child_id] = held
            assert store.get_labels(child_id, (STARTUP_LABEL,)) == {STARTUP_LABEL: "pending"}
            [prompt] = store.list_pending_inputs(child_id)
            assert prompt.status == "in_progress"
            assert prompt.data.content[0]["text"] == "Go"
        request.cancel()
        # The undo waits for the write, so nothing is deleted while it is held.
        assert not await asyncio.to_thread(deleted.wait, 1)
        landed.set()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        landed.set()
        if write == "startup_state":
            event.remove(Session, "after_commit", hold_first_commit)
        await auth_app.state.startup_inputs.shutdown()
    [child_id] = held
    assert SqlAlchemyConversationStore(db_uri).get_conversation(child_id) is None
    assert _rows_for(db_uri, SqlConversationItem, child_id) == 0
    assert _rows_for(db_uri, SqlConversationLabel, child_id) == 0
    assert _rows_for(db_uri, SqlSessionJournalEntry, child_id) == 0


class _ListLabelSelection:
    """A deployment that records the whole selection in one JSON label."""

    def validate(self, request, services, *, spec, user_id):
        if "revoked" in services:
            from omnigent.errors import ErrorCode, OmnigentError

            raise OmnigentError("revoked", code=ErrorCode.FORBIDDEN)
        return tuple(services)

    def session_labels(self, services):
        return {"deployment.mcp_services": json.dumps(list(services))}

    def selected_services(self, labels):
        return tuple(json.loads(labels.get("deployment.mcp_services", "[]")))


@pytest.mark.parametrize(
    ("source_services", "inherited"),
    [(["github", "slack"], '["github", "slack"]'), (["github", "revoked"], None), ([], None)],
    ids=["inherits", "unusable-service", "no-selection"],
)
async def test_managed_worker_starts_with_the_source_mcp_services(
    auth_client, auth_app, peers, db_uri, monkeypatch, source_services, inherited
):
    import asyncio
    from dataclasses import replace

    from omnigent.server.managed_hosts import parse_sandbox_config
    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    if source_services:
        store.set_labels(source["id"], {"deployment.mcp_services": json.dumps(source_services)})
    # The worker runs in a new sandbox of a provider that records MCP services its own way.
    deployment = parse_sandbox_config(
        {"server_url": "https://managed-test.example.com", "providers": [{"provider": "modal"}]}
    )
    auth_app.state.sandbox_config = replace(
        deployment, configs=(replace(deployment.default, mcp_selection=_ListLabelSelection()),)
    )
    launched = asyncio.Event()
    release = asyncio.Event()

    async def launch(**kwargs):
        launched.set()
        await release.wait()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    try:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {"agent_id": source["agent_id"], "placement": "managed", "message": "Go"}
                ),
                server_client=auth_client,
                conversation_id=source["id"],
            )
        )
        assert "error" not in result, result
        await asyncio.wait_for(launched.wait(), timeout=2)
        labels = store.get_conversation(result["conversation_id"]).labels
        assert labels.get("deployment.mcp_services") == inherited
    finally:
        release.set()
        await auth_app.state.startup_inputs.shutdown()


@pytest.mark.parametrize("configured", [False, True])
async def test_managed_creation_requires_launchable_provider(
    auth_client, auth_app, peers, monkeypatch, configured
):
    from dataclasses import replace

    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    deployment = auth_app.state.sandbox_config
    auth_app.state.sandbox_config = (
        replace(deployment, configs=(replace(deployment.default, managed_launch_supported=False),))
        if configured
        else None
    )

    async def unexpected_creation(*args, **kwargs):
        pytest.fail("Unavailable managed creation must not create a session")

    monkeypatch.setattr(routes_core, "_create_session_from_existing_agent", unexpected_creation)
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": source["agent_id"], "placement": "managed"}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert "Managed sandboxes are unavailable" in result["detail"]


# The Chrome browser's session-write middleware must let these collection routes through.
@pytest.mark.parametrize("chrome_browser", [False, True])
async def test_orchestrated_endpoint_requires_source(
    auth_client, auth_app, peers, monkeypatch, chrome_browser
):
    from omnigent.server.routes.sessions import routes_core

    source, _, _ = peers
    if chrome_browser:
        auth_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "chrome_browser"})

    async def unexpected_creation(*args, **kwargs):
        pytest.fail("Missing source must not create a session")

    monkeypatch.setattr(routes_core, "_create_session_from_existing_agent", unexpected_creation)
    response = await auth_client.post(
        "/v1/sessions/orchestrated", json={"agent_id": source["agent_id"]}
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("before_admission", [False, True])
async def test_startup_queue_admission_and_replay(
    auth_client, auth_app, peers, db_uri, monkeypatch, before_admission
):
    from omnigent.server.startup_inputs import STARTUP_LABEL

    source, target, captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(target["id"], {STARTUP_LABEL: "pending"})
    startup = auth_app.state.startup_inputs
    accepts = startup.accepts
    refusal = "Messaging other sessions is disabled"

    def restrict_source():
        write_peer_session_messaging_override(False)

    async def check_startup(*args):
        result = await accepts(*args)
        assert result is True
        if before_admission:
            restrict_source()
        return result

    monkeypatch.setattr(startup, "accepts", check_startup)
    result = await _send(auth_client, source, target)
    pending = store.list_pending_inputs(target["id"])
    assert not captured.get("posts")
    if before_admission:
        assert refusal in result["detail"]
        assert pending == []
    else:
        assert result["queued"] is True
        assert len(pending) == 1
        restrict_source()
        await startup._deliver(auth_app, target["id"], pending[0])
        await startup._deliver(auth_app, target["id"], pending[0])
        delivered = [body for path, body in captured.get("posts", []) if path.endswith("/events")]
        assert len(delivered) == 1
        assert f"[Message from session {source['id']}]" in json.dumps(delivered)
        assert store.list_pending_inputs(target["id"]) == []
        assert refusal in (await _send(auth_client, source, target))["detail"]


@pytest.mark.parametrize("two_replica_stack", ["authenticated"], indirect=True)
@pytest.mark.parametrize("target_kind", ["root", "child", "side_chat"])
@pytest.mark.parametrize("legacy_host", [False, True])
async def test_peer_message_readdresses_across_replicas(
    two_replica_stack, db_uri, monkeypatch, target_kind, legacy_host
):
    import httpx

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.runner._entry import _RunnerDatabricksAuth
    from omnigent.server.routes import _host_launch, sessions
    from omnigent.server.routes._sessions.helpers import _get_runner_client_impl
    from tests.server.integration.test_sessions_permissions import _register_online_host

    stack = two_replica_stack
    source = await _create_session_as(stack.keyless_client, "", "alice")
    target = await _create_session_as(stack.tunnel_client, "", "alice")
    source_headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    _bind_runner(db_uri, target["id"])
    host_id = uuid4().hex
    _register_online_host(stack.tunnel_replica, host_id, "alice")
    stack.conv_store.set_host_id(target["id"], host_id, workspace="/worker")
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    captured = _stub_late_runner_bind(monkeypatch)
    capture_client = sessions._get_runner_client

    async def resolve_runner(session_id, router, **kwargs):
        if router is stack.tunnel_replica.state.runner_router:
            return await capture_client(session_id, router, **kwargs)
        return await _get_runner_client_impl(session_id, router, **kwargs)

    monkeypatch.setattr(sessions, "_get_runner_client", resolve_runner)
    if target_kind == "child":
        response = await stack.tunnel_client.post(
            "/v1/sessions",
            headers={"X-Forwarded-Email": "alice"},
            json={"agent_id": target["agent_id"], "parent_session_id": target["id"]},
        )
        assert response.status_code == 201, response.text
        target = response.json()
    elif target_kind == "side_chat":
        side = await _create_session_as(stack.tunnel_client, "", "alice")
        _bind_runner(db_uri, side["id"])
        stack.conv_store.set_labels(
            side["id"], {"omnigent.side_chat": "1", "omnigent.side_chat.source_id": target["id"]}
        )
        target = side
    captured.clear()
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "sender-host")
    received = []
    transports = [
        httpx.ASGITransport(app=app) for app in (stack.keyless_replica, stack.tunnel_replica)
    ]

    async def ingress(request):
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        on_target = key is None if legacy_host else key == host_id
        response = await transports[int(on_target)].handle_async_request(request)
        await response.aread()
        received.append((request.method, request.url.path, key, response.status_code))
        return response

    async with open_server_client(
        "http://sharded",
        headers=source_headers,
        auth=_RunnerDatabricksAuth(lambda: "test-bearer", "http://sharded"),
        transport=httpx.MockTransport(ingress),
    ) as client:
        result = await _send(client, source, target)
        assert client.headers[OMNIGENT_SLICE_KEY_HEADER] == "sender-host"
    assert result.get("queued") is True, result
    posts = [(key, status) for method, path, key, status in received if method == "POST"]
    # The first attempt uses the sender's key; a refusal re-resolves the target's host.
    assert posts == (
        [("sender-host", 400), (host_id, 400), (None, 202)]
        if legacy_host
        else [("sender-host", 400), (host_id, 202)]
    )
    delivered = [body for path, body in captured.get("posts", []) if path.endswith("/events")]
    assert len(delivered) == 1
    assert f"[Message from session {source['id']}]" in json.dumps(delivered)


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
@pytest.mark.parametrize("primed", [True, False], ids=["create_response_cached", "other_host"])
@pytest.mark.parametrize("keyed", [True, False], ids=["keyed_create", "unkeyed_create"])
async def test_sub_agent_requests_are_keyed_by_its_host_across_replicas(
    two_replica_stack, db_uri, monkeypatch, primed, keyed
):
    import httpx

    from omnigent import session_host
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.runner._entry import _RunnerDatabricksAuth
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
    from omnigent.server.routes import _host_launch, sessions
    from omnigent.server.routes._sessions import orchestration
    from omnigent.server.routes._sessions.helpers import _get_runner_client_impl
    from omnigent.stores.host_store import HostStore
    from tests.server.integration.test_sessions_permissions import _register_online_host

    stack = two_replica_stack
    parent = await _create_session_as(stack.keyless_client, "", "alice")
    sub_agent = await _create_session_as(stack.tunnel_client, "", "alice")
    headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, parent["id"])}
    _bind_runner(db_uri, sub_agent["id"])
    host_id = uuid4().hex
    _register_online_host(stack.tunnel_replica, host_id, "alice")
    HostStore(db_uri).bind_sandbox(host_id, provider="modal", sandbox_id="sandbox-b")
    stack.conv_store.set_host_id(sub_agent["id"], host_id, workspace="/worker")
    if keyed:
        # A create that requested this host id keys it: the refusal then names the host.
        stack.conv_store.set_labels(sub_agent["id"], {REQUESTED_HOST_ID_LABEL_KEY: host_id})
    monkeypatch.setattr(_host_launch, "_host_sharded", True)
    if primed:
        # The managed create response names the sub-agent's host; the runner caches it.
        session_host.set_session_host(sub_agent["id"], host_id)
    captured = _stub_late_runner_bind(monkeypatch)
    capture_client = sessions._get_runner_client

    async def resolve_runner(session_id, router, **kwargs):
        if router is stack.tunnel_replica.state.runner_router:
            return await capture_client(session_id, router, **kwargs)
        return await _get_runner_client_impl(session_id, router, **kwargs)

    monkeypatch.setattr(sessions, "_get_runner_client", resolve_runner)
    # A resumable sandbox provider: a host with no tunnel on the replica is woken, not refused.
    monkeypatch.setattr(orchestration, "host_resume_supported", lambda host, config: True)
    forced_wakes: list[str] = []

    async def count_wake(woken_host_id, *args, force=False, **kwargs):
        if force:
            forced_wakes.append(woken_host_id)

    monkeypatch.setattr("omnigent.server.managed_hosts.resume_managed_host", count_wake)
    captured.clear()
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "parent-host")
    transports = [
        httpx.ASGITransport(app=app) for app in (stack.keyless_replica, stack.tunnel_replica)
    ]
    # Every request about the sub-agent: (round, method, key, status, wrong_replica, is_lookup).
    seen: list[tuple[int, str, str | None, int, bool, bool]] = []
    current_round = 0

    async def ingress(request):
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        on_target = key == host_id
        response = await transports[int(on_target)].handle_async_request(request)
        await response.aread()
        if f"/v1/sessions/{sub_agent['id']}" in request.url.path:
            wrong = response.status_code == 400 and "wrong_replica" in response.text
            is_lookup = "include_items" in request.url.params
            seen.append(
                (current_round, request.method, key, response.status_code, wrong, is_lookup)
            )
        return response

    async with open_server_client(
        "http://sharded",
        headers=headers,
        auth=_RunnerDatabricksAuth(lambda: "test-bearer", "http://sharded"),
        transport=httpx.MockTransport(ingress),
    ) as client:
        for current_round in (1, 2, 3):
            result = await _send(client, parent, sub_agent, message=f"Round {current_round}")
            assert result.get("queued") is True, result
            items = await client.get(f"/v1/sessions/{sub_agent['id']}/items")
            assert items.status_code == 200, items.text
            status = await client.get(f"/v1/sessions/{sub_agent['id']}")
            assert status.status_code == 200, status.text

    wrong = [entry for entry in seen if entry[4]]
    if primed:
        # The cached host keys round 1 from its first request: no refusal, no lookup.
        assert wrong == [] and not any(entry[5] for entry in seen), seen
    else:
        # The runner's key is refused first, fast and without a wake, then the host serves.
        assert len(wrong) == 1 and wrong[0][0] == 1, seen
        assert seen[0][4] and seen[0][2] == "parent-host", seen
        # A refusal that names the host is retried on it directly; an unnamed one costs a lookup.
        assert sum(entry[5] for entry in seen) == (0 if keyed else 1), seen
    settled = [entry for entry in seen if not entry[4] and not entry[5]]
    assert settled and all(key == host_id for _, _, key, *_ in settled), seen
    # The keyless replica refuses the runner's key before any wake is kicked, primed or not.
    assert forced_wakes == [], forced_wakes
    delivered = [body for path, body in captured.get("posts", []) if path.endswith("/events")]
    assert len(delivered) == 3


@pytest.mark.parametrize("two_replica_stack", ["managed"], indirect=True)
async def test_managed_create_is_addressed_before_provisioning(
    two_replica_stack, db_uri, monkeypatch
):
    import asyncio

    import httpx

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.runner._entry import _RunnerDatabricksAuth
    from omnigent.server.routes.sessions import routes_core

    stack = two_replica_stack
    source = await _create_session_as(stack.keyless_client, "", "alice")
    headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", "sender-host")
    launched = asyncio.Event()
    captured = {}

    async def launch(**kwargs):
        captured.update(kwargs)
        launched.set()

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    transports = [
        httpx.ASGITransport(app=app) for app in (stack.keyless_replica, stack.tunnel_replica)
    ]
    reserved = []

    async def ingress(request):
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        if request.method == "POST":
            body = json.loads(request.content)
            assert key == body["host_id"] and key != "sender-host"
            reserved.append(key)
        response = await transports[int(key != "sender-host")].handle_async_request(request)
        await response.aread()
        return response

    async with open_server_client(
        "http://sharded",
        headers=headers,
        auth=_RunnerDatabricksAuth(lambda: "test-bearer", "http://sharded"),
        transport=httpx.MockTransport(ingress),
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": source["agent_id"],
                        "placement": "managed",
                        "message": "First task",
                    }
                ),
                server_client=client,
                conversation_id=source["id"],
            )
        )
    assert "error" not in result, result
    await asyncio.wait_for(launched.wait(), timeout=2)
    assert reserved == [captured["host_id"]]
    assert captured["host_registry"] is stack.tunnel_replica.state.host_registry
    worker = stack.conv_store.get_conversation(result["conversation_id"])
    assert worker.labels["omnigent.sandbox.requested_host_id"] == reserved[0]
    pending = stack.conv_store.list_pending_inputs(worker.id)
    assert len(pending) == 1
    assert (
        pending[0].data.content[0]["text"] == f"[Message from session {source['id']}]\nFirst task"
    )
    await stack.tunnel_replica.state.startup_inputs.shutdown()


@pytest.mark.parametrize("two_replica_stack", ["authenticated"], indirect=True)
@pytest.mark.parametrize("child_manager", [False, True])
@pytest.mark.parametrize("routing", ["host", "keyless", "wrong_replica", "disconnect", "offline"])
async def test_same_host_creation_across_replicas(
    two_replica_stack, db_uri, monkeypatch, child_manager, routing
):
    import httpx

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
    from omnigent.host.frames import HostLaunchRunnerFrame, HostStatFrame, decode_host_frame
    from omnigent.runner._entry import _RunnerDatabricksAuth
    from omnigent.server.routes import _host_launch
    from tests.server.integration.test_sessions_permissions import _register_online_host

    stack = two_replica_stack
    source = await _create_session_as(stack.tunnel_client, "", "alice")
    headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    host_id = uuid4().hex
    _register_online_host(stack.tunnel_replica, host_id, "alice")
    stack.conv_store.set_host_id(source["id"], host_id, workspace="/worker")
    manager = source
    if child_manager:
        response = await stack.tunnel_client.post(
            "/v1/sessions",
            headers=headers,
            json={"agent_id": source["agent_id"], "parent_session_id": source["id"]},
        )
        assert response.status_code == 201, response.text
        manager = response.json()
        assert stack.conv_store.get_conversation(manager["id"]).host_id is None
    before = {s.id for s in stack.conv_store.list_conversations().data}
    launches = []

    def answer_host(connection, payload):
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
            if routing in {"disconnect", "offline"}:
                # Workspace validation succeeded; the tunnel vanishes before launch.
                monkeypatch.setattr(
                    stack.tunnel_replica.state.host_registry, "get", lambda _: None
                )
        elif isinstance(frame, HostLaunchRunnerFrame):
            launches.append(frame)
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(stack.tunnel_replica.state.host_registry, "send_text", answer_host)
    monkeypatch.setattr(_host_launch, "_host_sharded", routing != "offline")
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "0" if routing == "keyless" else "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_SLICE_KEY", host_id)
    transports = [
        httpx.ASGITransport(app=app) for app in (stack.keyless_replica, stack.tunnel_replica)
    ]
    posts = []

    async def ingress(request):
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        on_target = key is None if routing in {"keyless", "wrong_replica"} else key == host_id
        response = await transports[int(on_target)].handle_async_request(request)
        await response.aread()
        if request.method == "POST":
            posts.append((key, response.status_code))
        return response

    async with open_server_client(
        "http://sharded",
        headers=headers,
        auth=_RunnerDatabricksAuth(lambda: "test-bearer", "http://sharded"),
        transport=httpx.MockTransport(ingress),
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_create",
                arguments=json.dumps(
                    {
                        "agent_id": source["agent_id"],
                        "placement": "same_host",
                        "title": "Review worker",
                    }
                ),
                server_client=client,
                conversation_id=manager["id"],
            )
        )
        if routing in {"disconnect", "offline"}:
            listing = json.loads(
                await execute_tool(
                    tool_name="sys_session_list",
                    arguments="{}",
                    server_client=client,
                    conversation_id=manager["id"],
                )
            )
            workers = [s for s in listing["sessions"] if s["title"] == result["title"]]
            assert len(workers) == 1
            recovered = json.loads(
                await execute_tool(
                    tool_name="sys_session_get_info",
                    arguments=json.dumps({"session_id": workers[0]["session_id"]}),
                    server_client=client,
                    conversation_id=manager["id"],
                )
            )
            assert recovered["agent_id"] == result["agent_id"]
            assert recovered["host_id"] == host_id
    created = {s.id for s in stack.conv_store.list_conversations().data} - before
    assert len(posts) == 1
    if routing in {"wrong_replica", "disconnect", "offline"}:
        assert "do not automatically retry" in result["error"], result
        assert posts == [(host_id, 409 if routing == "offline" else 400)]
        assert len(created) == (0 if routing == "wrong_replica" else 1)
        assert launches == []
    else:
        assert "error" not in result, result
        assert posts == [(None if routing == "keyless" else host_id, 201)]
        assert created == {result["conversation_id"]}
        worker = stack.conv_store.get_conversation(result["conversation_id"])
        assert worker.parent_conversation_id is None
        assert worker.host_id == host_id and worker.workspace == "/worker"
        assert len(launches) == 1 and launches[0].session_id == worker.id


@pytest.mark.parametrize(
    "entry", ["json", "multipart", "same_host", "managed", "mcp_same_host", "mcp_managed"]
)
async def test_nested_agent_gate_tracks_request_context_before_creation(
    auth_client, auth_app, peers, db_uri, monkeypatch, entry
):
    from omnigent.host.frames import HostLaunchRunnerFrame, HostStatFrame, decode_host_frame
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.sharing_settings import DefaultPublicSessions
    from tests.server.integration.test_sessions_permissions import (
        _register_online_host,
        build_agent_bundle,
    )

    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    auth_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    host_id = uuid4().hex
    _register_online_host(auth_app, host_id, "alice")
    store.set_host_id(source["id"], host_id, workspace="/tmp")
    launched = []

    def answer_host(connection, payload):
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
        else:
            assert isinstance(frame, HostLaunchRunnerFrame)
            launched.append(frame)
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", answer_host)

    async def launch(**kwargs):
        launched.append(kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    # Embedded deployments read their rollout service from the request context.
    enabled = ContextVar("nested_agents_enabled", default=False)

    class RequestFeatureFlags(FeatureFlags):
        def enabled(self, feature):
            return (
                enabled.get() if feature == Feature.SIBLING_SESSIONS else super().enabled(feature)
            )

    auth_app.state.feature_flags = resolve_feature_flags({})
    info = (await auth_client.get("/v1/info")).json()
    assert info["sibling_sessions"] is info["features"]["sibling_sessions"] is True
    auth_app.state.feature_flags = RequestFeatureFlags(resolve_feature_flags({}).enabled_features)
    sibling_id = None
    for active in (False, True, False):
        token = enabled.set(active)
        try:
            info = (await auth_client.get("/v1/info")).json()
            assert info["sibling_sessions"] is info["features"]["sibling_sessions"] is active
            before = {row.id for row in store.list_conversations().data}
            launches_before = len(launched)
            metadata = {"sibling_source_id": source["id"]}
            if entry == "multipart":
                response = await auth_client.post(
                    "/v1/sessions",
                    data={"metadata": json.dumps(metadata)},
                    files={
                        "bundle": (
                            "agent.tar.gz",
                            build_agent_bundle(name="nested-agent"),
                            "application/gzip",
                        )
                    },
                )
            elif entry == "json":
                response = await auth_client.post(
                    "/v1/sessions", json={"agent_id": source["agent_id"], **metadata}
                )
            elif entry.startswith("mcp_"):
                result = json.loads(
                    await execute_tool(
                        tool_name="sys_session_create",
                        arguments=json.dumps(
                            {
                                "agent_id": source["agent_id"],
                                "placement": entry.removeprefix("mcp_"),
                            }
                        ),
                        server_client=auth_client,
                        conversation_id=source["id"],
                    )
                )
                assert "error" not in result, result
                created_id = result["conversation_id"]
            else:
                response = await auth_client.post(
                    "/v1/sessions/orchestrated",
                    headers={ORCHESTRATION_SOURCE_HEADER: source["id"]},
                    json={
                        "agent_id": source["agent_id"],
                        "host_type": "managed" if entry == "managed" else "external",
                    },
                )
            if not active and entry in ("json", "multipart"):
                assert response.status_code == 403, response.text
                assert "Nested agents are disabled" in response.text
                assert {row.id for row in store.list_conversations().data} == before
                assert len(launched) == launches_before
                continue
            if not entry.startswith("mcp_"):
                assert response.status_code == 201, response.text
                created_id = response.json().get("id") or response.json()["session_id"]
            created = store.get_conversation(created_id)
            assert created.parent_conversation_id is None
            assert created.family_id == (source["id"] if active else None)
            assert {row.id for row in store.list_conversations().data} == before | {created_id}
            assert all(
                grant.user_id == "alice" for grant in permissions.list_for_session(created_id)[0]
            )
            if entry not in ("json", "multipart"):
                assert len(launched) == launches_before + 1
            if active:
                sibling_id = created_id
        finally:
            enabled.reset(token)
    assert sibling_id is not None
    assert (await auth_client.get(f"/v1/sessions/{sibling_id}")).status_code == 200
    assert (await _send(auth_client, source, {"id": sibling_id})).get("queued") is True
    for parent in ({}, {"parent_session_id": source["id"]}):
        ordinary = await auth_client.post(
            "/v1/sessions", json={"agent_id": source["agent_id"], **parent}
        )
        assert ordinary.status_code == 201, ordinary.text


@pytest.mark.parametrize("bundled", [False, True])
async def test_siblings_are_private_roots_and_owner_only_in_lists(
    auth_client, auth_app, peers, db_uri, bundled, monkeypatch
):
    from omnigent.server.sharing_settings import DefaultPublicSessions
    from tests.server.integration.test_sessions_permissions import build_agent_bundle

    source, target, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    # The target must sort ahead of the source even if they were created in the same second.
    source["created_at"] = min(source["created_at"], target["created_at"]) - 1
    set_created_at(db_uri, source["id"], source["created_at"])
    invalid = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"project_id": "", "family_pinned": True}
    )
    assert invalid.status_code == 400
    assert store.get_conversation(source["id"]).family_id is None
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("reader")
    permissions.grant("reader", source["id"], LEVEL_READ)
    auth_app.state.default_public_sessions = lambda: DefaultPublicSessions.ALL
    metadata = {"sibling_source_id": source["id"], "title": "Private sibling"}
    # Leave a distinct timestamp between the target and sibling for the side chat.
    monkeypatch.setattr(
        "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
        lambda: max(source["created_at"], target["created_at"]) + 2,
    )
    if bundled:
        response = await auth_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(metadata)},
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle(name="sibling-agent"),
                    "application/gzip",
                )
            },
        )
        sibling_id = response.json().get("session_id")
    else:
        response = await auth_client.post(
            "/v1/sessions", json={"agent_id": source["agent_id"], **metadata}
        )
        sibling_id = response.json().get("id")
    assert response.status_code == 201, response.text
    store = SqlAlchemyConversationStore(db_uri)
    sibling = store.get_conversation(sibling_id)
    assert sibling.parent_conversation_id is None and sibling.root_conversation_id == sibling.id
    assert sibling.family_id == source["id"]
    assert "omnigent.session_family_id" not in sibling.labels
    assert [grant.user_id for grant in permissions.list_for_session(sibling_id)[0]] == ["alice"]
    assert store.list_child_conversation_ids_by_parent([source["id"]])[source["id"]] == []
    renamed = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"title": "Parent planning"}
    )
    assert renamed.status_code == 200, renamed.text
    snapshot = await auth_client.get(f"/v1/sessions/{sibling_id}")
    assert snapshot.json()["family"]["id"] == source["id"]
    assert snapshot.json()["family"]["representative_title"] == "Parent planning"
    listing = await auth_client.get(
        "/v1/sessions", params={"limit": 1, "search_query": "Private sibling"}
    )
    assert [row["id"] for row in listing.json()["data"]] == [sibling_id]
    assert listing.json()["data"][0]["family"]["representative_title"] == "Parent planning"
    expanded = await auth_client.get(
        "/v1/sessions",
        params={"limit": 1, "search_query": "Private sibling", "expand_families": True},
    )
    assert [row["id"] for row in expanded.json()["data"]] == [sibling_id]
    expanded = await auth_client.get(
        "/v1/sessions",
        params={"limit": 1, "agent_id": sibling.agent_id, "expand_families": True},
    )
    assert {row["id"] for row in expanded.json()["data"]} == {source["id"], sibling_id}
    assert expanded.json()["page_boundary"]["id"] == sibling_id
    # Filtering a cursor side chat must not move the boundary into appended family context.
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY

    with monkeypatch.context() as clock:
        clock.setattr(
            "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch",
            lambda: sibling.created_at - 1,
        )
        hidden = store.create_conversation(
            conversation_id="f" * 32,
            agent_id=sibling.agent_id,
            labels={SIDE_CHAT_LABEL_KEY: "true"},
        )
    permissions.grant("alice", hidden.id, LEVEL_OWNER)
    filtered = (
        await auth_client.get(
            "/v1/sessions",
            params={"limit": 2, "agent_id": sibling.agent_id, "expand_families": True},
        )
    ).json()
    # Unbundled, the target shares the agent, so it takes the dropped side chat's slot;
    # otherwise the side chat stays the cursor. Either way family context is appended.
    last_listed = sibling if bundled else store.get_conversation(target["id"])
    assert filtered["last_id"] == (hidden.id if bundled else last_listed.id)
    assert filtered["page_boundary"] == {
        "id": last_listed.id,
        "created_at": last_listed.created_at,
        "updated_at": last_listed.updated_at,
    }
    assert {row["id"] for row in filtered["data"]} == {source["id"], sibling_id, last_listed.id}
    pinned = await auth_client.patch(
        f"/v1/sessions/{sibling_id}", json={"labels": {"omnigent.pinned": "1"}}
    )
    assert pinned.status_code == 200, pinned.text
    for expand in (False, True):
        pinned_page = await auth_client.get(
            "/v1/sessions", params={"pinned": True, "expand_families": expand}
        )
        assert {row["id"] for row in pinned_page.json()["data"]} == (
            {source["id"], sibling_id} if expand else {sibling_id}
        )
    ids = []
    after = None
    while True:
        page = (
            await auth_client.get(
                "/v1/sessions", params={"limit": 1, **({"after": after} if after else {})}
            )
        ).json()
        assert len(page["data"]) <= 1
        ids.extend(row["id"] for row in page["data"])
        if not page["has_more"]:
            break
        after = page["last_id"]
    assert len(ids) == len(set(ids))
    assert {source["id"], sibling_id} <= set(ids)
    for pin_request in ({"family_pinned": True}, {"labels": {"omnigent.pinned": "1"}}):
        refused_pin = await auth_client.patch(
            f"/v1/sessions/{source['id']}", json={**pin_request, "reasoning_effort": "bogus"}
        )
        assert refused_pin.status_code == 400
        assert not (await auth_client.get(f"/v1/sessions/{source['id']}")).json()["family"][
            "pinned"
        ]
    reader = {"X-Forwarded-Email": "reader"}
    snapshot = await auth_client.get(f"/v1/sessions/{source['id']}", headers=reader)
    assert snapshot.status_code == 200
    assert not snapshot.json().get("family")
    assert "family_id" not in snapshot.json()
    assert "omnigent.session_family_id" not in snapshot.json()["labels"]
    response = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"family_id": sibling_id}
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"] == ["body", "family_id"]
    assert store.get_conversation(source["id"]).family_id == source["id"]

    host_id = uuid4().hex
    auth_app.state.host_store.register_managed_host(
        host_id=host_id,
        name="Other sandbox",
        user_id="alice",
        token="test-token",
        provider="modal",
        sandbox_id="other-sandbox",
        token_expires_at=2_000_000_000,
    )
    refused = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            **metadata,
            "host_id": host_id,
            "workspace": "/work",
        },
    )
    assert refused.status_code == 403, refused.text
    assert "Only the source session's sandbox" in refused.text
    side = await auth_client.post(f"/v1/sessions/{source['id']}/fork", json={"side_chat": True})
    assert side.status_code == 201, side.text
    from_side = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": source["agent_id"], "sibling_source_id": side.json()["id"]},
    )
    assert from_side.status_code == 201, from_side.text
    assert store.get_conversation(from_side.json()["id"]).family_id == source["id"]

    monkeypatch.setattr("omnigent.server.routes.sessions.routes_core._SESSION_LIST_BATCH_SIZE", 2)
    monkeypatch.setattr("omnigent.server.session_families._FAMILY_GRANT_BATCH_SIZE", 2)
    list_grants = SqlAlchemyPermissionStore.list_for_sessions
    grant_sizes = []
    is_admin = SqlAlchemyPermissionStore.is_admin
    admin_checks = []

    def counted_is_admin(self, user_id):
        admin_checks.append(user_id)
        return is_admin(self, user_id)

    def bounded_grants(self, ids, *, user_id=None):
        grant_sizes.append(len(ids))
        assert len(ids) <= 2
        return list_grants(self, ids, user_id=user_id)

    monkeypatch.setattr(SqlAlchemyPermissionStore, "list_for_sessions", bounded_grants)
    monkeypatch.setattr(SqlAlchemyPermissionStore, "is_admin", counted_is_admin)
    expanded = await auth_client.get("/v1/sessions", params={"expand_families": True})
    assert expanded.status_code == 200, expanded.text
    assert {row["id"] for row in expanded.json()["data"]} == {
        source["id"],
        peers[1]["id"],
        sibling_id,
        from_side.json()["id"],
    }
    assert grant_sizes.count(2) >= 3
    assert admin_checks == ["alice"]
    permissions.grant("reader", source["id"], LEVEL_EDIT)
    response = await auth_client.post(
        "/v1/sessions", json={"agent_id": source["agent_id"], **metadata}
    )
    assert response.status_code == 201, response.text


@pytest.mark.parametrize(
    "policy,target,allowed,transport",
    [
        (policy, target, allowed, transport)
        for policy, target, allowed in [
            ("current_host", "current", True),
            ("current_host", "other", False),
            ("current_host", "managed", False),
            ("current_host", "unbound", False),
            ("current_host_or_new_sandbox", "current", True),
            ("current_host_or_new_sandbox", "other", False),
            ("current_host_or_new_sandbox", "managed", True),
            ("current_host_or_new_sandbox", "unbound", False),
            ("any_host", "current", True),
            ("any_host", "other", True),
            ("any_host", "managed", True),
            ("any_host", "unbound", True),
        ]
        for transport in ("json", "bundled", "orchestrated")
        if transport != "orchestrated" or target in {"current", "managed"}
    ],
)
async def test_sibling_destination_policy_is_enforced_before_creation(
    auth_client, auth_app, peers, db_uri, monkeypatch, policy, target, allowed, transport
):
    from omnigent.host.frames import HostLaunchRunnerFrame, HostStatFrame, decode_host_frame
    from omnigent.server.routes.sessions import routes_core
    from omnigent.server.sharing_settings import SiblingSessionDestinations
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, _ = peers
    source_host, other_host = uuid4().hex, uuid4().hex
    for host_id in (source_host, other_host):
        _register_online_host(auth_app, host_id, "alice")
        auth_app.state.host_store.upsert_on_connect(host_id, host_id, "alice")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_host_id(source["id"], source_host, workspace="/source")
    auth_app.state.sibling_session_destinations = lambda: SiblingSessionDestinations(policy)

    traffic = []

    def answer_host(connection, payload):
        traffic.append(payload)
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", answer_host)

    async def finish_managed_launch(**kwargs):
        traffic.append(kwargs)

    monkeypatch.setattr(routes_core, "_run_managed_launch", finish_managed_launch)
    body = {"agent_id": source["agent_id"], "sibling_source_id": source["id"]}
    if target in {"current", "other"}:
        body.update(
            {
                "host_id": source_host if target == "current" else other_host,
                "workspace": f"/{target}",
            }
        )
    elif target == "managed":
        body["host_type"] = "managed"

    before = {session.id for session in store.list_conversations().data}
    if transport == "bundled":
        from tests.server.integration.test_sessions_permissions import build_agent_bundle

        body.pop("agent_id")
        response = await auth_client.post(
            "/v1/sessions",
            data={"metadata": json.dumps(body)},
            files={
                "bundle": (
                    "agent.tar.gz",
                    build_agent_bundle(name="policy-worker"),
                    "application/gzip",
                )
            },
        )
    elif transport == "orchestrated":
        from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

        # Runners identify the source through the header; the server derives placement.
        for key in ("sibling_source_id", "host_id", "workspace"):
            body.pop(key, None)
        response = await auth_client.post(
            "/v1/sessions/orchestrated",
            json=body,
            headers={
                ORCHESTRATION_SOURCE_HEADER: source["id"],
            },
        )
    else:
        response = await auth_client.post("/v1/sessions", json=body)
    assert response.status_code == (201 if allowed else 403), response.text
    created = {session.id for session in store.list_conversations().data} - before
    assert len(created) == int(allowed)
    if not allowed:
        assert "server policy" in response.text
        assert traffic == []


@pytest.mark.parametrize(
    "auth_app",
    [
        {"sibling_session_destinations": "current_host"},
        {"sibling_session_destinations": lambda: "current_host"},
    ],
    ids=["pinned", "pinned-callable"],
    indirect=True,
)
async def test_pinned_sibling_destinations_are_enforced_at_creation(auth_client, peers, db_uri):
    from omnigent.server.sharing_settings import (
        SiblingSessionDestinations,
        write_sibling_session_destinations_override,
    )

    source, _, _ = peers
    # The admin setting allows any host; the pin still refuses a managed nested agent.
    write_sibling_session_destinations_override(SiblingSessionDestinations.ANY_HOST)
    store = SqlAlchemyConversationStore(db_uri)
    before = {session.id for session in store.list_conversations().data}
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "sibling_source_id": source["id"],
            "host_type": "managed",
        },
    )
    assert response.status_code == 403, response.text
    assert "server policy" in response.text
    assert {session.id for session in store.list_conversations().data} == before


@pytest.mark.parametrize(
    "policy,binding,enabled,allowed",
    [
        (policy, binding, True, binding == "same")
        for policy in ("current_host", "current_host_or_new_sandbox")
        for binding in ("same", "other", "unbound", "unknown", "ambiguous")
    ]
    + [
        ("any_host", "unbound", True, True),
        ("current_host", "unbound", False, True),
    ],
)
async def test_sibling_destination_policy_checks_runner_reassignment(
    auth_client, auth_app, peers, db_uri, policy, binding, enabled, allowed
):
    from omnigent.server.sharing_settings import SiblingSessionDestinations

    source, target, captured = peers
    store = SqlAlchemyConversationStore(db_uri)
    host_id = uuid4().hex
    if binding != "unknown":
        store.set_host_id(source["id"], host_id, workspace="/source")
    if binding != "unbound":
        target_host = uuid4().hex if binding == "other" else host_id
        store.set_host_id(target["id"], target_host, workspace="/target")
    runner_id = store.get_conversation(source["id"]).runner_id
    if binding == "ambiguous":
        store.create_conversation(
            agent_id=None, host_id=uuid4().hex, workspace="/other", runner_id=runner_id
        )
    store.add_new_sibling(source["id"], target["id"], user_id="alice")
    auth_app.state.sibling_session_destinations = lambda: SiblingSessionDestinations(policy)
    if not enabled:
        auth_app.state.feature_flags = resolve_feature_flags(
            {FEATURES_ENV_VAR: "-sibling_sessions"}
        )
    previous = store.get_conversation(target["id"])
    captured.clear()

    response = await auth_client.patch(
        f"/v1/sessions/{target['id']}", json={"runner_id": runner_id}
    )

    assert response.status_code == (200 if allowed else 403), response.text
    saved = store.get_conversation(target["id"])
    assert saved.host_id == previous.host_id
    assert saved.workspace == previous.workspace
    if allowed:
        assert saved.runner_id == runner_id
        assert captured.get("posts")
    else:
        assert saved.runner_id == previous.runner_id
        assert "server policy" in response.text
        assert not captured.get("posts")


async def test_family_project_removal_precedes_archive(auth_client, peers, db_uri):
    source, _, _ = peers
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": source["agent_id"],
            "sibling_source_id": source["id"],
        },
    )
    assert response.status_code == 201, response.text
    sibling_id = response.json()["id"]
    store = SqlAlchemyConversationStore(db_uri)
    pinned = await auth_client.patch(
        f"/v1/sessions/{source['id']}",
        json={"labels": {"omnigent.pinned": "1" * 300}, "title": "Pinned family"},
    )
    assert pinned.status_code == 200, pinned.text
    assert pinned.json()["title"] == "Pinned family"
    for session_id in (source["id"], sibling_id):
        snapshot = (await auth_client.get(f"/v1/sessions/{session_id}")).json()
        assert snapshot["family"]["pinned_at"] == "1" * 256
    # A legacy personal pin must not divert the representative's family action.
    from omnigent.stores.conversation_store import pinned_label_key

    cleared = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"labels": {"omnigent.pinned": ""}}
    )
    assert cleared.status_code == 200, cleared.text
    store.set_labels(source["id"], {pinned_label_key("alice"): "old-pin"})
    repinned = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"labels": {"omnigent.pinned": "42"}}
    )
    assert repinned.status_code == 200, repinned.text
    assert repinned.json()["family"]["pinned_at"] == "42"
    unpinned = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"labels": {"omnigent.pinned": ""}}
    )
    assert unpinned.status_code == 200, unpinned.text
    assert not unpinned.json()["family"]["pinned"]
    assert "omnigent.pinned" not in unpinned.json()["labels"]
    assert pinned_label_key("alice") not in store.get_conversation(source["id"]).labels
    pins = (await auth_client.get("/v1/sessions", params={"pinned": True})).json()["data"]
    assert source["id"] not in {row["id"] for row in pins}
    repinned = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"labels": {"omnigent.pinned": "42"}}
    )
    assert repinned.status_code == 200, repinned.text
    store.set_conversation_project(source["id"], "a" * 32)
    updated = await auth_client.patch(
        f"/v1/sessions/{source['id']}",
        json={"labels": {"omni_project": "Stray"}},
    )
    assert updated.status_code == 200, updated.text
    assert store.get_conversation(source["id"]).labels["omni_project"] == "Stray"
    for member in store.get_session_family(source["id"]):
        assert member.project_id == "a" * 32
    updated_sibling = await auth_client.patch(
        f"/v1/sessions/{sibling_id}", json={"labels": {"omni_project": "Sibling note"}}
    )
    assert updated_sibling.status_code == 200, updated_sibling.text
    assert store.get_conversation(sibling_id).labels["omni_project"] == "Sibling note"
    refused = await auth_client.patch(f"/v1/sessions/{sibling_id}", json={"project_id": ""})
    assert refused.status_code == 409, refused.text
    removed = await auth_client.patch(
        f"/v1/sessions/{source['id']}",
        json={
            "archived": True,
            "project_id": "",
            "labels": {"omni_project": ""},
        },
    )
    assert removed.status_code == 200, removed.text
    assert store.get_conversation(source["id"]).archived
    assert not store.get_conversation(sibling_id).archived
    assert store.get_conversation(sibling_id).project_id is None
    store.update_conversation(sibling_id, archived=True)
    snapshot = (await auth_client.get(f"/v1/sessions/{source['id']}")).json()
    assert snapshot["family"]["representative_id"] == source["id"]

    unpinned = await auth_client.patch(
        f"/v1/sessions/{source['id']}", json={"labels": {"omnigent.pinned": ""}}
    )
    assert unpinned.status_code == 200, unpinned.text
    for session_id in (source["id"], sibling_id):
        snapshot = (await auth_client.get(f"/v1/sessions/{session_id}")).json()
        assert not snapshot["family"]["pinned"]
        store.update_conversation(session_id, archived=False)
    snapshot = (await auth_client.get(f"/v1/sessions/{source['id']}")).json()
    assert not snapshot["family"]["pinned"]


@pytest.mark.parametrize("scenario", ["allowed", "foreign_host", "restricted"])
@pytest.mark.parametrize("nested", [False, True])
async def test_scripted_host_worktree_respects_ownership_and_policy(
    auth_client, auth_app, peers, db_uri, monkeypatch, scenario, nested
):
    from omnigent.host.frames import (
        HostCreateWorktreeFrame,
        HostLaunchRunnerFrame,
        HostStatFrame,
        decode_host_frame,
    )
    from omnigent.server.sharing_settings import SiblingSessionDestinations
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, _, _ = peers
    auth_app.state.feature_flags = resolve_feature_flags(
        {
            FEATURES_ENV_VAR: "scripted_sessions,"
            + ("sibling_sessions" if nested else "-sibling_sessions")
        }
    )
    host = uuid4().hex
    owner = "bob" if scenario == "foreign_host" else "alice"
    _register_online_host(auth_app, host, owner)
    auth_app.state.host_store.upsert_on_connect(host, "review-host", owner)
    store = SqlAlchemyConversationStore(db_uri)
    # A hostless caller can choose an owned host when destination policy allows it.
    if scenario == "restricted":
        auth_app.state.sibling_session_destinations = lambda: (
            SiblingSessionDestinations.CURRENT_HOST
        )
    frames = []

    def answer_host(connection, payload):
        frame = decode_host_frame(payload)
        frames.append(frame)
        assert connection.host_id == host
        if isinstance(frame, HostStatFrame):
            connection.pending_stats[frame.request_id].set_result(
                {"status": "ok", "exists": True, "type": "directory", "canonical_path": frame.path}
            )
        elif isinstance(frame, HostCreateWorktreeFrame):
            connection.pending_create_worktrees[frame.request_id].set_result(
                {"status": "ok", "worktree_path": "/repos/review", "branch": frame.branch_name}
            )
        elif isinstance(frame, HostLaunchRunnerFrame):
            connection.pending_launches[frame.request_id].set_result({"status": "launched"})
        else:
            pytest.fail(f"Unexpected host frame: {frame}")

    monkeypatch.setattr(auth_app.state.host_registry, "send_text", answer_host)
    before = {s.id for s in store.list_conversations().data}
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": source["agent_id"],
                    "placement": "host",
                    "host_id": host,
                    "workspace": "/repos/example",
                    "git": {"branch_name": "review", "base_branch": "main"},
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    if scenario != "allowed":
        assert "error" in result, result
        assert {s.id for s in store.list_conversations().data} == before
        assert not frames
        return
    assert "error" not in result, result
    created = store.get_conversation(result["conversation_id"])
    assert created.host_id == host
    assert created.workspace == "/repos/review"
    assert created.parent_conversation_id is None
    worktree = next(f for f in frames if isinstance(f, HostCreateWorktreeFrame))
    assert worktree.branch_name == "review" and worktree.base_branch == "main"
    launch = next(f for f in frames if isinstance(f, HostLaunchRunnerFrame))
    assert launch.workspace == "/repos/review"


@pytest.mark.parametrize(
    "scenario",
    [
        "allowed",
        "disabled",
        "read_only_target",
        "edit_only_target",
        "missing_source",
        "legacy_disabled",
    ],
)
async def test_scripted_pr_link_checks_source_and_target(
    auth_client, auth_app, peers, db_uri, monkeypatch, scenario
):
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes import _host_filesystem
    from omnigent.server.routes.sessions import routes_resources
    from tests.server.integration.test_sessions_permissions import _register_online_host

    source, target, _ = peers
    auth_app.state.feature_flags = resolve_feature_flags(
        {
            FEATURES_ENV_VAR: "-scripted_sessions"
            if scenario in ("disabled", "legacy_disabled")
            else "scripted_sessions"
        }
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    if scenario in ("read_only_target", "edit_only_target"):
        target = await _create_session_as(auth_client, "", "bob")
        level = LEVEL_READ if scenario == "read_only_target" else LEVEL_EDIT
        permissions.grant("alice", target["id"], level)
    host = uuid4().hex
    _register_online_host(auth_app, host, "alice")
    SqlAlchemyConversationStore(db_uri).set_host_id(target["id"], host, workspace="/repo")

    # Exercise the host fallback after the remote runner reports it is offline.
    async def offline_runner(*args, **kwargs):
        raise OmnigentError("Runner offline", code=ErrorCode.RUNNER_UNAVAILABLE)

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", offline_runner)
    captured = []

    async def write(**kwargs):
        captured.append(kwargs)
        return {"object": "session.github.info", "prs": []}

    monkeypatch.setattr(_host_filesystem, "write_workspace_from_host", write)
    path = f"/v1/sessions/{target['id']}/resources/github/prs"
    if scenario != "legacy_disabled":
        path += "/orchestrated"
    headers = {"X-Forwarded-Email": "alice"}
    if scenario != "missing_source":
        headers[ORCHESTRATION_SOURCE_HEADER] = source["id"]
    response = await auth_client.post(
        path,
        headers=headers,
        json={"url": "https://github.com/example/repo/pull/1", "action": "attach"},
    )
    if scenario != "allowed":
        assert response.status_code == 403, response.text
        if scenario == "edit_only_target":
            # A valid source the caller owns, so only the target's owner check refuses it.
            assert response.json()["error"]["message"] == OWNER_ONLY_CHANGES_MESSAGE
        assert not captured
        return
    assert response.status_code == 200, response.text
    assert len(captured) == 1
    assert captured[0]["op"] == "github_prs_update"
    assert captured[0]["params"]["session_id"] == target["id"]
    # An agent's link asks the host for only the session's links, not a full panel read.
    assert captured[0]["params"]["reply"] == "association"


@pytest.mark.parametrize("chrome_browser", [False, True])
@pytest.mark.parametrize("enabled,source_header", [(False, True), (True, False)])
async def test_explicit_host_endpoint_refuses_without_capability_or_source(
    auth_client, auth_app, peers, db_uri, enabled, source_header, chrome_browser
):
    source, _, _ = peers
    features = "scripted_sessions" if enabled else "-scripted_sessions"
    auth_app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: f"{features},chrome_browser" if chrome_browser else features}
    )
    store = SqlAlchemyConversationStore(db_uri)
    before = {session.id for session in store.list_conversations().data}
    response = await auth_client.post(
        "/v1/sessions/orchestrated/host",
        headers={ORCHESTRATION_SOURCE_HEADER: source["id"]} if source_header else {},
        json={"agent_id": source["agent_id"], "host_id": uuid4().hex, "workspace": "/repo"},
    )
    assert response.status_code == 403, response.text
    assert {session.id for session in store.list_conversations().data} == before


async def test_owner_moves_one_session_into_and_out_of_a_nest(auth_client, peers, db_uri):
    source, moved, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    peer = store.create_conversation(agent_id=source["agent_id"])
    store.add_new_sibling(source["id"], peer.id, user_id="alice")
    joined = await auth_client.patch(
        f"/v1/sessions/{moved['id']}", json={"nest_source_id": source["id"]}
    )
    assert joined.status_code == 200, joined.text
    assert joined.json()["family"]["id"] == source["id"]
    refused = await auth_client.patch(
        f"/v1/sessions/{moved['id']}", json={"nest_source_id": None, "title": "Mixed"}
    )
    assert refused.status_code == 400
    foreign = await _create_session_as(auth_client, "", "bob")
    refused = await auth_client.patch(
        f"/v1/sessions/{moved['id']}", json={"nest_source_id": foreign["id"]}
    )
    assert refused.status_code == 403
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant("bob", moved["id"], LEVEL_EDIT)
    refused = await auth_client.patch(
        f"/v1/sessions/{moved['id']}",
        json={"nest_source_id": None},
        headers={"X-Forwarded-Email": "bob"},
    )
    assert refused.status_code == 403
    detached = await auth_client.patch(
        f"/v1/sessions/{moved['id']}", json={"nest_source_id": None}
    )
    assert detached.status_code == 200, detached.text
    assert detached.json().get("family") is None
    assert {row.id for row in store.get_session_family(source["id"])} == {source["id"], peer.id}


# The launch memory a create writes for a Claude Code session.
_CLAUDE_LAUNCH_MEMORY_LABEL = "omnigent.claude_native.launch_permission_mode"


@pytest.mark.parametrize("placement", ["managed", "child"])
async def test_sourced_create_keeps_its_requested_claude_mode_on_relaunch(
    auth_client, peers, db_uri, monkeypatch, placement
):
    """A validated mode a sourced create asks for is its own provenance, so a relaunch keeps it."""
    from omnigent.harnesses.claude_native.bridge import _safe_stored_permission_args
    from omnigent.server.routes.sessions import routes_core

    async def launch(**kwargs):
        pass

    monkeypatch.setattr(routes_core, "_run_managed_launch", launch)
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {"agent_id": worker_agent_id, "placement": placement, "permission_mode": "auto"}
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result.get("conversation_id"), result
    worker = SqlAlchemyConversationStore(db_uri).get_conversation(result["conversation_id"])
    assert worker.terminal_launch_args == ["--permission-mode", "auto"]
    assert worker.labels[_CLAUDE_LAUNCH_MEMORY_LABEL] == "auto"
    assert _safe_stored_permission_args(
        worker.terminal_launch_args, worker.labels[_CLAUDE_LAUNCH_MEMORY_LABEL]
    ) == ["--permission-mode", "auto"]


async def test_unnamed_child_keeps_its_requested_claude_mode(auth_client, peers, db_uri):
    """An unnamed child that asks for a guarded mode remembers it, as a top-level create does."""
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "permission_mode": "auto",
        },
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--permission-mode", "auto"]
    assert child.labels[_CLAUDE_LAUNCH_MEMORY_LABEL] == "auto"


@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
async def test_sourced_create_refuses_an_approval_skipping_claude_mode(
    auth_client, peers, db_uri, mode
):
    """An agent-requested mode that skips approval is refused before anything is created."""
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    store = SqlAlchemyConversationStore(db_uri)
    before = {conversation.id for conversation in store.list_conversations().data}
    result = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps({"agent_id": worker_agent_id, "permission_mode": mode}),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert "skips approval" in json.dumps(result), result
    assert {conversation.id for conversation in store.list_conversations().data} == before


async def test_mode_less_child_spec_does_not_remember_an_inherited_mode(
    auth_client, peers, db_uri
):
    """An inherited mode is no owner choice when the child's own spec names none."""
    from omnigent.harnesses.claude_native.bridge import _safe_stored_permission_args

    source, _, _ = peers
    # The parent's pane shows auto, but no owner choice was ever pinned for it.
    _set_native_parent(
        db_uri,
        source["id"],
        ("claude-native", {"omnigent.claude_native.permission_mode": "auto"}, None),
    )
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    response = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": worker_agent_id, "parent_session_id": source["id"]},
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--permission-mode", "auto"]
    assert _CLAUDE_LAUNCH_MEMORY_LABEL not in child.labels
    # Without memory only an approval-skipping mode is dropped; auto asks for approval.
    assert _safe_stored_permission_args(
        child.terminal_launch_args, child.labels.get(_CLAUDE_LAUNCH_MEMORY_LABEL)
    ) == ["--permission-mode", "auto"]


async def test_child_spec_that_declares_its_mode_remembers_it(auth_client, peers, db_uri):
    """A child whose own spec declares the guarded mode keeps it across relaunches."""
    source, _, _ = peers
    _set_native_parent(
        db_uri,
        source["id"],
        ("claude-native", {"omnigent.claude_native.permission_mode": "auto"}, None),
    )
    worker_agent_id = await _upload_native_worker(
        auth_client, harness="claude-native", permission_mode="auto"
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={"agent_id": worker_agent_id, "parent_session_id": source["id"]},
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--permission-mode", "auto"]
    assert child.labels[_CLAUDE_LAUNCH_MEMORY_LABEL] == "auto"


# --- Nested sessions start in the permission mode of the session they came from. ---

_CLAUDE_OWNER_LAUNCHED_BYPASS = (
    "claude-native",
    {_CLAUDE_LAUNCH_MEMORY_LABEL: "bypassPermissions"},
    ["--permission-mode", "bypassPermissions"],
)
_CLAUDE_PLANTED_BYPASS = (
    "claude-native",
    {"omnigent.claude_native.permission_mode": "bypassPermissions"},
    None,
)
_CODEX_FULL_ACCESS_PARENT = (
    "codex-native",
    {"omnigent.codex_native.approval_mode": "full-access"},
    PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
)
_CODEX_BYPASS_PARENT = (
    "codex-native",
    {
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1",
        "omnigent.codex_native.approval_mode": "full-access",
    },
    [],
)


def _claude_parent(mode: str) -> tuple[str, dict[str, str], None]:
    return ("claude-native", {"omnigent.claude_native.permission_mode": mode}, None)


_INHERITANCE_CASES = [
    pytest.param(
        _claude_parent("auto"),
        "claude-native",
        ["--permission-mode", "auto"],
        {},
        id="claude-auto",
    ),
    pytest.param(
        _claude_parent("plan"),
        "claude-native",
        ["--permission-mode", "plan"],
        {},
        id="claude-plan",
    ),
    pytest.param(
        _claude_parent("default"),
        "claude-native",
        ["--permission-mode", "default"],
        {},
        id="claude-default",
    ),
    pytest.param(
        _claude_parent("plan"),
        "codex-native",
        PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"],
        {},
        id="claude-plan-to-codex",
    ),
    pytest.param(
        _CLAUDE_OWNER_LAUNCHED_BYPASS,
        "claude-native",
        ["--permission-mode", "bypassPermissions"],
        {_CLAUDE_LAUNCH_MEMORY_LABEL: "bypassPermissions"},
        id="claude-owner-launched-bypass-keeps-memory",
    ),
    pytest.param(
        _CLAUDE_OWNER_LAUNCHED_BYPASS,
        "codex-native",
        PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
        {},
        id="claude-bypass-to-codex-full-access",
    ),
    pytest.param(
        _CODEX_APPROVE_PARENT,
        "codex-native",
        PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
        {},
        id="codex-approve-for-me",
    ),
    pytest.param(
        _CODEX_FULL_ACCESS_PARENT,
        "codex-native",
        PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
        {},
        id="codex-full-access",
    ),
    pytest.param(
        _CODEX_BYPASS_PARENT,
        "codex-native",
        None,
        {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"},
        id="codex-bypass-keeps-its-label",
    ),
    pytest.param(
        _CODEX_BYPASS_PARENT,
        "claude-native",
        ["--permission-mode", "bypassPermissions"],
        {_CLAUDE_LAUNCH_MEMORY_LABEL: "bypassPermissions"},
        id="codex-bypass-to-claude",
    ),
    pytest.param(
        _CODEX_APPROVE_PARENT,
        "claude-native",
        ["--permission-mode", "auto"],
        {},
        id="codex-approve-for-me-to-claude",
    ),
]


async def _created_nested(auth_client, worker_agent_id, extra, db_uri):
    response = await auth_client.post("/v1/sessions", json={"agent_id": worker_agent_id, **extra})
    assert response.status_code == 201, response.text
    return SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])


def _assert_labels(session, expected_labels):
    for key, value in expected_labels.items():
        assert session.labels.get(key) == value, (key, session.labels)
    if CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in expected_labels:
        assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in session.labels
    if _CLAUDE_LAUNCH_MEMORY_LABEL not in expected_labels:
        assert _CLAUDE_LAUNCH_MEMORY_LABEL not in session.labels


@pytest.mark.parametrize(
    ("source_parent", "child_harness", "expected", "labels"), _INHERITANCE_CASES
)
@pytest.mark.parametrize("flow", ["json-sibling", "json-parent"])
async def test_nested_json_session_starts_in_its_sources_mode(
    auth_client, peers, db_uri, flow, source_parent, child_harness, expected, labels
):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], source_parent)
    worker_agent_id = await _upload_native_worker(auth_client, harness=child_harness)
    link = (
        {"sibling_source_id": source["id"]}
        if flow == "json-sibling"
        else {"parent_session_id": source["id"]}
    )
    child = await _created_nested(auth_client, worker_agent_id, link, db_uri)
    assert child.terminal_launch_args == expected
    if source_parent is _CLAUDE_OWNER_LAUNCHED_BYPASS or source_parent[0] == "codex-native":
        _assert_labels(child, labels)


@pytest.mark.parametrize("flow", ["json-sibling", "json-parent"])
async def test_a_planted_reported_bypass_is_not_inherited(auth_client, peers, db_uri, flow):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _CLAUDE_PLANTED_BYPASS)
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    link = (
        {"sibling_source_id": source["id"]}
        if flow == "json-sibling"
        else {"parent_session_id": source["id"]}
    )
    child = await _created_nested(auth_client, worker_agent_id, link, db_uri)
    assert child.terminal_launch_args is None
    assert _CLAUDE_LAUNCH_MEMORY_LABEL not in child.labels


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {"permission_mode": "default"}, ["--permission-mode", "default"], id="permission-mode"
        ),
        pytest.param(
            {"terminal_launch_args": ["--permission-mode", "default"]},
            ["--permission-mode", "default"],
            id="launch-args",
        ),
        pytest.param({"terminal_launch_args": []}, None, id="empty-launch-args"),
    ],
)
@pytest.mark.parametrize("flow", ["json-sibling", "json-parent"])
async def test_an_explicit_request_beats_the_inherited_mode(
    auth_client, peers, db_uri, flow, overrides, expected
):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _claude_parent("auto"))
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    link = (
        {"sibling_source_id": source["id"]}
        if flow == "json-sibling"
        else {"parent_session_id": source["id"]}
    )
    child = await _created_nested(auth_client, worker_agent_id, {**link, **overrides}, db_uri)
    assert child.terminal_launch_args == expected or (
        expected is None and not child.terminal_launch_args
    )


async def test_an_explicit_codex_bypass_label_beats_the_inherited_mode(auth_client, peers, db_uri):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _CODEX_APPROVE_PARENT)
    worker_agent_id = await _upload_native_worker(auth_client, harness="codex-native")
    child = await _created_nested(
        auth_client,
        worker_agent_id,
        {
            "sibling_source_id": source["id"],
            "labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"},
        },
        db_uri,
    )
    assert child.terminal_launch_args is None
    assert child.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1"


@pytest.mark.parametrize("flow", ["json-sibling", "json-parent"])
async def test_an_agent_spec_that_pins_a_mode_beats_the_inherited_one(
    auth_client, peers, db_uri, flow
):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _claude_parent("auto"))
    worker_agent_id = await _upload_native_worker(
        auth_client, harness="claude-native", permission_mode="plan"
    )
    link = (
        {"sibling_source_id": source["id"]}
        if flow == "json-sibling"
        else {"parent_session_id": source["id"]}
    )
    child = await _created_nested(auth_client, worker_agent_id, link, db_uri)
    assert child.terminal_launch_args == ["--permission-mode", "plan"]


async def test_a_nested_agent_takes_the_mode_of_the_session_it_was_added_from(
    auth_client, peers, db_uri
):
    source, _, _ = peers
    store = SqlAlchemyConversationStore(db_uri)
    _set_native_parent(db_uri, source["id"], _claude_parent("auto"))
    worker_agent_id = await _upload_native_worker(auth_client, harness="claude-native")
    clicked = store.create_conversation(
        agent_id=source["agent_id"], parent_conversation_id=source["id"], workspace="/tmp"
    )
    SqlAlchemyPermissionStore(db_uri).grant("alice", clicked.id, LEVEL_OWNER)
    _set_native_parent(db_uri, clicked.id, _claude_parent("plan"))
    child = await _created_nested(
        auth_client, worker_agent_id, {"sibling_source_id": clicked.id}, db_uri
    )
    # It joins the root's family but starts in the mode of the session the person clicked.
    assert child.family_id == store.get_conversation(source["id"]).family_id
    assert child.terminal_launch_args == ["--permission-mode", "plan"]


@pytest.mark.parametrize(
    ("source_parent", "child_harness", "expected", "labels"),
    _INHERITANCE_CASES[:4] + _INHERITANCE_CASES[8:9],
)
async def test_a_bundled_nested_agent_starts_in_its_sources_mode(
    auth_client, peers, db_uri, source_parent, child_harness, expected, labels
):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], source_parent)
    store = SqlAlchemyConversationStore(db_uri)
    for link in ("parent_session_id", "sibling_source_id"):
        bundle = build_agent_bundle(
            f"bundled-{child_harness}-{link}",
            executor={"config": {"harness": child_harness}},
        )
        uploaded = await post_session_bundle(
            auth_client.post, "/v1/sessions", bundle, metadata={link: source["id"]}
        )
        assert uploaded.status_code == 201, uploaded.text
        child = store.get_conversation(uploaded.json()["session_id"])
        assert child.terminal_launch_args == expected, link
        _assert_labels(child, labels)


async def test_a_bundled_child_with_a_pinned_spec_mode_keeps_it(auth_client, peers, db_uri):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _claude_parent("auto"))
    bundle = build_agent_bundle(
        "pinned-child",
        executor={"config": {"harness": "claude-native", "permission_mode": "plan"}},
    )
    uploaded = await post_session_bundle(
        auth_client.post, "/v1/sessions", bundle, metadata={"parent_session_id": source["id"]}
    )
    assert uploaded.status_code == 201, uploaded.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(uploaded.json()["session_id"])
    assert child.terminal_launch_args == ["--permission-mode", "plan"]


async def test_a_bundled_child_of_a_parent_with_no_mode_keeps_the_headless_default(
    auth_client, peers, db_uri
):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    source, _, _ = peers
    bundle = build_agent_bundle("headless-child", executor={"config": {"harness": "codex-native"}})
    uploaded = await post_session_bundle(
        auth_client.post, "/v1/sessions", bundle, metadata={"parent_session_id": source["id"]}
    )
    assert uploaded.status_code == 201, uploaded.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(uploaded.json()["session_id"])
    assert child.terminal_launch_args == ["--dangerously-bypass-approvals-and-sandbox"]


@pytest.mark.parametrize(
    ("source_parent", "child_harness", "expected"),
    [
        pytest.param(
            _claude_parent("auto"), "claude-native", ["--permission-mode", "auto"], id="auto"
        ),
        pytest.param(
            _claude_parent("plan"), "claude-native", ["--permission-mode", "plan"], id="plan"
        ),
        pytest.param(
            _claude_parent("default"),
            "claude-native",
            ["--permission-mode", "default"],
            id="default",
        ),
        pytest.param(
            _CODEX_APPROVE_PARENT,
            "codex-native",
            PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            id="codex-approve-for-me",
        ),
        pytest.param(
            _CODEX_FULL_ACCESS_PARENT,
            "codex-native",
            PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
            id="codex-full-access",
        ),
        pytest.param(
            _CLAUDE_OWNER_LAUNCHED_BYPASS,
            "claude-native",
            ["--permission-mode", "bypassPermissions"],
            id="claude-bypass",
        ),
    ],
)
async def test_a_named_sub_agent_starts_in_its_parents_mode(
    auth_client, peers, db_uri, source_parent, child_harness, expected
):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], source_parent)
    worker_agent_id = await _upload_native_worker(
        auth_client,
        harness=child_harness,
        sub_agents=[{"name": "helper", "executor": {"config": {"harness": child_harness}}}],
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "sub_agent_name": "helper",
        },
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == expected
    if source_parent is _CLAUDE_OWNER_LAUNCHED_BYPASS:
        assert child.labels[_CLAUDE_LAUNCH_MEMORY_LABEL] == "bypassPermissions"


async def test_a_named_sub_agent_spec_mode_beats_the_parents(auth_client, peers, db_uri):
    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _claude_parent("auto"))
    worker_agent_id = await _upload_native_worker(
        auth_client,
        harness="claude-native",
        sub_agents=[
            {
                "name": "helper",
                "executor": {"config": {"harness": "claude-native", "permission_mode": "plan"}},
            }
        ],
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "sub_agent_name": "helper",
        },
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--permission-mode", "plan"]


async def test_a_named_sub_agent_of_a_parent_with_no_mode_keeps_the_headless_default(
    auth_client, peers, db_uri
):
    source, _, _ = peers
    worker_agent_id = await _upload_native_worker(
        auth_client,
        sub_agents=[{"name": "helper", "executor": {"config": {"harness": "codex-native"}}}],
    )
    response = await auth_client.post(
        "/v1/sessions",
        json={
            "agent_id": worker_agent_id,
            "parent_session_id": source["id"],
            "sub_agent_name": "helper",
        },
    )
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
    assert child.terminal_launch_args == ["--dangerously-bypass-approvals-and-sandbox"]


@pytest.mark.parametrize("kind", ["json", "bundle"])
async def test_a_collaborator_does_not_pass_on_a_parents_mode_that_skips_approval(
    auth_client, peers, db_uri, kind
):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    source, _, _ = peers
    _set_native_parent(db_uri, source["id"], _CLAUDE_OWNER_LAUNCHED_BYPASS)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("bob")
    permissions.grant("bob", source["id"], LEVEL_READ)
    headers = {"X-Forwarded-Email": "bob"}
    if kind == "json":
        own_bundle = build_agent_bundle(
            "bob-worker", executor={"config": {"harness": "claude-native"}}
        )
        own = await post_session_bundle(
            auth_client.post, "/v1/sessions", own_bundle, headers=headers
        )
        assert own.status_code == 201, own.text
        response = await auth_client.post(
            "/v1/sessions",
            json={"agent_id": own.json()["agent_id"], "parent_session_id": source["id"]},
            headers=headers,
        )
        child_id = response.json().get("id")
    else:
        bundle = build_agent_bundle("bob-child", executor={"config": {"harness": "claude-native"}})
        response = await post_session_bundle(
            auth_client.post,
            "/v1/sessions",
            bundle,
            metadata={"parent_session_id": source["id"]},
            headers=headers,
        )
        child_id = response.json().get("session_id")
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(child_id)
    assert child.terminal_launch_args != ["--permission-mode", "bypassPermissions"]
    assert _CLAUDE_LAUNCH_MEMORY_LABEL not in child.labels


@pytest.mark.parametrize("kind", ["json", "bundle"])
@pytest.mark.parametrize(
    ("parent_mode", "refused"),
    [("full-access", True), ("approve-for-me", False)],
)
async def test_a_child_in_an_active_factory_project_never_inherits_a_skipping_mode(
    factory_client_for,  # noqa: F811
    db_uri,
    monkeypatch,
    kind,
    parent_mode,
    refused,
):
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle
    from tests.server.routes.test_factory_identity_sessions import _project_with_identity

    client = factory_client_for("factory")
    app = client._transport.app
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    client.headers["X-Forwarded-Email"] = ALICE_EMAIL
    _stub_late_runner_bind(monkeypatch)
    parent = await _codex_creator(
        client, app, db_uri, monkeypatch, parent_mode, project_id=project_id, owner=ALICE_EMAIL
    )
    if kind == "json":
        response = await client.post(
            "/v1/sessions",
            json={"agent_id": parent["agent_id"], "parent_session_id": parent["session_id"]},
        )
        child_id = response.json().get("id")
    else:
        bundle = build_agent_bundle(
            "factory-child", executor={"config": {"harness": "codex-native"}}
        )
        response = await post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle,
            metadata={"parent_session_id": parent["session_id"]},
        )
        child_id = response.json().get("session_id")
    if refused:
        assert response.status_code == 400, response.text
        assert "skips approval" in response.text
        return
    assert response.status_code == 201, response.text
    child = SqlAlchemyConversationStore(db_uri).get_conversation(child_id)
    assert child.terminal_launch_args == PERMISSION_LAUNCH_ARGS["codex-native"][parent_mode]
