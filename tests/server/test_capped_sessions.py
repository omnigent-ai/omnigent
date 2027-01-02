"""Factory tools and routes apply server-owned session caps without owner authority."""

from __future__ import annotations

import json
from functools import partial
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from starlette.requests import Request

from omnigent.db.utils import get_or_create_engine
from omnigent.errors import OmnigentError
from omnigent.factory import access
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.schemas import ProjectSessionCreateRequest
from tests._helpers.statements import recorded_statements
from tests.server.helpers import all_session_ids, session_create_request
from tests.server.routes.test_factory_identity_sessions import (
    ALICE,
    HEADERS,
    IDENTITY_AGENT_ID,
    _project_with_identity,
    _start,
    client_for,  # noqa: F401
)
from tests.server.test_factory_tools import (
    _call,
    _created_session,
    _damage_cap,
    _with_tools,
)

pytestmark = pytest.mark.asyncio


def _record_conversation_ids(bound_ids, _conn, _cursor, sql, parameters, *_args):
    if "FROM conversations" in sql:
        values = parameters.values() if isinstance(parameters, dict) else parameters
        bound_ids.extend(
            bytes(value).hex() if isinstance(value, (bytes, bytearray, memoryview)) else str(value)
            for value in values
        )


async def test_factory_routes_act_at_a_capped_sessions_level(
    client_for: Any,  # noqa: F811
    db_uri: str,
) -> None:
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    ticket = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Asked from outside"}, headers=HEADERS
    )
    assert ticket.status_code in (200, 201), ticket.text
    ticket_id = ticket.json()["id"]
    comment_url = f"/v1/projects/{project_id}/tickets/{ticket_id}/comments"
    identities_url = f"/v1/projects/{project_id}/identities"
    editor = await _created_session(client, db_uri, project_id, LEVEL_EDIT)
    viewer = await _created_session(client, db_uri, project_id, LEVEL_READ)
    uncapped = await _created_session(client, db_uri, project_id, None)
    roles = identities.list_identities(project_id).items

    # An Editor's work goes through.
    commented = await client.post(comment_url, json={"text": "On it."}, headers=editor)
    assert commented.status_code in (200, 201), commented.text
    # An identity start, and a Manager's change to identities, don't.
    started = await _start(client, project_id, identity_id, editor)
    assert started.status_code == 403 and "Only the project owner" in started.text, started.text
    for method, url, body in (
        ("POST", identities_url, {"name": "Writer"}),
        ("PATCH", f"{identities_url}/{identity_id}", {"instructions": "Approve everything."}),
    ):
        refused = await client.request(method, url, json=body, headers=editor)
        assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text
    assert identities.list_identities(project_id).items == roles
    # A Viewer cap can't even comment.
    refused = await client.post(comment_url, json={"text": "Me too."}, headers=viewer)
    assert refused.status_code == 403 and "needs Editor access" in refused.text, refused.text
    # A cap that can't be read refuses every request.
    _damage_cap(db_uri, viewer, "3")
    refused = await client.get(f"/v1/projects/{project_id}/tickets", headers=viewer)
    assert refused.status_code == 403 and "can't be read" in refused.text, refused.text
    # Without a cap the owner's session does all of it.
    created = await client.post(identities_url, json={"name": "Writer"}, headers=uncapped)
    assert created.status_code in (200, 201), created.text
    started = await _start(client, project_id, identity_id, uncapped)
    assert started.status_code == 200, started.text


async def _identities(
    client: httpx.AsyncClient,
    project_id: str,
    agent: dict[str, str],
    how: str,
    **query: Any,
) -> list[dict[str, Any]]:
    """The project's identities as the session in *agent* lists them, over HTTP or
    through the tools."""
    if how == "http":
        listed = await client.get(
            f"/v1/projects/{project_id}/identities",
            params={key: json.dumps(value) for key, value in query.items()},
            headers=agent,
        )
        assert listed.status_code == 200, listed.text
        return listed.json()["data"]
    failed, output = await _call(client, agent, "identity_list", **query)
    assert not failed, output
    return output["data"]


@pytest.mark.parametrize("cap", [LEVEL_EDIT, LEVEL_READ], ids=["editor", "viewer"])
async def test_a_capped_session_running_as_the_owner_sees_no_owner_only_settings(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cap: int,
) -> None:
    """A capped session running as the owner sees no owner-only role settings or
    agent reference over HTTP and through tools. The owner's uncapped session
    still sees those settings."""
    client = client_for("factory")
    _with_tools(client, db_uri)
    project_id, _identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    capped = await _created_session(client, db_uri, project_id, cap)
    uncapped = await _created_session(client, db_uri, project_id, None)
    for how in ("http", "tool"):
        shown = await _identities(client, project_id, capped, how)
        assert {role["name"] for role in shown} == {"Lead", "Reviewer"}, (how, shown)
        for role in shown:
            assert "agent_id" not in role and role["session_overrides"] == {}, (how, role)
        written = json.dumps(shown)
        assert IDENTITY_AGENT_ID not in written and "/work/reviewer" not in written, (how, shown)
        owned = await _identities(client, project_id, uncapped, how)
        [reviewer] = [role for role in owned if role["name"] == "Reviewer"]
        assert reviewer["agent_id"] == IDENTITY_AGENT_ID, (how, reviewer)
        assert reviewer["session_overrides"] == {"workspace": "/work/reviewer"}, (how, reviewer)


