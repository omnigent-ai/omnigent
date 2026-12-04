"""While Factory is on, an agent can't reach sessions in another project.

With the ``factory`` flag off, an agent can reach every session its person can, exactly
as before, and the scope runs no queries.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.requests import HTTPConnection

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.agent_session_scope import AgentSessionScope, FiledOrigin
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes import _agent_origin
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.integration._session_continuation import (
    create_placed_session,
    install_live_runner,
    resolve_harness_as,
)
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_project_intake import _agent_headers, _project
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client
from tests.server.routes.test_projects_crud import project_agents as project_agents

_LIST = "/v1/sessions?kind=any&limit=100"


def _set_factory(app: FastAPI, enabled: bool) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if enabled else ""}
    )


def _set_features(app: FastAPI, features: str) -> None:
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})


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
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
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

    # Foreign private sessions and missing IDs keep the same not-found response.
    bob_agent = (await create_test_agent(client, user=BOB))["id"]
    private = SqlAlchemyConversationStore(db_uri).create_conversation(agent_id=bob_agent)
    SqlAlchemyPermissionStore(db_uri).grant(BOB, private.id, LEVEL_OWNER)
    for target in (private.id, "e" * 32):
        response = await client.patch(
            f"/v1/sessions/{target}", json={"title": "Updated"}, headers=agent
        )
        assert response.status_code == 404, response.text
    assert SqlAlchemyConversationStore(db_uri).get_conversation(private.id).title == private.title

    readable = {alice["own_session"], alice["unfiled"], alice["started"]}
    for session_id in readable:
        assert (await client.get(f"/v1/sessions/{session_id}", headers=agent)).status_code == 200

    # The list hides the other project's sessions from the agent, not from Alice.
    seen_by_alice = _listed(await client.get(_LIST, headers=_as_user(ALICE)))
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.server.routes.sessions import routes_core

    conversations = SqlAlchemyConversationStore(db_uri)
    stale = (other, alice["unfiled"], alice["own_session"])
    for session_id in stale:
        conversations.set_runner_id(session_id, "f" * 32)
        conversations.set_session_live_status(session_id, "running")
        _session_status_cache.pop(session_id, None)
    probed: list[str] = []
    settle = routes_core._settle_orphaned_running_rows

    def offline(session_ids):
        probed.extend(session_ids)
        return {key: SimpleNamespace(runner_online=False, host_online=None) for key in session_ids}

    async def settle_with_offline_runners(rows, **kwargs):
        await settle(rows, **{**kwargs, "liveness_lookup": offline})

    monkeypatch.setattr(routes_core, "_settle_orphaned_running_rows", settle_with_offline_runners)
    seen_by_agent = _listed(await client.get(_LIST, headers=agent))
    assert probed == [alice["own_session"]]
    assert conversations.get_conversation(other).live_status == "running"
    assert conversations.get_conversation(alice["unfiled"]).live_status == "running"
    assert conversations.get_conversation(alice["own_session"]).live_status == "idle"
    assert {other, alice["other_child"]} <= seen_by_alice
    assert not {other, alice["other_child"]} & seen_by_agent
    assert readable <= seen_by_agent

    from omnigent.server.routes.sessions import routes_items

    parent = conversations.get_conversation(alice["own_session"])
    foreign = conversations.get_conversation(other)
    children = {
        project_id: _session(
            db_uri,
            parent.agent_id,
            kind="sub_agent",
            parent_conversation_id=parent.id,
            project_id=project_id,
        )
        for project_id in (parent.project_id, foreign.project_id)
    }
    summarized: list[str] = []
    summarize = routes_items._child_session_summaries_from_conversations

    async def record_summaries(rows, *args, **kwargs):
        summarized.extend(row.id for row in rows)
        return await summarize(rows, *args, **kwargs)

    monkeypatch.setattr(
        routes_items, "_child_session_summaries_from_conversations", record_summaries
    )
    hidden_child = children[foreign.project_id]
    assert (await client.get(f"/v1/sessions/{hidden_child}", headers=agent)).status_code == 404
    for descendants in (False, True):
        path = f"/v1/sessions/{parent.id}/child_sessions"
        params: dict[str, Any] = {"descendants": str(descendants).lower(), "limit": 1}
        summarized.clear()
        visible: set[str] = set()
        for page_number in range(2):
            page = await client.get(path, headers=agent, params=params)
            visible.update(_listed(page))
            body = page.json()
            assert body["has_more"] is (page_number == 0)
            assert body["last_id"] is not None
            params["after"] = body["last_id"]
        assert visible == {children[parent.project_id]}
        assert summarized == [children[parent.project_id]]
        assert _listed(
            await client.get(
                path, headers=_as_user(ALICE), params={"descendants": str(descendants).lower()}
            )
        ) == set(children.values())

    conversations.set_session_usage(parent.id, {"total_cost_usd": 1.0})
    conversations.set_session_usage(children[parent.project_id], {"total_cost_usd": 2.0})
    conversations.set_session_usage(hidden_child, {"total_cost_usd": 4.0})
    cost_path = f"/v1/sessions/{parent.id}/agent_costs"
    for headers, expected_ids, total in (
        (agent, {parent.id, children[parent.project_id]}, 3.0),
        (_as_user(ALICE), {parent.id, *children.values()}, 7.0),
    ):
        response = await client.get(cost_path, headers=headers)
        assert response.status_code == 200, response.text
        costs = {row["id"]: row["cost_usd"] for row in response.json()["data"]}
        assert set(costs) == expected_ids
        assert costs[parent.id] == total

    from unittest.mock import AsyncMock

    from omnigent.runtime import session_stream
    from omnigent.server.routes.sessions import routes_events
    from tests.server.integration.test_sessions_permissions import _end_stream_via_close

    with monkeypatch.context() as deletion:
        stop = AsyncMock()
        deletion.setattr(routes_events, "_best_effort_stop", stop)
        refused = await client.delete(f"/v1/sessions/{parent.id}", headers=agent)
        assert refused.status_code == 404, refused.text
        stop.assert_not_called()
        assert all(
            conversations.get_conversation(child) is not None for child in children.values()
        )
        assert conversations.get_conversation(parent.id) is not None

    # The snapshot filters before preview reads; live deltas use the same policy.
    monkeypatch.setattr(
        routes_events, "_child_session_summaries_from_conversations", record_summaries
    )
    conversations.set_runner_id(parent.id, None)
    for headers, expected in (
        (agent, {children[parent.project_id]}),
        (_as_user(ALICE), set(children.values())),
    ):
        summarized.clear()
        stream = asyncio.create_task(
            client.get(f"/v1/sessions/{parent.id}/stream", headers=headers)
        )
        try:
            for _ in range(200):
                if set(summarized) == expected:
                    break
                await asyncio.sleep(0.01)
            assert set(summarized) == expected
            for child_id in children.values():
                session_stream.publish(
                    parent.id,
                    {
                        "type": "session.child_session.updated",
                        "conversation_id": parent.id,
                        "child_session_id": child_id,
                        "child": {"id": child_id, "status": "idle"},
                    },
                )
            response = await _end_stream_via_close(parent.id, stream)
            assert response.status_code == 200, response.text
            updates = [
                json.loads(line[6:])
                for line in response.text.splitlines()
                if line.startswith("data: {") and "session.child_session.updated" in line
            ]
            assert len(updates) == 2 * len(expected)
            assert {update["child_session_id"] for update in updates} == expected
        finally:
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)


async def test_with_factory_on_a_runner_token_call_without_a_source_header_is_scoped_too(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Leaving the source header off doesn't widen an agent's reach: the sessions on its
    runner are used in its place, on reads and on the session list."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    token_only = _token_only(alice["agent"])

    for suffix in ("", "/items", "/comments"):
        refused = await client.get(
            f"/v1/sessions/{alice['other_session']}{suffix}", headers=token_only
        )
        assert refused.status_code == 404, (suffix, refused.text)
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=token_only)
    assert own.status_code == 200, own.text
    assert alice["other_session"] not in _listed(await client.get(_LIST, headers=token_only))

    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    configured = await client.patch(
        f"/v1/projects/{source.project_id}",
        headers=_as_user(ALICE),
        json={"config": {"workspace": "/project-default", "git": {"base": "main"}}},
    )
    assert configured.status_code == 200, configured.text
    created = await client.post(
        "/v1/sessions", headers=token_only, json={"agent_id": source.agent_id}
    )
    assert created.status_code == 201, created.text
    saved = store.get_conversation(created.json()["id"])
    assert saved.project_id == source.project_id
    assert saved.workspace != "/project-default"
    assert saved.git_branch is None

    # Alice's runner also hosts her session in the other project.
    _bind_runner(db_uri, alice["other_session"])

    filed = {alice["own_session"], alice["other_child"]}
    for session_id in filed:
        response = await client.get(f"/v1/sessions/{session_id}", headers=token_only)
        assert response.status_code == 404, (session_id, response.text)
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=token_only)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=token_only))
    assert alice["unfiled"] in seen
    assert not filed & seen
    assert alice["other_session"] in seen
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=alice["agent"])
    assert own.status_code == 200, own.text


def _token_only(headers: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}


@pytest.mark.parametrize(
    "caller,expected",
    [
        ("named", {"Own"}),
        ("token_only", {"Own", "Other"}),
        ("unverified", set()),
        ("person", {"Own", "Other", "Empty", "Legacy"}),
        ("factory_off", {"Own", "Other", "Empty", "Legacy"}),
        ("unfiled", {"Own", "Other", "Empty", "Legacy"}),
    ],
)
async def test_session_project_summaries_follow_the_callers_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    expected: set[str],
) -> None:
    _set_factory(multi_user_app, caller != "factory_off")
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    await _project_id(multi_user_client, "Empty")
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(alice["unfiled"], {"omni_project": "Legacy"})
    headers = alice["agent"]
    if caller == "token_only":
        _bind_runner(db_uri, alice["other_session"])
        headers = _token_only(headers)
    elif caller == "unverified":
        headers = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token"}
    elif caller == "person":
        headers = _as_user(ALICE)
    elif caller == "unfiled":
        headers = {
            **headers,
            **_bind_runner(db_uri, alice["unfiled"]),
            ORCHESTRATION_SOURCE_HEADER: alice["unfiled"],
        }

    def unreachable(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("The request read projects outside the caller's scope")

    if caller in {"person", "factory_off"}:
        monkeypatch.setattr(AgentSessionScope, "source", unreachable)
    elif caller in {"named", "token_only", "unverified"}:
        monkeypatch.setattr(SqlAlchemyConversationStore, "list_projects", unreachable)

    response = await multi_user_client.get("/v1/sessions/projects", headers=headers)
    assert response.status_code == 200, response.text
    assert {project["name"] for project in response.json()} == expected
    assert all(
        project["id"] is not None for project in response.json() if project["name"] != "Legacy"
    )


async def test_with_factory_on_a_token_for_an_overflowing_runner_reaches_only_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str, monkeypatch
) -> None:
    """A runner with more sessions than are checked is treated as restricted, instead of
    speaking for an arbitrary subset of them."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    token_only = _token_only(alice["agent"])
    own = f"/v1/sessions/{alice['own_session']}"
    assert (await client.get(own, headers=token_only)).status_code == 200

    monkeypatch.setattr(_agent_origin, "MAX_RUNNER_SESSIONS", 0)

    refused = await client.get(own, headers=token_only)
    assert refused.status_code == 404, refused.text
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=token_only)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=token_only))
    assert alice["unfiled"] in seen
    assert alice["own_session"] not in seen


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
@pytest.mark.parametrize("bound_session", ["archived", "overlong_chain"])
async def test_inactive_or_unresolved_bound_sessions_do_not_widen_a_runners_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    factory: bool,
    bound_session: str,
) -> None:
    if not factory and bound_session == "archived":
        pytest.skip(
            "With Factory off, the board's agent-scope rule applies, so main's "
            "no-restriction expectation for an archived bound session does not apply."
        )
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source_id = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    agent_id = store.get_conversation(source_id).agent_id
    if bound_session == "archived":
        store.update_conversation(source_id, archived=True)
    else:
        assert store.clear_runner_id(source_id)
        # The root is beyond the ownership resolver's 32-session limit.
        for _ in range(32):
            source_id = _session(db_uri, agent_id, parent_conversation_id=source_id)
        _bind_runner(db_uri, source_id)
    _bind_runner(db_uri, alice["unfiled"])
    headers = _token_only(alice["agent"])
    if not factory:

        def no_lookup(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the agent origin was resolved while Factory is off")

        monkeypatch.setattr(_agent_origin, "resolve_agent_origin", no_lookup)
        monkeypatch.setattr("omnigent.server.agent_session_scope.resolve_agent_origin", no_lookup)

    target = alice["other_session"]
    original_title = store.get_conversation(target).title
    response = await client.patch(
        f"/v1/sessions/{target}", headers=headers, json={"title": "Changed"}
    )
    assert response.status_code == (404 if factory else 200), response.text
    assert store.get_conversation(target).title == (original_title if factory else "Changed")
    readable = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=headers)
    assert readable.status_code == 200, readable.text
    if factory and bound_session == "archived":
        own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=headers)
        assert own.status_code == 200, own.text
    if factory and bound_session == "overlong_chain":
        unfiled = _session(db_uri, agent_id)
        refused = await client.patch(
            f"/v1/sessions/{unfiled}", headers=headers, json={"title": "Changed"}
        )
        assert refused.status_code == 403, refused.text
        created = await client.post("/v1/sessions", headers=headers, json={"agent_id": agent_id})
        assert created.status_code == 403, created.text


