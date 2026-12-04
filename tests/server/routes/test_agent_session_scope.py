"""An agent can't read another project's sessions, even when its person can."""

import uuid

import pytest
from starlette.requests import Request

from omnigent.db.utils import tally_statements
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.agent_session_scope import agent_session_scope, agent_source
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.routes.test_project_intake import _agent_headers, _project
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents


async def test_an_agent_reads_only_its_own_project_and_unfiled_sessions(multi_user_client, db_uri):
    client = multi_user_client
    own = await _project(client, ALICE, "Own factory")
    other = await _project(client, BOB, "Other factory")
    await client.post(
        f"/v1/projects/{other['id']}/shares", json={"user_id": ALICE}, headers=_as_user(BOB)
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    other_lead = other["main_session_id"]
    agent_id = conversations.get_conversation(other_lead).agent_id
    other_child = conversations.create_conversation(
        parent_conversation_id=other_lead, agent_id=agent_id
    )
    unfiled = conversations.create_conversation(agent_id=agent_id)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, unfiled.id, LEVEL_OWNER)
    agent = _agent_headers(db_uri, own["id"], ALICE)

    # Alice herself can open the shared project's Lead; her agent can't, or its sub-agent.
    for path in (
        f"/v1/sessions/{other_lead}",
        f"/v1/sessions/{other_lead}/items",
        f"/v1/sessions/{other_child.id}",
    ):
        assert (await client.get(path, headers=_as_user(ALICE))).status_code == 200, path
        refused = await client.get(path, headers=agent)
        assert refused.status_code == 404, (path, refused.text)
    fork = await client.post(f"/v1/sessions/{other_lead}/fork", json={}, headers=agent)
    assert fork.status_code == 404, fork.text
    rename = await client.patch(f"/v1/sessions/{other_lead}", json={"title": "x"}, headers=agent)
    assert rename.status_code == 404, rename.text

    # Its own project's sessions, unfiled ones, and a worker it started elsewhere stay readable.
    second = await _project(client, ALICE, "Second factory")
    source_id = agent[ORCHESTRATION_SOURCE_HEADER]
    started = conversations.create_conversation(
        agent_id=agent_id,
        project_id=second["id"],
        labels={CREATED_BY_SESSION_LABEL_KEY: source_id},
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, started.id, LEVEL_OWNER)
    readable = (own["main_session_id"], unfiled.id, started.id)
    for session_id in readable:
        assert (await client.get(f"/v1/sessions/{session_id}", headers=agent)).status_code == 200

    # Listing hides Alice's sessions in her other projects from the agent, not from Alice.

    def listed(response) -> set[str]:
        assert response.status_code == 200, response.text
        return {row["id"] for row in response.json()["data"]}

    query = "/v1/sessions?kind=any&limit=100"
    seen_by_alice = listed(await client.get(query, headers=_as_user(ALICE)))
    seen_by_agent = listed(await client.get(query, headers=agent))
    assert {second["main_session_id"], own["main_session_id"], unfiled.id} <= seen_by_alice
    assert second["main_session_id"] not in seen_by_agent
    assert set(readable) <= seen_by_agent
    # A person sending the header for a session that isn't theirs only narrows their view.
    spoofed = {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: own["main_session_id"]}
    assert (await client.get(f"/v1/sessions/{other_lead}", headers=spoofed)).status_code == 404