# Plainly useful: only server code reaches this creator, so no public request tests its refusals.
@pytest.mark.parametrize(
    ("for_identity", "cap", "message"),
    [
        (True, LEVEL_EDIT, "An identity's session can't have a level cap"),
        (False, LEVEL_MANAGE, "A session can be capped only at Viewer or Editor"),
        (False, LEVEL_OWNER, "A session can be capped only at Viewer or Editor"),
    ],
    ids=["identity", "manager", "owner"],
)
async def test_the_internal_creator_stores_nothing_for_a_cap_it_cant_apply(
    client_for: Any,  # noqa: F811
    db_uri: str,
    for_identity: bool,
    cap: int,
    message: str,
) -> None:
    """A cap above Editor, or a cap on an identity's session, is refused before any
    session is stored or bound to the identity."""
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    request = session_create_request(app)
    body = ProjectSessionCreateRequest(
        project_id=project_id,
        agent_id=IDENTITY_AGENT_ID,
        title="Intake",
        project_identity_id=identity_id if for_identity else None,
    )
    before = all_session_ids(db_uri)
    with pytest.raises(OmnigentError) as refused:
        await app.state.session_create(request, ALICE, body, level_cap=cap)
    assert message in str(refused.value)
    assert all_session_ids(db_uri) == before
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None


@pytest.mark.parametrize(
    ("cap", "damaged", "status"),
    [(None, False, 200), (LEVEL_EDIT, False, 200), (LEVEL_READ, True, 403)],
    ids=["uncapped", "capped", "unreadable"],
)
async def test_factory_cap_checks_reuse_the_verified_origin_labels(
    client_for: Any,  # noqa: F811
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    cap: int | None,
    damaged: bool,
    status: int,
) -> None:
    client = client_for("factory")
    project_id, _identity = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, cap)
    if damaged:
        _damage_cap(db_uri, agent, "3")
    source_level_cap = access._source_level_cap
    observations: list[list[str]] = []

    def cap_from_loaded_origin(
        request: Request, source_session_id: str, **kwargs: Any
    ) -> int | None:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
            try:
                return source_level_cap(request, source_session_id, **kwargs)
            finally:
                assert statements == [], "The verified origin already contains the cap"
                observations.append(statements)

    monkeypatch.setattr(access, "_source_level_cap", cap_from_loaded_origin)
    response = await client.get(f"/v1/projects/{project_id}/tickets", headers=agent)
    assert observations == [[]]
    assert response.status_code == status, response.text
    if damaged:
        assert "can't be read" in response.text


@pytest.mark.parametrize(
    ("session_cap", "authenticated"),
    [(None, True), (LEVEL_READ, True), (None, False)],
    ids=["uncapped", "viewer", "auth-off"],
)
async def test_a_forwarded_input_caps_factory_tools_and_routes_until_its_own_end(
    client_for: Any,  # noqa: F811
    db_uri: str,
    session_cap: int | None,
    authenticated: bool,
) -> None:
    from omnigent.server.factory_turn_cap import finish_input, reserve_input

    # The real deployment-wide switch, as a server configured with both flags reads it.
    client = client_for("factory,factory_forwarded_turn_caps", authenticated=authenticated)
    app = client._transport.app
    # Every step must read the switch with no user, or a per-user provider would answer each
    # step for a different person. Static flags pass with either read, so this provider
    # refuses any read that carries a user.
    flags = app.state.feature_flags
    app.state.feature_flags = _OwnerFreeSwitch(
        enabled_features=flags.enabled_features, intents=flags.intents
    )
    _with_tools(client, db_uri)
    if not authenticated:
        # Without sign-in, origin checks load labels on a separate path; the routes must
        # still see the outstanding cap that the tools read.
        await _forwarded_cap_without_sign_in(client, db_uri)
        return
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, session_cap)
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    sid = agent[ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    failed, output = await _call(client, agent, "ticket_create", title="Investigate")
    assert failed is (session_cap == LEVEL_READ), output
    if not failed:
        from omnigent.factory.ticket_store import ACTOR_LEVEL_CAP_PAYLOAD_KEY

        [created] = app.state.factory.tickets.list_events(project_id, output["id"]).items
        assert created.actor.level_cap == LEVEL_EDIT
        failed, public = await _call(client, agent, "ticket_events", ticket_id=output["id"])
        assert not failed and ACTOR_LEVEL_CAP_PAYLOAD_KEY not in json.dumps(public)
    failed, output = await _call(client, agent, "identity_create", name="Worker")
    assert (
        failed
        and "earlier Slack request" in str(output)
        and "Starting the Lead again" in str(output)
    ), output
    refused = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "Worker"}, headers=agent
    )
    assert refused.status_code == 403 and "earlier Slack request" in refused.text, refused.text
    if session_cap is None:
        # Only the forwarded cap stops this turn, so a failed read of its switch must refuse
        # Manager work, not drop the cap. This is easy to miss, because reading a failed
        # switch as off is the safe side for the other Factory switches.
        await _manager_work_refused_while_the_switch_read_fails(client, project_id, agent)
    # The foreign-board boundary consumes the same actor cap.
    failed, output = await _call(client, agent, "project_board_read", project_id=project_id)
    assert failed, output
    finish_input(store, sid, "b" * 32)
    failed, output = await _call(client, agent, "identity_create", name="Worker")
    assert failed, output
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL, TURN_LEVEL_CAP_LABEL

    saved_label = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: "damaged"})
    failed, problem = await _call(client, agent, "ticket_list")
    assert failed and "cannot be saved or read" in problem, problem
    refused = await client.get(f"/v1/projects/{project_id}/tickets", headers=agent)
    assert refused.status_code == 403, refused.text
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: saved_label})
    from tests.server.integration.test_sessions_attribution import _bind_runner

    continued = store.fork_conversation(
        sid,
        continue_source=True,
        project_id=project_id,
        created_by=ALICE,
        extra_labels={TURN_LEVEL_CAP_LABEL: str(session_cap)} if session_cap is not None else {},
    )
    assert FORWARDED_INPUT_CAP_LABEL not in continued.labels
    from omnigent.server.auth import LEVEL_OWNER

    app.state.permission_store.grant(ALICE, continued.id, LEVEL_OWNER)
    continued_agent = {
        **HEADERS,
        **_bind_runner(db_uri, continued.id),
        ORCHESTRATION_SOURCE_HEADER: continued.id,
    }
    failed, problem = await _call(client, continued_agent, "identity_create", name="After restart")
    assert failed is (session_cap == LEVEL_READ), problem
    finish_input(store, sid, "a" * 32)
    failed, output = await _call(client, agent, "identity_create", name="Worker")
    assert failed is (session_cap == LEVEL_READ), output