@pytest.mark.parametrize("origin", ["unbound_token", "unbound_source"])
async def test_with_factory_on_an_unverified_agent_call_reaches_only_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str, origin
) -> None:
    """A runner token that no session is bound to fails closed instead of reaching
    everything its person can."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    bogus = (
        {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token"}
        if origin == "unbound_token"
        else {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}
    )

    for session_id in (alice["other_session"], alice["own_session"]):
        response = await client.get(f"/v1/sessions/{session_id}", headers=bogus)
        assert response.status_code == 404, (session_id, response.text)
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=bogus)
    assert unfiled.status_code == 200, unfiled.text
    seen = _listed(await client.get(_LIST, headers=bogus))
    assert alice["unfiled"] in seen
    assert not {alice["other_session"], alice["own_session"]} & seen


async def test_with_factory_off_a_filed_agent_stays_in_its_project_and_its_person_runs_no_lookup(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With Factory off, a filed agent still reaches only its project's and unfiled sessions.

    Main's version of this test has the agent reach everything its person does; this branch
    keeps a filed agent inside its project whether or not Factory is on.
    """
    _set_factory(multi_user_app, False)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)

    # Alice herself reaches every session, and no agent-scope lookup runs for her.
    def no_lookup(*_args: object) -> list[Any]:
        raise AssertionError("the agent scope looked up sessions for a person")

    with monkeypatch.context() as patched:
        patched.setattr(AgentSessionScope, "_calling_sessions", no_lookup)
        for suffix in ("", "/items"):
            path = f"/v1/sessions/{alice['other_session']}{suffix}"
            assert (await client.get(path, headers=_as_user(ALICE))).status_code == 200, path
        seen_by_alice = _listed(await client.get(_LIST, headers=_as_user(ALICE)))
    assert {alice["other_session"], alice["other_child"]} <= seen_by_alice

    for headers in (alice["agent"], _token_only(alice["agent"])):
        for session_id in (alice["other_session"], alice["other_child"]):
            for suffix in ("", "/items"):
                path = f"/v1/sessions/{session_id}{suffix}"
                refused = await client.get(path, headers=headers)
                assert refused.status_code == 404, (path, refused.text)
        for session_id in (alice["own_session"], alice["unfiled"], alice["started"]):
            response = await client.get(f"/v1/sessions/{session_id}", headers=headers)
            assert response.status_code == 200, (session_id, response.text)
        seen = _listed(await client.get(_LIST, headers=headers))
        assert not {alice["other_session"], alice["other_child"]} & seen
        assert {alice["own_session"], alice["unfiled"], alice["started"]} <= seen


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

    anonymous_agent = {
        key: value for key, value in alice["agent"].items() if key != "X-Forwarded-Email"
    }
    for target in (alice["own_session"], "e" * 32):
        response = await client.get(f"/v1/sessions/{target}", headers=anonymous_agent)
        assert response.status_code == 401, response.text