async def test_a_runner_token_call_without_a_source_header_is_scoped_too(
    multi_user_client, db_uri
):
    """Leaving the source header off doesn't widen an agent's reach: its runner's sessions
    stand in for it, on reads, on the session list and for a sub-agent's calls."""
    client = multi_user_client
    own = await _project(client, ALICE, "Own factory")
    other = await _project(client, BOB, "Other factory")
    await client.post(
        f"/v1/projects/{other['id']}/shares", json={"user_id": ALICE}, headers=_as_user(BOB)
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    other_lead = other["main_session_id"]
    agent = _agent_headers(db_uri, own["id"], ALICE)
    token_only = {key: value for key, value in agent.items() if key != ORCHESTRATION_SOURCE_HEADER}

    path = f"/v1/sessions/{other_lead}"
    assert (await client.get(path, headers=_as_user(ALICE))).status_code == 200
    for suffix in ("", "/items", "/comments"):
        refused = await client.get(path + suffix, headers=token_only)
        assert refused.status_code == 404, (suffix, refused.text)
    own_lead = await client.get(f"/v1/sessions/{own['main_session_id']}", headers=token_only)
    assert own_lead.status_code == 200, own_lead.text

    listed = await client.get("/v1/sessions?kind=any&limit=100", headers=token_only)
    assert listed.status_code == 200, listed.text
    assert other_lead not in {row["id"] for row in listed.json()["data"]}

    # A sub-agent of the calling session reaches no further than its parent.
    source_id = agent[ORCHESTRATION_SOURCE_HEADER]
    child = conversations.create_conversation(
        parent_conversation_id=source_id,
        agent_id=conversations.get_conversation(other_lead).agent_id,
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, child.id, LEVEL_OWNER)
    as_child = {**token_only, ORCHESTRATION_SOURCE_HEADER: child.id}
    assert (await client.get(path, headers=as_child)).status_code == 404


async def test_a_malformed_calling_session_header_is_refused_with_a_clear_403(
    multi_user_client, db_uri
):
    """A source header that isn't a session ID gets the ticket tools' refusal, not a
    misleading not-found, on session reads and the session list, token or no token."""
    client = multi_user_client
    own = await _project(client, ALICE, "Own factory")
    agent = _agent_headers(db_uri, own["id"], ALICE)
    lead = f"/v1/sessions/{own['main_session_id']}"
    token_only = {key: value for key, value in agent.items() if key != ORCHESTRATION_SOURCE_HEADER}
    callers = {
        "token": {**token_only, ORCHESTRATION_SOURCE_HEADER: "not-a-session"},
        "no token": {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: "not-a-session"},
    }
    for name, headers in callers.items():
        for path in (lead, f"{lead}/labels", "/v1/sessions?kind=any&limit=10"):
            refused = await client.get(path, headers=headers)
            assert refused.status_code == 403, (name, path, refused.text)
            assert refused.json()["error"]["message"] == "Invalid calling session", (name, path)
    # The well-formed header, its dashed form, the token alone and the person are unchanged.
    dashed = {
        **agent,
        ORCHESTRATION_SOURCE_HEADER: str(uuid.UUID(agent[ORCHESTRATION_SOURCE_HEADER])),
    }
    for headers in (agent, dashed, token_only, _as_user(ALICE)):
        assert (await client.get(f"{lead}/labels", headers=headers)).status_code == 200


def test_every_route_naming_a_session_carries_the_scope(multi_user_app):
    """Session routes on any router, websockets included, refuse other projects' sessions."""
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import Mount

    def routes(items, prefix=""):
        for route in items:
            if isinstance(route, Mount):
                yield from routes(route.routes, prefix + route.path)
            else:
                yield prefix + getattr(route, "path", ""), route

    named = [
        (path, route)
        for path, route in routes(multi_user_app.routes)
        if "{session_id}" in path or "{source_id}" in path
    ]
    assert len(named) > 100
    assert any(isinstance(route, APIWebSocketRoute) for _, route in named)
    unscoped = [
        path
        for path, route in named
        if not any(
            getattr(dependency.call, "__name__", "") == "refuse_other_project_session"
            for dependency in getattr(getattr(route, "dependant", None), "dependencies", [])
        )
    ]
    assert unscoped == []


def _session_call(session_id: str, headers: dict[str, str]) -> Request:
    """A GET naming *session_id*, as the app-wide scope dependency receives it."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "scheme": "http",
            "server": ("testserver", 80),
            "root_path": "",
            "path": f"/v1/sessions/{session_id}",
            "query_string": b"",
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "path_params": {"session_id": session_id},
        }
    )


async def _is_refused(scope, session_id: str, headers: dict[str, str]) -> bool:
    try:
        await scope(_session_call(session_id, headers))
    except OmnigentError as error:
        assert error.code == ErrorCode.NOT_FOUND
        return True
    return False


async def test_scope_decisions_across_lineages_runners_and_headers(db_uri):
    """Which calls are refused, for deep sub-agents, moved sessions, runners bound in two
    projects, and source headers that are missing, unknown, malformed or another's."""
    store = SqlAlchemyConversationStore(db_uri)
    own, other = uuid.uuid4().hex, uuid.uuid4().hex

    def session(parent=None, project=None, labels=None):
        return store.create_conversation(
            parent_conversation_id=parent and parent.id, project_id=project, labels=labels
        )

    own_lead = session(project=own)
    own_deep = session(session(session(own_lead)))  # its project is only on the root
    other_lead = session(project=other)
    other_child = session(other_lead)
    moved = session(own_lead, project=own)
    store.set_conversation_project(moved.id, other)  # filed away from its parent's project
    moved_child = session(moved)
    unfiled_out = session(own_lead, project=own)
    store.set_conversation_project(unfiled_out.id, None)  # unfiled: its parent's project holds
    unfiled = session()
    unfiled_child = session(unfiled)
    started_elsewhere = session(project=other, labels={CREATED_BY_SESSION_LABEL_KEY: own_deep.id})

    def runner(*sessions) -> dict[str, str]:
        token = uuid.uuid4().hex
        for bound in sessions:
            assert store.set_runner_id(bound.id, token_bound_runner_id(token))
        return {RUNNER_TUNNEL_TOKEN_HEADER: token}

    deep_runner = runner(own_deep)
    two_projects = runner(session(own_deep), other_child)
    unfiled_runner = runner(unfiled_child)
    scope = agent_session_scope(store)

    targets = {
        "own lead": (own_lead, False),
        "own deep sub-agent": (own_deep, False),
        "other lead": (other_lead, True),
        "other sub-agent": (other_child, True),
        "moved to other": (moved, True),
        "child of moved": (moved_child, True),
        "unfiled out of own": (unfiled_out, False),
        "unfiled": (unfiled, False),
        "unfiled sub-agent": (unfiled_child, False),
        "started elsewhere by the caller": (started_elsewhere, False),
    }
    for name, (target, refused) in targets.items():
        assert await _is_refused(scope, target.id, deep_runner) is refused, ("token", name)
        # The source header names the caller exactly; its runner's other sessions don't count.
        as_source = {**two_projects, ORCHESTRATION_SOURCE_HEADER: own_deep.id}
        assert await _is_refused(scope, target.id, as_source) is refused, ("header", name)
        # A runner with sessions in both projects reaches both; one outside any project, all.
        assert not await _is_refused(scope, target.id, two_projects), ("two projects", name)
        assert not await _is_refused(scope, target.id, unfiled_runner), ("unfiled runner", name)

    # A source header naming no session falls back to the runner's sessions.
    for header in (uuid.uuid4().hex, ""):
        unknown = {**deep_runner, ORCHESTRATION_SOURCE_HEADER: header}
        assert await _is_refused(scope, other_lead.id, unknown), header
        assert not await _is_refused(scope, own_lead.id, unknown), header
        assert not await _is_refused(scope, other_lead.id, {ORCHESTRATION_SOURCE_HEADER: header})
    # A malformed one is refused outright, with or without a token, and never read as missing.
    for malformed in (
        {**deep_runner, ORCHESTRATION_SOURCE_HEADER: "x"},
        {ORCHESTRATION_SOURCE_HEADER: "x"},
    ):
        with pytest.raises(OmnigentError) as refusal:
            await scope(_session_call(own_lead.id, malformed))
        assert refusal.value.code == ErrorCode.FORBIDDEN
        assert str(refusal.value) == "Invalid calling session"
    # A header naming another project's session scopes the call to that project instead.
    as_other = {**deep_runner, ORCHESTRATION_SOURCE_HEADER: other_child.id}
    assert not await _is_refused(scope, other_lead.id, as_other)
    assert await _is_refused(scope, own_lead.id, as_other)
    # An unknown target is left to the route's own 404.
    assert not await _is_refused(scope, uuid.uuid4().hex, deep_runner)
    two_sources, two_scoped = agent_source(_session_call(own_lead.id, two_projects), store)
    assert two_scoped == {own, other} and len(two_sources) == 2


async def test_the_scope_reads_stay_fixed_however_many_sessions_a_runner_holds(db_uri):
    """A token-only call reads the runner's sessions and each level of parents once."""
    store = SqlAlchemyConversationStore(db_uri)
    project = uuid.uuid4().hex
    lead = store.create_conversation(project_id=project)
    scope = agent_session_scope(store)

    async def statements_with(bound: int) -> int:
        token = uuid.uuid4().hex
        for _ in range(bound):
            middle = store.create_conversation(parent_conversation_id=lead.id)
            worker = store.create_conversation(parent_conversation_id=middle.id)
            store.set_runner_id(worker.id, token_bound_runner_id(token))
        with tally_statements() as tally:
            assert tally is not None
            assert not await _is_refused(scope, lead.id, {RUNNER_TUNNEL_TOKEN_HEADER: token})
        return tally.statements

    one = await statements_with(1)
    assert await statements_with(40) == one
    assert one <= 12