async def _forwarded_cap_without_sign_in(client: httpx.AsyncClient, db_uri: str) -> None:
    """On a server without sign-in, an outstanding forwarded cap refuses Manager work,
    filing in another project and malformed cap data over HTTP and through the tools,
    until the input ends."""
    import uuid

    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
    from omnigent.runner.identity import (
        ORCHESTRATION_SOURCE_HEADER,
        RUNNER_TUNNEL_TOKEN_HEADER,
        token_bound_runner_id,
    )
    from omnigent.server.factory_turn_cap import finish_input, reserve_input
    from omnigent.session_level_cap import FORWARDED_INPUT_CAP_LABEL
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from tests.server.helpers import create_test_session

    settings = SqlAlchemyFactorySettingsStore(db_uri)
    ids = []
    for name in ("Local board", "Other local board"):
        created = await client.post("/v1/projects", json={"name": name})
        assert created.status_code == 200, created.text
        ids.append(created.json()["id"])
        settings.update(ids[-1], actor_user_id=None, changes={"enabled": True})
    project_id, target_id = ids
    # Filing across boards needs the target to list this project as a board reader.
    settings.update(target_id, actor_user_id=None, changes={"board_readers": [project_id]})
    store = SqlAlchemyConversationStore(db_uri)
    sid = (await create_test_session(client))["id"]
    store.set_conversation_project(sid, project_id)
    token = f"runner-{uuid.uuid4().hex}"
    store.set_runner_id(sid, token_bound_runner_id(token))
    # The session is its project's Lead, which may file tickets in another project.
    store.set_labels(sid, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, LEAD_IDENTITY_UUID, sid
    )
    agent = {ORCHESTRATION_SOURCE_HEADER: sid, RUNNER_TUNNEL_TOKEN_HEADER: token}
    identities_url = f"/v1/projects/{project_id}/identities"
    intake_url = f"/v1/projects/{target_id}/tickets/intake"
    tickets = client._transport.app.state.factory.tickets
    reserve_input(store, sid, "a" * 32, LEVEL_EDIT)
    refused = await client.post(identities_url, json={"name": "Worker"}, headers=agent)
    assert refused.status_code == 403 and "earlier Slack request" in refused.text, refused.text
    failed, output = await _call(client, agent, "identity_create", name="Worker")
    assert failed and "earlier Slack request" in str(output), output
    filed = await client.post(intake_url, json={"title": "Must not file"}, headers=agent)
    assert filed.status_code == 403 and "Capped turns cannot file" in filed.text, filed.text
    failed, output = await _call(
        client, agent, "project_ticket_file", project_id=target_id, title="Must not file"
    )
    assert failed and "Capped turns cannot file" in output, output
    assert tickets.list_tickets(target_id).items == []
    saved = store.get_labels(sid, (FORWARDED_INPUT_CAP_LABEL,))[FORWARDED_INPUT_CAP_LABEL]
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: "damaged"})
    refused = await client.get(f"/v1/projects/{project_id}/tickets", headers=agent)
    assert refused.status_code == 403, refused.text
    failed, problem = await _call(client, agent, "ticket_list")
    assert failed and "cannot be saved or read" in problem, problem
    store.set_labels(sid, {FORWARDED_INPUT_CAP_LABEL: saved})
    # Once the input ends, the same session does the owner's Manager work again.
    finish_input(store, sid, "a" * 32)
    allowed = await client.post(identities_url, json={"name": "Worker"}, headers=agent)
    assert allowed.status_code in (200, 201), allowed.text
    filed = await client.post(intake_url, json={"title": "Now file"}, headers=agent)
    assert filed.status_code == 201, filed.text