@pytest.mark.parametrize("method,suffix", [("PATCH", ""), ("POST", "/browser/action_request")])
@pytest.mark.parametrize("body", [b"", b"not json"])
async def test_invalid_request_bodies_keep_the_validation_response(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    method: str,
    suffix: str,
    body: bytes,
) -> None:
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    response = await client.request(
        method,
        f"/v1/sessions/{alice['own_session']}{suffix}",
        content=body,
        headers={**alice["agent"], "Content-Type": "text/plain"},
    )
    assert response.status_code == 422, response.text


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


def _unfiled_agent_headers(db_uri: str, user: str) -> dict[str, str]:
    """Headers of an agent session with no project, owned by *user*, on its bound runner."""
    source = SqlAlchemyConversationStore(db_uri).create_conversation()
    SqlAlchemyPermissionStore(db_uri).grant(user, source.id, LEVEL_OWNER)
    return {
        **_as_user(user),
        **_bind_runner(db_uri, source.id),
        ORCHESTRATION_SOURCE_HEADER: source.id,
    }


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_an_agent_works_in_its_own_project_and_is_refused_another_on_the_board(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A session filed in project A reaches A's board and settings, not project B's."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    agent = _agent_headers(db_uri, own, ALICE)

    assert (await client.get(f"/v1/projects/{own}/tickets", headers=agent)).status_code == 200
    assert (await client.get(f"/v1/projects/{own}", headers=agent)).status_code == 200
    for path in (f"/v1/projects/{other}/tickets", f"/v1/projects/{other}"):
        refused = await client.get(path, headers=agent)
        assert refused.status_code == 403, (path, refused.text)
        assert "filed in" in refused.text
    owner_view = await client.get(f"/v1/projects/{other}/tickets", headers=_as_user(ALICE))
    assert owner_view.status_code == 200, owner_view.text


async def test_a_factory_route_refuses_an_agent_filed_in_another_project(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    _set_factory(multi_user_app, True)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    for project_id in (own, other):
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    agent = _agent_headers(db_uri, own, ALICE)

    assert (await client.get(f"/v1/projects/{own}/factory", headers=agent)).status_code == 200
    refused = await client.get(f"/v1/projects/{other}/factory", headers=agent)
    assert refused.status_code == 403, refused.text
    owner_view = await client.get(f"/v1/projects/{other}/factory", headers=_as_user(ALICE))
    assert owner_view.status_code == 200, owner_view.text


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_an_unfiled_agent_reaches_every_project_its_person_can(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    agent = _unfiled_agent_headers(db_uri, ALICE)

    # The project read, which the route itself allows an unfiled agent; its tickets are scoped
    # by the board's own rule for unfiled calls.
    for project_id in (own, other):
        response = await client.get(f"/v1/projects/{project_id}", headers=agent)
        assert response.status_code == 200, (project_id, response.text)


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_a_persons_project_requests_never_reach_the_project_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    factory: bool,
) -> None:
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")

    def unreachable(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the project scope ran for a person's request")

    monkeypatch.setattr(AgentSessionScope, "project_refusal", unreachable)
    for project_id in (own, other):
        response = await client.get(f"/v1/projects/{project_id}/tickets", headers=_as_user(ALICE))
        assert response.status_code == 200, (project_id, response.text)


@pytest.mark.parametrize(
    "headers",
    [{RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token"}, {ORCHESTRATION_SOURCE_HEADER: "session"}],
    ids=["unbound_token", "malformed_source"],
)
async def test_with_factory_on_an_agent_whose_session_does_not_verify_reaches_no_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    headers: dict[str, str],
) -> None:
    """Factory on refuses an unverified agent every project, as session routes refuse it."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")

    for project_id in (own, other):
        refused = await client.get(
            f"/v1/projects/{project_id}/tickets", headers={**_as_user(ALICE), **headers}
        )
        assert refused.status_code == 403, (project_id, refused.text)
        assert "could not be verified" in refused.text


@pytest.mark.parametrize(
    "headers,status",
    [
        ({RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token"}, 200),
        # Changed: a malformed source with no usable token now refuses projects, as Factory on.
        ({ORCHESTRATION_SOURCE_HEADER: "session"}, 403),
    ],
    ids=["unbound_token", "malformed_source"],
)
async def test_with_factory_off_an_agent_whose_session_does_not_verify_keeps_its_reach(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    headers: dict[str, str],
    status: int,
) -> None:
    """Factory off: a token that binds no session is left as it was, as a token-only call is.

    A source that doesn't verify, with no usable token, refuses projects as Factory on does.
    """
    _set_factory(multi_user_app, False)
    client = multi_user_client
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")

    for project_id in (own, other):
        response = await client.get(
            f"/v1/projects/{project_id}", headers={**_as_user(ALICE), **headers}
        )
        assert response.status_code == status, (project_id, response.text)


def _connection(app: FastAPI, headers: dict[str, str]) -> HTTPConnection:
    """A request connection carrying *headers*, for calling the scope directly."""
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return HTTPConnection(
        {"type": "http", "app": app, "headers": raw, "client": None, "path": "/"}
    )


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_a_filed_agents_probes_answer_alike_for_matching_mismatched_and_missing_sources(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """The agent runs in a session filed in Own, bound to its runner. A source header naming an
    unfiled session Alice owns, unbound or bound to another runner, gets what the header-less call
    gets. The six probes are refused alike with Factory on and off."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(alice["other_session"]).agent_id
    other = store.get_conversation(alice["other_session"]).project_id
    other_runner = _session(db_uri, agent_id)
    assert store.set_runner_id(other_runner, token_bound_runner_id("another-runner-token")) is True
    sources = {
        "matching": alice["agent"],
        "mismatched_unbound": {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]},
        "mismatched_other_runner": {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: other_runner},
        "missing": _token_only(alice["agent"]),
    }
    probes = (
        ("project_read", "GET", f"/v1/projects/{other}", None, 403),
        ("fork_other_project", "POST", f"/v1/sessions/{alice['other_session']}/fork", {}, 404),
        ("session_read_other_project", "GET", f"/v1/sessions/{alice['other_session']}", None, 404),
        (
            "move_own_into_other",
            "PATCH",
            f"/v1/sessions/{alice['own_session']}",
            {"project_id": other},
            403,
        ),
        ("project_rename", "PATCH", f"/v1/projects/{other}", {"name": "Renamed"}, 403),
        (
            "create_in_other",
            "POST",
            "/v1/sessions",
            {"agent_id": agent_id, "project_id": other},
            403,
        ),
    )
    observed: dict[tuple[str, str], int] = {}
    for label, headers in sources.items():
        for name, method, path, body, _ in probes:
            response = await client.request(method, path, json=body, headers=headers)
            observed[(label, name)] = response.status_code
    # With Factory on, an unverified source hides the filed session it names, so the move of
    # that session is a 404 as the session routes give; with Factory off it's the project's 403.
    unverified_move = 404 if factory else 403
    expected = {
        (label, name): unverified_move
        if name == "move_own_into_other" and label.startswith("mismatched")
        else status
        for label in sources
        for name, _, _, _, status in probes
    }
    assert observed == expected


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
@pytest.mark.parametrize("source", ["bound_source_no_token", "malformed_source", "unbound_token"])
async def test_a_source_that_does_not_verify_without_a_usable_token_reaches_no_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
    source: str,
) -> None:
    """With no runner token whose sessions could stand in, an unverified source gets what an
    unverified origin gets with Factory on: no project and no filed session. Unfiled sessions
    stay readable."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(alice["other_session"]).agent_id
    own = store.get_conversation(alice["own_session"]).project_id
    other = store.get_conversation(alice["other_session"]).project_id
    headers = {
        "bound_source_no_token": {
            **_as_user(ALICE),
            ORCHESTRATION_SOURCE_HEADER: alice["agent"][ORCHESTRATION_SOURCE_HEADER],
        },
        "malformed_source": {**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: "session"},
        "unbound_token": {
            **_as_user(ALICE),
            ORCHESTRATION_SOURCE_HEADER: alice["unfiled"],
            RUNNER_TUNNEL_TOKEN_HEADER: "not-a-bound-token",
        },
    }[source]

    for project_id in (own, other):
        refused = await client.get(f"/v1/projects/{project_id}", headers=headers)
        assert refused.status_code == 403, (project_id, refused.text)
        assert "could not be verified" in refused.text
    hidden = await client.get(f"/v1/sessions/{alice['other_session']}", headers=headers)
    assert hidden.status_code == 404, hidden.text
    unfiled = await client.get(f"/v1/sessions/{alice['unfiled']}", headers=headers)
    if factory and source == "malformed_source":
        # With Factory on the store looks the malformed id up itself, and its failure is a 404.
        assert unfiled.status_code == 404, unfiled.text
        assert (await client.get(_LIST, headers=headers)).status_code == 404
    else:
        assert unfiled.status_code == 200, unfiled.text
        listed = _listed(await client.get(_LIST, headers=headers))
        assert alice["unfiled"] in listed
        assert not {alice["own_session"], alice["other_session"]} & listed
    created = await client.post(
        "/v1/sessions", json={"agent_id": agent_id, "project_id": other}, headers=headers
    )
    # A malformed source fails the Factory-on lookup as a 404, as the reads above do.
    expected_create = 404 if factory and source == "malformed_source" else 403
    assert created.status_code == expected_create, created.text


async def test_filed_origin_is_the_named_source_when_it_verifies_and_the_runner_otherwise(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, False)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    scope: AgentSessionScope = multi_user_app.state.agent_session_scope
    own = store.get_conversation(alice["own_session"]).project_id
    filed = FiledOrigin(frozenset({alice["agent"][ORCHESTRATION_SOURCE_HEADER]}), frozenset({own}))

    def origin(headers: dict[str, str]) -> FiledOrigin | None:
        return scope.filed_origin(_connection(multi_user_app, headers))

    assert origin(alice["agent"]) == filed
    assert origin(_token_only(alice["agent"])) == filed
    assert origin({**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}) == filed
    assert origin(_as_user(ALICE)) is None
    assert origin({**_as_user(ALICE), ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}) == (
        FiledOrigin(frozenset(), frozenset(), unverified=True)
    )
    # A runner whose only session is unfiled is unfiled, as a call without the header is.
    unfiled_token = "unfiled-runner-token"
    assert store.set_runner_id(alice["unfiled"], token_bound_runner_id(unfiled_token)) is True
    unfiled_runner = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: unfiled_token}
    assert origin(unfiled_runner) is None
    assert origin({**unfiled_runner, ORCHESTRATION_SOURCE_HEADER: alice["other_session"]}) is None


async def test_an_unverified_source_schedules_files_and_moves_nothing_with_factory_off(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """With no usable token, a source that doesn't verify can't schedule, file or move into a
    project. A filed session it names is hidden, and an unfiled one is refused as unverified."""
    _set_factory(multi_user_app, False)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    scope: AgentSessionScope = multi_user_app.state.agent_session_scope
    own = store.get_conversation(alice["own_session"]).project_id
    other = store.get_conversation(alice["other_session"]).project_id
    unverified = _connection(
        multi_user_app,
        {
            **_as_user(ALICE),
            ORCHESTRATION_SOURCE_HEADER: alice["agent"][ORCHESTRATION_SOURCE_HEADER],
        },
    )
    mismatched = _connection(
        multi_user_app, {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}
    )

    unverified_refusals = [
        (scope.refuse_factory_off_automation, (unverified, None, None)),
        (scope.refuse_factory_off_automation, (unverified, alice["unfiled"], None)),
        (scope.refuse_factory_off_automation, (unverified, None, own)),
        (scope.refuse_factory_off_create, (unverified, None, other)),
        (scope.refuse_factory_off_move, (unverified, alice["unfiled"], {"project_id": other})),
        (scope.refuse_factory_off_move, (unverified, alice["other_session"], {"project_id": own})),
        (
            scope.refuse_factory_off_move,
            (unverified, alice["other_session"], {"nest_source_id": alice["unfiled"]}),
        ),
    ]
    for call, args in unverified_refusals:
        refused = _refusal(call, *args)
        assert refused.code == ErrorCode.FORBIDDEN, (call, args)
        assert "could not be verified" in str(refused), (call, args)
    hidden = _refusal(
        scope.refuse_factory_off_automation, unverified, alice["other_session"], None
    )
    assert hidden.code == ErrorCode.NOT_FOUND
    # An unfiled create under no project is still the person's, as an unfiled agent's is.
    assert scope.refuse_factory_off_create(unverified, None, None) is None

    # The verified agent schedules into its own project, and the mismatched header gets no more.
    verified = _connection(multi_user_app, alice["agent"])
    assert scope.refuse_factory_off_automation(verified, None, own) is None
    other_project = _refusal(scope.refuse_factory_off_automation, mismatched, None, other)
    assert other_project.code == ErrorCode.FORBIDDEN
    assert "filed in" in str(other_project)


def _refusal(call: Any, *args: Any) -> OmnigentError:
    """The error *call* raises for *args*; the test fails if it doesn't raise."""
    with pytest.raises(OmnigentError) as raised:
        call(*args)
    return raised.value


def _filed_in(db_uri: str, session_id: str) -> str | None:
    return SqlAlchemyConversationStore(db_uri).get_conversation(session_id).project_id


def _clears_scope(response: httpx.Response) -> None:
    """The agent scope let the create through; the route may still answer for other reasons."""
    assert response.status_code not in (403, 404), response.text


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_an_agent_creates_a_session_only_in_its_own_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A filed agent can't create in another project; a person and an unfiled agent can."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)

    async def create(headers: dict[str, str], project_id: str) -> httpx.Response:
        return await client.post(
            "/v1/sessions", json={"agent_id": agent_id, "project_id": project_id}, headers=headers
        )

    refused = await create(filed, other)
    assert refused.status_code == 403, refused.text
    _clears_scope(await create(filed, own))
    for headers in (_as_user(ALICE), _unfiled_agent_headers(db_uri, ALICE)):
        _clears_scope(await create(headers, other))


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_an_agent_cannot_create_a_session_under_a_parent_in_another_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A child takes its parent's project, so a foreign parent is refused as a hidden session."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    foreign_parent = _session(db_uri, agent_id, project_id=other)
    own_parent = _session(db_uri, agent_id, project_id=own)

    async def create_child(parent_id: str) -> httpx.Response:
        return await client.post(
            "/v1/sessions",
            json={"agent_id": agent_id, "parent_session_id": parent_id},
            headers=filed,
        )

    hidden = await create_child(foreign_parent)
    assert hidden.status_code == 404, hidden.text
    _clears_scope(await create_child(own_parent))


async def test_with_factory_off_a_filed_agent_moves_a_session_only_within_its_own_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, False)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    source = filed[ORCHESTRATION_SOURCE_HEADER]

    async def move(session_id: str, body: dict[str, Any]) -> httpx.Response:
        return await client.patch(f"/v1/sessions/{session_id}", json=body, headers=filed)

    unfiled = _session(db_uri, agent_id)
    refused = await move(unfiled, {"project_id": other})
    assert refused.status_code == 403, refused.text
    assert _filed_in(db_uri, unfiled) is None
    moved = await move(unfiled, {"project_id": own})
    assert moved.status_code == 200, moved.text
    assert _filed_in(db_uri, unfiled) == own

    owned = _session(db_uri, agent_id, project_id=own)
    refused = await move(owned, {"project_id": other})
    assert refused.status_code == 403, refused.text
    assert _filed_in(db_uri, owned) == own
    # Unfiling its own session is not a move into another project, so it stays allowed.
    unfiled_by_agent = await move(owned, {"project_id": ""})
    assert unfiled_by_agent.status_code == 200, unfiled_by_agent.text
    assert _filed_in(db_uri, owned) is None

    # A session the agent started in another project can't be pulled into the agent's project.
    started = _session(
        db_uri, agent_id, project_id=other, labels={CREATED_BY_SESSION_LABEL_KEY: source}
    )
    refused = await move(started, {"project_id": own})
    assert refused.status_code == 403, refused.text
    assert _filed_in(db_uri, started) == other

    foreign = _session(db_uri, agent_id, project_id=other)
    hidden = await move(foreign, {"project_id": own})
    assert hidden.status_code == 404, hidden.text
    assert _filed_in(db_uri, foreign) == other


async def test_with_factory_on_a_filed_agent_still_cannot_move_a_session_into_any_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    unfiled = _session(db_uri, agent_id)

    for project_id in (own, other):
        refused = await client.patch(
            f"/v1/sessions/{unfiled}", json={"project_id": project_id}, headers=filed
        )
        assert refused.status_code == 403, (project_id, refused.text)
    assert _filed_in(db_uri, unfiled) is None


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_a_person_and_an_unfiled_agent_move_a_session_as_before(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A person may always file their session; an unfiled agent only with Factory off."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    other = await _project_id(client, "Other")

    person_session = _session(db_uri, agent_id)
    moved = await client.patch(
        f"/v1/sessions/{person_session}", json={"project_id": other}, headers=_as_user(ALICE)
    )
    assert moved.status_code == 200, moved.text
    assert _filed_in(db_uri, person_session) == other

    unfiled_session = _session(db_uri, agent_id)
    response = await client.patch(
        f"/v1/sessions/{unfiled_session}",
        json={"project_id": other},
        headers=_unfiled_agent_headers(db_uri, ALICE),
    )
    assert response.status_code == (403 if factory else 200), response.text


async def test_with_factory_off_a_filed_agent_nests_a_session_only_under_its_own_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """Nesting copies the nest source's project, so it is checked as a move."""
    _set_features(multi_user_app, "sibling_sessions")
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    own_session = _session(db_uri, agent_id, project_id=own)
    foreign = _session(db_uri, agent_id, project_id=other)
    unfiled = _session(db_uri, agent_id)

    async def nest(session_id: str, source_id: str) -> httpx.Response:
        return await client.patch(
            f"/v1/sessions/{session_id}", json={"nest_source_id": source_id}, headers=filed
        )

    hidden = await nest(unfiled, foreign)
    assert hidden.status_code == 404, hidden.text
    assert _filed_in(db_uri, unfiled) is None
    # A visible session in another project is refused as a nest source too.
    started = _session(
        db_uri,
        agent_id,
        project_id=other,
        labels={CREATED_BY_SESSION_LABEL_KEY: filed[ORCHESTRATION_SOURCE_HEADER]},
    )
    refused = await nest(unfiled, started)
    assert refused.status_code == 403, refused.text
    assert _filed_in(db_uri, unfiled) is None
    moved = await nest(unfiled, own_session)
    assert moved.status_code == 200, moved.text
    assert _filed_in(db_uri, unfiled) == own


async def test_with_factory_off_a_project_move_takes_its_family_only_within_the_agents_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move files every family member, so a member in another project refuses it."""
    _set_factory(multi_user_app, False)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    target = _session(db_uri, agent_id, project_id=own)
    store = SqlAlchemyConversationStore(db_uri)
    foreign_member = store.get_conversation(_session(db_uri, agent_id, project_id=other))
    family = [store.get_conversation(target), foreign_member]
    monkeypatch.setattr(
        SqlAlchemyConversationStore, "get_session_family", lambda self, session_id: family
    )

    refused = await client.patch(f"/v1/sessions/{target}", json={"project_id": own}, headers=filed)
    assert refused.status_code == 403, refused.text

    # An unfiled member comes along into the agent's project.
    family[1] = store.get_conversation(_session(db_uri, agent_id))
    allowed = await client.patch(f"/v1/sessions/{target}", json={"project_id": own}, headers=filed)
    assert allowed.status_code == 200, allowed.text


@pytest.mark.parametrize("depth", [1, 2], ids=["worker", "worker_of_worker"])
async def test_an_unfiled_session_a_filed_agent_started_keeps_that_agents_project_with_factory_off(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    depth: int,
) -> None:
    """A worker of a filed agent has no project of its own, but it still can't reach another one.

    An unrelated unfiled agent is unchanged.
    """
    _set_factory(multi_user_app, False)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    creator = _agent_headers(db_uri, own, ALICE)[ORCHESTRATION_SOURCE_HEADER]
    for _ in range(depth):
        creator = _session(db_uri, agent_id, labels={CREATED_BY_SESSION_LABEL_KEY: creator})
    worker = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, creator),
        ORCHESTRATION_SOURCE_HEADER: creator,
    }

    unfiled = _session(db_uri, agent_id)
    refused = await client.patch(
        f"/v1/sessions/{unfiled}", json={"project_id": other}, headers=worker
    )
    assert refused.status_code == 403, refused.text
    assert _filed_in(db_uri, unfiled) is None
    refused = await client.post(
        "/v1/sessions", json={"agent_id": agent_id, "project_id": other}, headers=worker
    )
    assert refused.status_code == 403, refused.text

    unrelated = _unfiled_agent_headers(db_uri, ALICE)
    moved = await client.patch(
        f"/v1/sessions/{unfiled}", json={"project_id": other}, headers=unrelated
    )
    assert moved.status_code == 200, moved.text
    assert _filed_in(db_uri, unfiled) == other
    _clears_scope(
        await client.post(
            "/v1/sessions", json={"agent_id": agent_id, "project_id": other}, headers=unrelated
        )
    )


async def test_a_filed_agent_cannot_pull_an_unfiled_session_of_another_project_into_its_own(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An unfiled session inherits the other project of the session that started it."""
    _set_factory(multi_user_app, False)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    started_elsewhere = _session(db_uri, agent_id, project_id=other)
    unfiled = _session(db_uri, agent_id, labels={CREATED_BY_SESSION_LABEL_KEY: started_elsewhere})

    # The session reads as another project's, so the agent sees it as missing.
    assert (await client.get(f"/v1/sessions/{unfiled}", headers=filed)).status_code == 404
    refused = await client.patch(
        f"/v1/sessions/{unfiled}", json={"project_id": own}, headers=filed
    )
    assert refused.status_code == 404, refused.text
    assert _filed_in(db_uri, unfiled) is None


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_an_agent_forks_only_within_its_own_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """A filed agent forks its project's sessions. Another project's session is a 404 when the
    agent can't see it, and a 403 when the agent started it. A person's fork is unchanged."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    source = filed[ORCHESTRATION_SOURCE_HEADER]
    own_session = _session(db_uri, agent_id, project_id=own)
    foreign = _session(db_uri, agent_id, project_id=other)
    started = _session(
        db_uri, agent_id, project_id=other, labels={CREATED_BY_SESSION_LABEL_KEY: source}
    )

    async def fork(session_id: str, headers: dict[str, str]) -> httpx.Response:
        return await client.post(f"/v1/sessions/{session_id}/fork", json={}, headers=headers)

    _clears_scope(await fork(own_session, filed))
    hidden = await fork(foreign, filed)
    assert hidden.status_code == 404, hidden.text
    refused = await fork(started, filed)
    assert refused.status_code == 403, refused.text
    _clears_scope(await fork(started, _as_user(ALICE)))


async def test_with_factory_off_forks_outside_any_project_are_unaffected(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    """An unfiled session is no project's, and an unfiled agent is held to no project."""
    _set_factory(multi_user_app, False)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    unfiled = _session(db_uri, agent_id)
    _clears_scope(await client.post(f"/v1/sessions/{unfiled}/fork", json={}, headers=filed))

    foreign = _session(db_uri, agent_id, project_id=other)
    unrelated = _unfiled_agent_headers(db_uri, ALICE)
    _clears_scope(await client.post(f"/v1/sessions/{foreign}/fork", json={}, headers=unrelated))


@pytest.mark.parametrize("factory", [True, False], ids=["factory_on", "factory_off"])
async def test_a_fork_of_a_worker_counts_as_the_project_of_the_session_that_created_it(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory: bool,
) -> None:
    """An unfiled worker takes its creator's project, so a worker of another project's session
    is refused even when the agent reaches it through a session it started."""
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    source = filed[ORCHESTRATION_SOURCE_HEADER]
    started = _session(db_uri, agent_id, labels={CREATED_BY_SESSION_LABEL_KEY: source})
    other_creator = _session(db_uri, agent_id, project_id=other)
    worker = _session(
        db_uri,
        agent_id,
        parent_conversation_id=started,
        labels={CREATED_BY_SESSION_LABEL_KEY: other_creator},
    )

    refused = await client.post(f"/v1/sessions/{worker}/fork", json={}, headers=filed)
    assert refused.status_code == 403, refused.text


@pytest.mark.parametrize("command", ["rewind", "clear"])
async def test_a_filed_agent_rewinds_and_clears_only_within_its_own_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
) -> None:
    """A rewind or clear forks its source, so a filed agent runs one only in its own project.

    Another project's session is a 404 when the agent can't see it and a 403 when it started
    it, and a refused command leaves the runner untouched. The agent's own session and a
    person's are unchanged.
    """
    _set_factory(multi_user_app, False)
    resolve_harness_as(monkeypatch, "claude-sdk")
    client = multi_user_client
    store = SqlAlchemyConversationStore(db_uri)
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    filed = _agent_headers(db_uri, own, ALICE)
    source = filed[ORCHESTRATION_SOURCE_HEADER]

    async def command_on(session_id: str, headers: dict[str, str]) -> httpx.Response:
        if command == "clear":
            body = {"type": "clear", "data": {}}
            return await client.post(
                f"/v1/sessions/{session_id}/events", json=body, headers=headers
            )
        # The third item is the second turn's prompt, which a rewind keeps the history before.
        prompt = store.list_items(session_id).data[2].id
        return await client.post(
            f"/v1/sessions/{session_id}/rewind", json={"item_id": prompt}, headers=headers
        )

    async with install_live_runner(multi_user_app, monkeypatch) as runner:
        own_session = await create_placed_session(client, store, user=ALICE, host=False)
        store.set_conversation_project(own_session, own)
        started = await create_placed_session(client, store, user=ALICE, host=False)
        store.set_conversation_project(started, other)
        store.set_labels(started, {CREATED_BY_SESSION_LABEL_KEY: source}, server_owned=True)
        hidden = await create_placed_session(client, store, user=ALICE, host=False)
        store.set_conversation_project(hidden, other)

        before = list(runner.posts)
        refused = await command_on(started, filed)
        assert refused.status_code == 403, refused.text
        assert "filed in" in refused.text
        assert (await command_on(hidden, filed)).status_code == 404
        assert runner.posts == before

        # A clear answers 202 once queued; a rewind answers with the new session.
        accepted = 202 if command == "clear" else 200
        allowed = await command_on(own_session, filed)
        assert allowed.status_code == accepted, allowed.text
        person = await command_on(started, _as_user(ALICE))
        assert person.status_code == accepted, person.text


def test_only_the_routes_agents_use_across_projects_on_purpose_skip_the_project_scope(
    multi_user_app: FastAPI,
) -> None:
    """Intake, Lead messages and board reads keep their own rules; nothing else is exempt."""
    from fastapi.routing import APIRoute
    from starlette.requests import HTTPConnection

    from omnigent.server.agent_session_scope import _cross_project_by_design

    exempt: set[tuple[str, str]] = set()
    for route in multi_user_app.routes:
        if not isinstance(route, APIRoute) or "/projects/{project_id}" not in route.path:
            continue
        for method in route.methods:
            connection = HTTPConnection({"type": "http", "method": method, "route": route})
            if _cross_project_by_design(connection):
                exempt.add((method, route.path.partition("/projects/{project_id}")[2]))
    reads = {item for item in exempt if item[1].startswith("/board-reads")}
    assert exempt - reads == {("POST", "/tickets/intake"), ("POST", "/lead-messages")}
    assert reads and all(method == "GET" for method, _ in reads)


def test_every_project_route_carries_the_agent_scope(multi_user_app: FastAPI) -> None:
    """Project routes on any router get the scope dependency, like session routes."""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    named = [
        route
        for route in multi_user_app.routes
        if isinstance(route, (APIRoute, APIWebSocketRoute))
        and "/projects/{project_id}" in route.path
    ]
    assert len(named) > 50
    unscoped = [
        route.path
        for route in named
        if not any(
            getattr(dependency.call, "__name__", "") == "refuse_other_project_session"
            for dependency in getattr(getattr(route, "dependant", None), "dependencies", [])
        )
    ]
    assert unscoped == []


def test_every_named_session_route_carries_the_agent_scope(multi_user_app):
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
