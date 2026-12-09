"""Factory tools and routes apply server-owned session caps without owner authority."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from omnigent.db.db_models import current_workspace_id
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


@pytest.mark.parametrize("background", [False, True], ids=["passive", "keepalive-backoff"])
async def test_factory_routes_act_at_a_capped_sessions_level(
    client_for: Any,  # noqa: F811
    db_uri: str,
    background: bool,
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
    # A forbidden route must not wake owner-authorized work or erase a crash pause.
    baseline = await _start(client, project_id, identity_id, editor)
    assert baseline.status_code == 403 and "Only the project owner" in baseline.text, baseline.text
    if background:
        app = client._transport.app
        factory = app.state.factory
        keeper = factory.role_keepalive
        owned = await _start(client, project_id, identity_id)
        assert owned.status_code == 200, owned.text
        session = factory.conversation_store.get_conversation(owned.json()["session_id"])
        wake = asyncio.Event()
        keeper.attach(wake.set)
        try:
            factory.role_session_ended(session, crashed=True)
            await keeper.run_pass()
            wake.clear()
            assert not keeper._pending
            state = keeper._retry[(current_workspace_id(), project_id, identity_id)]
            before = (state.failures, state.not_before, state.ended, state.error)
            assert state.failures and state.not_before > factory._monotonic()
            sessions_before = all_session_ids(db_uri)
            started = await _start(client, project_id, identity_id, editor)
            assert (started.status_code, started.json()) == (baseline.status_code, baseline.json())
            assert (state.failures, state.not_before, state.ended, state.error) == before
            assert not keeper._pending and not wake.is_set()
            assert all_session_ids(db_uri) == sessions_before
        finally:
            keeper.detach()
        roles = identities.list_identities(project_id).items
    # An identity start, and a Manager's change to identities, don't.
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

    def cap_from_loaded_origin(request: Request, source_session_id: str) -> int | None:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
            try:
                return source_level_cap(request, source_session_id)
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