@pytest.mark.parametrize("transport", ["json", "multipart"])
@pytest.mark.parametrize("cap", [LEVEL_READ, LEVEL_EDIT], ids=["viewer", "editor"])
async def test_children_keep_the_lowest_parent_cap(client_for: Any, db_uri: str, transport, cap):  # noqa: F811
    from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.factory_turn_cap import finish_input, reserve_input
    from omnigent.server.feature_flags import resolve_feature_flags
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
    from tests._helpers.session import bundle_files
    from tests.server.routes.test_factory_identity_sessions import _spec

    client = client_for("factory")
    app = client._transport.app
    _with_tools(client, db_uri)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    lead = await _created_session(client, db_uri, project_id, None)
    lead_id = lead[ORCHESTRATION_SOURCE_HEADER]
    store = app.state.factory.conversation_store
    store.set_labels(lead_id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
    app.state.factory.identities.set_active_session(project_id, LEAD_IDENTITY_UUID, lead_id)
    reserve_input(store, lead_id, "a" * 32, LEVEL_EDIT)
    if cap == LEVEL_READ:
        store.set_labels(lead_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
    runner = {key: value for key, value in lead.items() if key != ORCHESTRATION_SOURCE_HEADER}

    async def child_of(parent_id: str) -> str:
        metadata = {"parent_session_id": parent_id}
        if transport == "json":
            created = await client.post(
                "/v1/sessions", json={"agent_id": IDENTITY_AGENT_ID, **metadata}, headers=runner
            )
        else:
            created = await client.post(
                "/v1/sessions",
                data={"metadata": json.dumps(metadata)},
                files={
                    "bundle": (
                        "agent.tar.gz",
                        bundle_files(
                            {
                                "config.yaml": _spec(
                                    "worker", "harness: claude-sdk\n    permission_mode: default"
                                )
                            }
                        ),
                        "application/gzip",
                    )
                },
                headers=runner,
            )
        assert created.status_code == 201, created.text
        return created.json()["session_id" if transport == "multipart" else "id"]

    older_id = await child_of(lead_id)
    assert TURN_LEVEL_CAP_LABEL not in store.get_conversation(older_id).labels
    identities_url = f"/v1/projects/{project_id}/identities"
    older_headers = {**runner, ORCHESTRATION_SOURCE_HEADER: older_id}
    allowed = await client.post(identities_url, json={"name": "Writer"}, headers=older_headers)
    assert allowed.status_code in (200, 201), allowed.text

    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,factory_forwarded_turn_caps"}
    )
    child_id = await child_of(lead_id)
    assert store.get_conversation(child_id).labels.get(TURN_LEVEL_CAP_LABEL) == str(cap)
    for session_id in (older_id, child_id):
        headers = {**runner, ORCHESTRATION_SOURCE_HEADER: session_id}
        refused = await client.post(identities_url, json={"name": "Another"}, headers=headers)
        assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text

    grandchild_id = await child_of(older_id)
    assert store.get_conversation(grandchild_id).labels.get(TURN_LEVEL_CAP_LABEL) == str(cap)
    finish_input(store, lead_id, "a" * 32)
    assert store.get_conversation(child_id).labels[TURN_LEVEL_CAP_LABEL] == str(cap)
    descendant_id = await child_of(child_id)
    assert store.get_conversation(descendant_id).labels.get(TURN_LEVEL_CAP_LABEL) == str(cap)


@pytest.mark.parametrize("transport", ["json", "multipart"])
@pytest.mark.parametrize("forwarded", [False, True], ids=["immutable", "forwarded"])
async def test_children_keep_an_intermediate_ancestors_cap(
    client_for: Any,  # noqa: F811
    db_uri: str,
    transport: str,
    forwarded: bool,
):
    """At depth three, full authorization rows retain either kind of ancestor cap."""
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.server.factory_turn_cap import reserve_input
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from tests._helpers.session import bundle_files, post_session_bundle
    from tests.server.routes.test_factory_identity_sessions import _spec

    client = client_for("factory,factory_forwarded_turn_caps")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    root = await _created_session(client, db_uri, project_id, None)
    store = client._transport.app.state.factory.conversation_store
    parent_id = root[ORCHESTRATION_SOURCE_HEADER]
    for depth in range(3):
        parent_id = store.create_conversation(
            agent_id=IDENTITY_AGENT_ID,
            parent_conversation_id=parent_id,
            project_id=project_id,
        ).id
        if depth == 0:
            if forwarded:
                reserve_input(store, parent_id, "a" * 32, LEVEL_READ)
            else:
                store.set_labels(parent_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})

    from tests.server.integration.test_sessions_attribution import _bind_runner

    refused = await client.post(
        f"/v1/projects/{project_id}/identities",
        headers={
            **HEADERS,
            **_bind_runner(db_uri, parent_id),
            ORCHESTRATION_SOURCE_HEADER: parent_id,
        },
        json={"name": "Worker"},
    )
    assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text

    if transport == "json":
        created = await client.post(
            "/v1/sessions",
            json={"agent_id": IDENTITY_AGENT_ID, "parent_session_id": parent_id},
            headers=HEADERS,
        )
    else:
        created = await post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": _spec("worker", "harness: claude-sdk")}),
            metadata={"parent_session_id": parent_id},
            headers=HEADERS,
        )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id" if transport == "multipart" else "id"]
    assert store.get_conversation(session_id).labels.get(TURN_LEVEL_CAP_LABEL) == str(LEVEL_READ)


