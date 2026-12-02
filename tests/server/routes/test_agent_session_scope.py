"""While Factory is on, an agent can't reach sessions in another project.

With the ``factory`` flag off, an agent can reach every session its person can, exactly
as before, and the scope runs no queries.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server import agent_session_scope
from omnigent.server.agent_session_scope import AgentSessionScope
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._agent_origin import MAX_RUNNER_SESSIONS, AgentOrigin
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_projects_crud import ALICE, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client

_LIST = "/v1/sessions?kind=any&limit=100"


def _set_factory(app: FastAPI, enabled: bool) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if enabled else ""}
    )


async def _project_id(client: httpx.AsyncClient, name: str) -> str:
    created = await client.post("/v1/projects", json={"name": name}, headers=_as_user(ALICE))
    assert created.status_code in (200, 201), created.text
    return created.json()["id"]


def _session(db_uri: str, agent_id: str, **values: Any) -> str:
    session = SqlAlchemyConversationStore(db_uri).create_conversation(agent_id=agent_id, **values)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
    return session.id


async def _alice_with_two_projects(client: httpx.AsyncClient, db_uri: str) -> dict[str, Any]:
    """Set up Alice's agent in project Own, with her other sessions: one in Own, one in
    Other with a sub-agent and a worker the agent started there, and one in no project."""
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    source = _session(db_uri, agent_id, project_id=own)
    other_session = _session(db_uri, agent_id, project_id=other)
    return {
        "agent": {
            **_as_user(ALICE),
            **_bind_runner(db_uri, source),
            ORCHESTRATION_SOURCE_HEADER: source,
        },
        "own_session": _session(db_uri, agent_id, project_id=own),
        "other_session": other_session,
        # A sub-agent of a session in the other project belongs to that project too.
        "other_child": _session(db_uri, agent_id, parent_conversation_id=other_session),
        "unfiled": _session(db_uri, agent_id),
        # A worker the agent started in the other project stays the agent's.
        "started": _session(
            db_uri, agent_id, project_id=other, labels={CREATED_BY_SESSION_LABEL_KEY: source}
        ),
    }


def _listed(response: httpx.Response) -> set[str]:
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["data"]}


async def test_with_factory_on_an_agent_reaches_only_its_own_project_and_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    agent = alice["agent"]

    # Alice herself opens every session; her agent can't open the other project's.
    for session_id in (alice["other_session"], alice["other_child"]):
        for suffix in ("", "/items"):
            path = f"/v1/sessions/{session_id}{suffix}"
            assert (await client.get(path, headers=_as_user(ALICE))).status_code == 200, path
            refused = await client.get(path, headers=agent)
            assert refused.status_code == 404, (path, refused.text)
    other = alice["other_session"]
    fork = await client.post(f"/v1/sessions/{other}/fork", json={}, headers=agent)
    assert fork.status_code == 404, fork.text
    rename = await client.patch(f"/v1/sessions/{other}", json={"title": "x"}, headers=agent)
    assert rename.status_code == 404, rename.text

    readable = {alice["own_session"], alice["unfiled"], alice["started"]}
    for session_id in readable:
        assert (await client.get(f"/v1/sessions/{session_id}", headers=agent)).status_code == 200

    # The list hides the other project's sessions from the agent, not from Alice.
    seen_by_alice = _listed(await client.get(_LIST, headers=_as_user(ALICE)))
    seen_by_agent = _listed(await client.get(_LIST, headers=agent))
    assert {other, alice["other_child"]} <= seen_by_alice
    assert not {other, alice["other_child"]} & seen_by_agent
    assert readable <= seen_by_agent


async def test_with_factory_on_a_runner_token_call_without_a_source_header_is_scoped_too(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Leaving the source header off doesn't widen an agent's reach: the sessions on its
    runner are used in its place, on reads and on the session list."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    token_only = {
        key: value for key, value in alice["agent"].items() if key != ORCHESTRATION_SOURCE_HEADER
    }

    for suffix in ("", "/items", "/comments"):
        refused = await client.get(
            f"/v1/sessions/{alice['other_session']}{suffix}", headers=token_only
        )
        assert refused.status_code == 404, (suffix, refused.text)
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=token_only)
    assert own.status_code == 200, own.text
    assert alice["other_session"] not in _listed(await client.get(_LIST, headers=token_only))


async def test_with_factory_on_a_named_session_must_be_the_agents_own_on_its_runner(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Naming another session the person can see, here an unfiled one, doesn't lift the
    scope: the header counts only for a session bound to the calling runner."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    spoofed = {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}

    other = f"/v1/sessions/{alice['other_session']}"
    assert (await client.get(other, headers=spoofed)).status_code == 404
    assert alice["other_session"] not in _listed(await client.get(_LIST, headers=spoofed))
    missing = {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: "0" * 32}
    assert (await client.get(other, headers=missing)).status_code == 404


def _token_only(headers: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}


async def test_with_factory_on_a_token_for_a_runner_hosting_two_projects_reaches_neither(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner token alone speaks for every session on its runner. Each of those sessions
    refuses the other project's sessions, so both projects are refused. With the source
    header, the agent still reaches its own project."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    # Alice's runner also hosts her session in the other project.
    _bind_runner(db_uri, alice["other_session"])
    token_only = _token_only(alice["agent"])

    filed = {alice["own_session"], alice["other_session"], alice["other_child"]}
    for session_id in filed:
        response = await client.get(f"/v1/sessions/{session_id}", headers=token_only)
        assert response.status_code == 404, (session_id, response.text)
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=token_only)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=token_only))
    assert alice["unfiled"] in seen
    assert not filed & seen
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=alice["agent"])
    assert own.status_code == 200, own.text


async def test_with_factory_on_a_token_for_an_overflowing_runner_reaches_only_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner with more sessions than are checked is treated as restricted, instead of
    speaking for an arbitrary subset of them."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    token_only = _token_only(alice["agent"])
    own = f"/v1/sessions/{alice['own_session']}"
    assert (await client.get(own, headers=token_only)).status_code == 200

    # Counting the source session, Alice now owns one more session on the runner than the
    # limit checks.
    agent_id = SqlAlchemyConversationStore(db_uri).get_conversation(alice["unfiled"]).agent_id
    for _ in range(MAX_RUNNER_SESSIONS):
        _bind_runner(db_uri, _session(db_uri, agent_id))

    refused = await client.get(own, headers=token_only)
    assert refused.status_code == 404, refused.text
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=token_only)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=token_only))
    assert alice["unfiled"] in seen
    assert alice["own_session"] not in seen


async def test_with_factory_on_an_unverified_agent_call_reaches_only_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A runner token that no session is bound to fails closed instead of reaching
    everything its person can."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    bogus = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token"}

    for session_id in (alice["other_session"], alice["own_session"]):
        response = await client.get(f"/v1/sessions/{session_id}", headers=bogus)
        assert response.status_code == 404, (session_id, response.text)
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=bogus)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=bogus))
    assert alice["unfiled"] in seen
    assert not {alice["other_session"], alice["own_session"]} & seen


async def test_with_factory_on_the_scope_keeps_the_resolvers_fail_closed_empty_set(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the agent-origin resolver verifies no session, the agent reaches only unfiled
    sessions, even its own project's and ones it started."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    agent = alice["agent"]
    monkeypatch.setattr(
        agent_session_scope, "resolve_agent_origin", lambda *_a, **_k: AgentOrigin(is_agent=True)
    )

    filed = {alice["own_session"], alice["other_session"], alice["started"]}
    for session_id in filed:
        response = await client.get(f"/v1/sessions/{session_id}", headers=agent)
        assert response.status_code == 404, (session_id, response.text)
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=agent)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=agent))
    assert alice["unfiled"] in seen
    assert not filed & seen


async def test_with_factory_off_an_agent_reaches_what_its_person_does_and_no_scope_query_runs(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_factory(multi_user_app, False)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)

    def no_lookup(*_args: object) -> list[Any]:
        raise AssertionError("the agent scope looked up sessions while Factory is off")

    monkeypatch.setattr(AgentSessionScope, "_calling_sessions", no_lookup)
    token_only = {
        key: value for key, value in alice["agent"].items() if key != ORCHESTRATION_SOURCE_HEADER
    }
    for headers in (alice["agent"], token_only):
        for suffix in ("", "/items"):
            path = f"/v1/sessions/{alice['other_session']}{suffix}"
            response = await client.get(path, headers=headers)
            assert response.status_code == 200, (path, response.text)
        seen = _listed(await client.get(_LIST, headers=headers))
        assert {alice["other_session"], alice["other_child"]} <= seen


def test_every_route_naming_a_session_carries_the_scope(multi_user_app: FastAPI) -> None:
    """Session routes on any router, websockets included, get the scope dependency."""
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import Mount

    def routes(items: list[Any], prefix: str = "") -> Any:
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


async def test_a_persons_requests_never_reach_the_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Calls without runner headers skip the scope inline, so the list and session reads
    don't add a trip to a worker thread, even with Factory on."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)

    def unreachable(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the agent scope ran for a person's request")

    monkeypatch.setattr(AgentSessionScope, "hidden_ids", unreachable)
    monkeypatch.setattr(AgentSessionScope, "source", unreachable)
    assert alice["other_session"] in _listed(await client.get(_LIST, headers=_as_user(ALICE)))
    response = await client.get(f"/v1/sessions/{alice['other_session']}", headers=_as_user(ALICE))
    assert response.status_code == 200, response.text