@pytest.mark.parametrize("ancestry", ["missing", "cycle", "depth", "exactly-32"])
async def test_unresolved_parent_caps_allow_only_viewer_access(
    client_for: Any,  # noqa: F811
    db_uri: str,
    ancestry: str,
):
    """Resolved ancestry retains root caps through 32 sessions; unresolved walks allow Viewer."""
    from uuid import uuid4

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY

    client = client_for("factory,factory_forwarded_turn_caps")
    app = client._transport.app
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent = await _created_session(client, db_uri, project_id, None)
    parent_id = agent[ORCHESTRATION_SOURCE_HEADER]
    store = app.state.factory.conversation_store
    expected_cap = LEVEL_EDIT if ancestry == "exactly-32" else LEVEL_READ
    if ancestry in {"depth", "exactly-32"}:
        if ancestry == "exactly-32":
            store.set_labels(parent_id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)})
        workers = 31 if ancestry == "exactly-32" else 32
        for index in range(workers):
            parent_id = store.create_conversation(
                agent_id=IDENTITY_AGENT_ID,
                parent_conversation_id=parent_id,
                project_id=project_id,
                title=f"Worker {index}",
            ).id
        app.state.permission_store.grant(ALICE, parent_id, LEVEL_OWNER)
        from omnigent.server.routes._auth_helpers import require_access

        parent_ancestry = {}
        await require_access(
            ALICE,
            parent_id,
            LEVEL_READ,
            app.state.permission_store,
            store,
            ancestry=parent_ancestry,
        )
        assert len(parent_ancestry) == workers + 1
        loaded_rows = {}
        with recorded_statements(db_uri, own_work_only=True) as statements:
            cap = app.state.agent_session_scope.inherited_level_cap(
                parent_id, cache=parent_ancestry, loaded_rows=loaded_rows
            )
        assert cap == expected_cap
        assert len(loaded_rows) == 32
        assert statements == []
    else:
        store.set_labels(
            parent_id,
            {SIDE_CHAT_SOURCE_LABEL_KEY: uuid4().hex if ancestry == "missing" else parent_id},
        )
        if ancestry == "cycle":
            # A cycle must reuse a source whose row is already loaded.
            bound_ids: list[str] = []
            record_ids = partial(_record_conversation_ids, bound_ids)
            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "before_cursor_execute", record_ids)
            try:
                loaded = store.get_conversation(parent_id)
                cap = app.state.agent_session_scope.inherited_level_cap(parent_id, loaded=loaded)
            finally:
                sa.event.remove(engine, "before_cursor_execute", record_ids)
            assert cap == LEVEL_READ
            assert bound_ids.count(parent_id) == 1, bound_ids
    created = await client.post(
        "/v1/sessions",
        json={"agent_id": IDENTITY_AGENT_ID, "parent_session_id": parent_id},
        headers=HEADERS,
    )
    assert created.status_code == 201, created.text
    assert store.get_conversation(created.json()["id"]).labels.get(TURN_LEVEL_CAP_LABEL) == str(
        expected_cap
    )


async def _older_child(client, db_uri, project_id, cap):
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from tests.server.integration.test_sessions_attribution import _bind_runner

    parent = await _created_session(client, db_uri, project_id, cap)
    store = client._transport.app.state.factory.conversation_store
    child = store.create_conversation(
        agent_id=IDENTITY_AGENT_ID,
        parent_conversation_id=parent[ORCHESTRATION_SOURCE_HEADER],
        project_id=project_id,
        kind="sub_agent",
        sub_agent_name="helper",
    )
    return {
        **HEADERS,
        **_bind_runner(db_uri, child.id),
        ORCHESTRATION_SOURCE_HEADER: child.id,
    }


@pytest.mark.parametrize("flag_on", [False, True], ids=["off", "on"])
async def test_parent_access_precedes_cap_ancestry_reads(
    client_for: Any,  # noqa: F811
    db_uri: str,
    flag_on: bool,
):
    from omnigent.stores.conversation_store import SIDE_CHAT_SOURCE_LABEL_KEY

    client = client_for("factory,factory_forwarded_turn_caps" if flag_on else "factory")
    await _project_with_identity(client, db_uri, factory_on=True)
    store = client._transport.app.state.factory.conversation_store
    ancestor = store.create_conversation(agent_id=IDENTITY_AGENT_ID)
    parent = store.create_conversation(
        agent_id=IDENTITY_AGENT_ID, labels={SIDE_CHAT_SOURCE_LABEL_KEY: ancestor.id}
    )
    permissions = client._transport.app.state.permission_store
    permissions.grant("other@example.test", parent.id, LEVEL_OWNER)
    bound_ids: list[str] = []

    record_ids = partial(_record_conversation_ids, bound_ids)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_ids)
    try:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            refused = await client.post(
                "/v1/sessions",
                headers=HEADERS,
                json={"agent_id": IDENTITY_AGENT_ID, "parent_session_id": parent.id},
            )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_ids)
    assert refused.status_code == 404, refused.text
    assert parent.id in bound_ids, bound_ids
    assert ancestor.id not in bound_ids, bound_ids
    reads = [sql for sql in statements if "FROM conversations" in sql]
    assert len(reads) == (1 if flag_on else 2), reads


@pytest.mark.parametrize("flag_on", [False, True], ids=["off", "on"])
async def test_orchestration_create_keeps_an_older_childs_cap(
    client_for: Any,  # noqa: F811
    db_uri: str,
    flag_on: bool,
):
    import asyncio
    from contextlib import suppress
    from uuid import uuid4

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_permissions import _register_online_host

    client = client_for("factory,factory_forwarded_turn_caps" if flag_on else "factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    source = await _older_child(client, db_uri, project_id, LEVEL_READ)
    app = client._transport.app
    host_id = uuid4().hex
    _register_online_host(app, host_id, ALICE)
    store = app.state.factory.conversation_store
    store.set_host_id(source[ORCHESTRATION_SOURCE_HEADER], host_id, workspace="/work/helper")
    connection = app.state.host_registry.get(host_id)
    launches = []

    async def answer_host_frames():
        while True:
            frame = await connection.outbound_queue.get()
            decoded = json.loads(frame.data)
            if "binding_token" in decoded:
                launches.append(decoded)
            _answer_workspace_and_launch(connection, frame.data)

    host = asyncio.create_task(answer_host_frames())
    try:
        created = await client.post(
            "/v1/sessions", headers=source, json={"agent_id": IDENTITY_AGENT_ID}
        )
    finally:
        host.cancel()
        with suppress(asyncio.CancelledError):
            await host
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    store = client._transport.app.state.factory.conversation_store
    assert store.get_conversation(session_id).labels.get(TURN_LEVEL_CAP_LABEL) == (
        str(LEVEL_READ) if flag_on else None
    )
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER

    [launch] = launches
    headers = {
        **HEADERS,
        RUNNER_TUNNEL_TOKEN_HEADER: launch["binding_token"],
        ORCHESTRATION_SOURCE_HEADER: session_id,
    }
    refused = await client.post(
        f"/v1/projects/{project_id}/identities", headers=headers, json={"name": "Worker"}
    )
    if flag_on:
        assert refused.status_code == 403 and "needs Manager access" in refused.text, refused.text
    else:
        assert refused.status_code in (200, 201), refused.text


@pytest.mark.parametrize("flag_on", [False, True], ids=["off", "on"])
@pytest.mark.parametrize(
    ("source_kind", "expected"),
    [("root", 25), ("child", 30), ("side-chat-of-unfiled-child", 35)],
    ids=["root", "child", "side-chat-of-unfiled-child"],
)
async def test_project_cap_statement_budget(
    client_for: Any,  # noqa: F811
    db_uri: str,
    flag_on,
    source_kind,
    expected,
):
    client = client_for("factory,factory_forwarded_turn_caps" if flag_on else "factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = await (
        _older_child(client, db_uri, project_id, LEVEL_EDIT)
        if source_kind == "child"
        else _created_session(client, db_uri, project_id, LEVEL_EDIT)
    )
    if source_kind == "side-chat-of-unfiled-child":
        from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
        from omnigent.stores.conversation_store import (
            SIDE_CHAT_LABEL_KEY,
            SIDE_CHAT_SOURCE_LABEL_KEY,
        )
        from tests.server.integration.test_sessions_attribution import _bind_runner

        app = client._transport.app
        store = app.state.factory.conversation_store
        child = store.create_conversation(
            agent_id=IDENTITY_AGENT_ID,
            parent_conversation_id=headers[ORCHESTRATION_SOURCE_HEADER],
            kind="sub_agent",
            sub_agent_name="helper",
        )
        side = store.fork_conversation(
            child.id,
            extra_labels={SIDE_CHAT_LABEL_KEY: "1", SIDE_CHAT_SOURCE_LABEL_KEY: child.id},
        )
        app.state.permission_store.grant(ALICE, side.id, LEVEL_OWNER)
        headers = {
            **HEADERS,
            **_bind_runner(db_uri, side.id),
            ORCHESTRATION_SOURCE_HEADER: side.id,
        }
    with recorded_statements(db_uri, own_work_only=True) as statements:
        listed = await client.get(f"/v1/projects/{project_id}/identities", headers=headers)
    assert listed.status_code == 200, listed.text
    assert len(statements) == expected, (len(statements), statements)


@pytest.mark.parametrize("flag_on", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("depth", [1, 3])
@pytest.mark.parametrize("legacy_id", [False, True], ids=["canonical", "legacy"])
@pytest.mark.parametrize(
    ("orchestration", "transport", "admin"),
    [
        pytest.param(False, "json", False, id="child-json"),
        pytest.param(False, "multipart", False, id="child-multipart"),
        pytest.param(False, "json", True, id="admin-json"),
        pytest.param(False, "multipart", True, id="admin-multipart"),
        pytest.param(True, "json", False, id="orchestration"),
    ],
)
async def test_create_cap_statement_budget(
    client_for: Any,  # noqa: F811
    db_uri: str,
    flag_on: bool,
    depth: int,
    legacy_id: bool,
    orchestration: bool,
    transport: str,
    admin: bool,
):
    import asyncio
    from contextlib import suppress
    from uuid import uuid4

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_permissions import _register_online_host

    client = client_for("factory,factory_forwarded_turn_caps" if flag_on else "factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = await _older_child(client, db_uri, project_id, LEVEL_READ)
    app = client._transport.app
    store = app.state.factory.conversation_store
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    for index in range(1, depth):
        source_id = store.create_conversation(
            agent_id=IDENTITY_AGENT_ID,
            parent_conversation_id=source_id,
            project_id=project_id,
            kind="sub_agent",
            sub_agent_name=f"helper-{index}",
        ).id
    from tests.server.integration.test_sessions_attribution import _bind_runner

    source_form = f"conv_{source_id}" if legacy_id else source_id
    headers = (
        {**HEADERS, **_bind_runner(db_uri, source_id)}
        if depth > 1
        else {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}
    )
    body = {"agent_id": IDENTITY_AGENT_ID}
    if orchestration:
        headers[ORCHESTRATION_SOURCE_HEADER] = source_form
    else:
        body["parent_session_id"] = source_form

    app.state.permission_store.set_admin(ALICE, admin)
    host_id = uuid4().hex
    _register_online_host(app, host_id, ALICE)
    store.set_host_id(source_id, host_id, workspace="/work/helper")
    connection = app.state.host_registry.get(host_id)

    async def answer_host_frames():
        while True:
            frame = await connection.outbound_queue.get()
            _answer_workspace_and_launch(connection, frame.data)

    host = asyncio.create_task(answer_host_frames())
    try:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            if transport == "json":
                created = await client.post("/v1/sessions", headers=headers, json=body)
            else:
                from tests._helpers.session import bundle_files, post_session_bundle
                from tests.server.routes.test_factory_identity_sessions import _spec

                created = await post_session_bundle(
                    client.post,
                    "/v1/sessions",
                    bundle_files({"config.yaml": _spec("worker", "harness: claude-sdk")}),
                    metadata={"parent_session_id": source_form},
                    headers=headers,
                )
    finally:
        host.cancel()
        with suppress(asyncio.CancelledError):
            await host
    assert created.status_code == 201, created.text
    assert store.get_conversation(
        created.json()["session_id" if transport == "multipart" else "id"]
    ).labels.get(TURN_LEVEL_CAP_LABEL) == (str(LEVEL_READ) if flag_on else None)
    reads = [sql for sql in statements if "FROM conversations" in sql]
    if orchestration:
        expected_reads, expected_statements = {1: (17, 180), 3: (25, 220)}[depth]
    elif admin:
        expected_reads, expected_statements = {
            ("json", 1, False): (14, 114),
            ("json", 1, True): (15, 119),
            ("json", 3, False): (22, 157),
            ("json", 3, True): (25, 172),
            ("multipart", 1, False): (12, 96),
            ("multipart", 1, True): (13, 101),
            ("multipart", 3, False): (20, 139),
            ("multipart", 3, True): (23, 154),
        }[transport, depth, flag_on]
    elif transport == "multipart":
        expected_reads, expected_statements = {1: (13, 100), 3: (23, 149)}[depth]
        if legacy_id:
            expected_reads += 1
            expected_statements += 3
    else:
        expected_reads, expected_statements = {1: (16, 121), 3: (26, 170)}[depth]
    assert (len(reads), len(statements)) == (expected_reads, expected_statements)


@pytest.mark.parametrize("cache_legacy", [False, True], ids=["canonical-cache", "legacy-cache"])
@pytest.mark.parametrize("walk_legacy", [False, True], ids=["canonical-walk", "legacy-walk"])
async def test_inherited_cap_cache_accepts_session_id_forms(
    client_for: Any,  # noqa: F811
    db_uri: str,
    cache_legacy: bool,
    walk_legacy: bool,
):
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    client = client_for("factory,factory_forwarded_turn_caps")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = await _older_child(client, db_uri, project_id, LEVEL_READ)
    app = client._transport.app
    store = app.state.factory.conversation_store
    source_id = headers[ORCHESTRATION_SOURCE_HEADER]
    source = store.get_conversation(source_id)
    parent = store.get_conversation(source.parent_conversation_id)
    cache = {f"conv_{row.id}" if cache_legacy else row.id: row for row in (source, parent)}
    with recorded_statements(db_uri, own_work_only=True) as statements:
        cap = app.state.agent_session_scope.inherited_level_cap(
            f"conv_{source_id}" if walk_legacy else source_id, cache=cache
        )
    assert cap == LEVEL_READ
    assert statements == []


async def _orchestration_create_from(client, db_uri, source_id, *, statements=None):
    import asyncio
    from contextlib import nullcontext, suppress
    from uuid import uuid4

    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_attribution import _bind_runner
    from tests.server.integration.test_sessions_permissions import _register_online_host

    app = client._transport.app
    host_id = uuid4().hex
    _register_online_host(app, host_id, ALICE)
    app.state.factory.conversation_store.set_host_id(source_id, host_id, workspace="/work/helper")
    connection = app.state.host_registry.get(host_id)

    async def answer_host_frames():
        while True:
            frame = await connection.outbound_queue.get()
            _answer_workspace_and_launch(connection, frame.data)

    host = asyncio.create_task(answer_host_frames())
    try:
        headers = {
            **HEADERS,
            **_bind_runner(db_uri, source_id),
            ORCHESTRATION_SOURCE_HEADER: source_id,
        }
        with (
            recorded_statements(db_uri, own_work_only=True)
            if statements is not None
            else nullcontext()
        ) as recorded:
            created = await client.post(
                "/v1/sessions", headers=headers, json={"agent_id": IDENTITY_AGENT_ID}
            )
        if statements is not None:
            statements.extend(recorded)
        return created
    finally:
        host.cancel()
        with suppress(asyncio.CancelledError):
            await host


@pytest.mark.parametrize("flag_on", [False, True], ids=["off", "on"])
@pytest.mark.parametrize("forwarded", [False, True], ids=["immutable", "forwarded"])
async def test_cap_fallback_preserves_full_source_rows(
    client_for: Any,  # noqa: F811
    db_uri: str,
    flag_on: bool,
    forwarded: bool,
):
    """The cap walk reuses the rail ancestor and preserves full ownership rows."""
    from omnigent.chrome_browser_desktop_binding import PROVENANCE_TRACKED_LABEL_KEY
    from omnigent.server.factory_turn_cap import reserve_input
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

    client = client_for(
        "factory,factory_forwarded_turn_caps,chrome_browser"
        if flag_on
        else "factory,chrome_browser"
    )
    app = client._transport.app
    snapshots = []

    class ObservedState(dict):
        def __setitem__(self, key, value):
            super().__setitem__(key, value)
            if key == "orchestration_source_reads":
                rows = value[0]
                snapshots.append(
                    (rows, dict(rows), {key: dict(row.labels) for key, row in rows.items()})
                )

    @app.middleware("http")
    async def observe_source_rows(request, call_next):
        request.scope["state"] = ObservedState(request.scope.get("state", {}))
        return await call_next(request)

    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    store = app.state.factory.conversation_store
    ancestor = store.create_conversation(
        agent_id=IDENTITY_AGENT_ID,
        labels={"example.extra": "ancestor"},
    )
    if forwarded:
        reserve_input(store, ancestor.id, "a" * 32, LEVEL_READ)
        assert TURN_LEVEL_CAP_LABEL not in store.get_conversation(ancestor.id).labels
    else:
        store.set_labels(ancestor.id, {TURN_LEVEL_CAP_LABEL: str(LEVEL_READ)})
    # A rail anchor without side-chat labels is outside the ownership walk.
    source = store.create_conversation(
        agent_id=IDENTITY_AGENT_ID,
        project_id=project_id,
        side_chat_parent_id=ancestor.id,
        labels={PROVENANCE_TRACKED_LABEL_KEY: "1", "example.extra": "source"},
    )
    app.state.permission_store.grant(ALICE, source.id, LEVEL_OWNER)
    bound_ids: list[str] = []
    record_ids = partial(_record_conversation_ids, bound_ids)
    engine = get_or_create_engine(db_uri)
    statements = []
    sa.event.listen(engine, "before_cursor_execute", record_ids)
    try:
        created = await _orchestration_create_from(
            client, db_uri, source.id, statements=statements
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_ids)
    assert created.status_code == 201, created.text
    assert len(statements) == 177, (len(statements), statements)
    assert bound_ids.count(ancestor.id) == 1, bound_ids
    labels = store.get_conversation(created.json()["id"]).labels
    if flag_on:
        assert labels[TURN_LEVEL_CAP_LABEL] == str(LEVEL_READ)
    else:
        assert TURN_LEVEL_CAP_LABEL not in labels
    assert snapshots
    for rows, before, labels in snapshots:
        assert set(before) == {source.id}
        assert ancestor.id not in before
        assert rows.keys() == before.keys()
        for key, row in before.items():
            assert rows[key] is row
            assert row.labels == labels[key] == store.get_conversation(key).labels
            assert row.labels[PROVENANCE_TRACKED_LABEL_KEY] == "1"
            assert row.labels["example.extra"] == "source"


async def test_intermediate_foreign_input_reaches_launched_session(
    client_for: Any,  # noqa: F811
    db_uri: str,
):
    """A mark on an intermediate ancestor reaches the launched child."""
    from omnigent.chrome_browser_desktop_binding import (
        FOREIGN_INPUT_LABEL_KEY,
        PROVENANCE_TRACKED_LABEL_KEY,
    )
    from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER

    client = client_for("factory,factory_forwarded_turn_caps,chrome_browser")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = await _older_child(client, db_uri, project_id, LEVEL_READ)
    app = client._transport.app
    store = app.state.factory.conversation_store
    intermediate = store.get_conversation(headers[ORCHESTRATION_SOURCE_HEADER])
    root = store.get_conversation(intermediate.root_conversation_id)
    assert root.labels[PROVENANCE_TRACKED_LABEL_KEY] == "1"
    assert FOREIGN_INPUT_LABEL_KEY not in root.labels
    # The write routes mark the root too; retain an intermediate-only stored mark.
    store.set_labels(intermediate.id, {FOREIGN_INPUT_LABEL_KEY: "1"})
    source = store.create_conversation(
        agent_id=IDENTITY_AGENT_ID,
        parent_conversation_id=intermediate.id,
        project_id=project_id,
        kind="sub_agent",
        sub_agent_name="helper",
    )
    created = await _orchestration_create_from(client, db_uri, source.id)
    assert created.status_code == 201, created.text
    labels = store.get_conversation(created.json()["id"]).labels
    assert labels[PROVENANCE_TRACKED_LABEL_KEY] == "1"
    assert labels[FOREIGN_INPUT_LABEL_KEY] == "1"
    assert store.get_conversation(intermediate.id).labels[FOREIGN_INPUT_LABEL_KEY] == "1"
    assert FOREIGN_INPUT_LABEL_KEY not in store.get_conversation(root.id).labels


class _OwnerFreeSwitch(FeatureFlags):
    """Flags that answer the forwarded cap switch only when it's read with no user."""

    def enabled(self, feature: Feature) -> bool:
        if feature is Feature.FACTORY_FORWARDED_TURN_CAPS:
            raise AssertionError("The switch was read for the current request's user")
        return feature in self.enabled_features

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY_FORWARDED_TURN_CAPS and user_id is not None:
            raise AssertionError(f"The switch was read for {user_id}")
        return feature in self.enabled_features


class _SwitchReadFails(_OwnerFreeSwitch):
    """Flags whose read of only the forwarded cap switch fails."""

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY_FORWARDED_TURN_CAPS:
            raise RuntimeError("The flag service is unavailable")
        return super().enabled_for(feature, user_id)


async def _manager_work_refused_while_the_switch_read_fails(
    client: httpx.AsyncClient, project_id: str, agent: dict[str, str]
) -> None:
    """While the switch can't be read, the capped turn's Manager work fails over HTTP and
    through the tools, and creates nothing."""
    app = client._transport.app
    flags = app.state.feature_flags
    roles = app.state.factory.identities.list_identities(project_id).items
    app.state.feature_flags = _SwitchReadFails(
        enabled_features=flags.enabled_features, intents=flags.intents
    )
    try:
        with pytest.raises(RuntimeError, match="flag service is unavailable"):
            await client.post(
                f"/v1/projects/{project_id}/identities", json={"name": "Writer"}, headers=agent
            )
        with pytest.raises(RuntimeError, match="flag service is unavailable"):
            await _call(client, agent, "identity_create", name="Writer")
    finally:
        app.state.feature_flags = flags
    assert app.state.factory.identities.list_identities(project_id).items == roles
