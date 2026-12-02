"""While Factory is on, an agent can't reach sessions in another project.

With the ``factory`` flag off, an agent can reach every session its person can, exactly
as before, and the scope runs no queries.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI, Request
from starlette.responses import JSONResponse

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server import agent_session_scope
from omnigent.server.agent_session_scope import AgentSessionScope, AgentSource
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.routes._agent_origin import MAX_RUNNER_SESSIONS, AgentOrigin
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import build_agent_bundle, create_test_agent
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
        # A worker in the other project remains readable, but cannot be changed.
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
    token_only = _token_only(alice["agent"])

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


async def test_token_only_runner_can_load_hosted_history_and_mcp_across_projects(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Hosted sessions stay reachable; other sessions retain the intersection rule."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    # Alice's runner also hosts her session in the other project.
    _bind_runner(db_uri, alice["other_session"])
    token_only = _token_only(alice["agent"])

    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    for hosted in (source, alice["other_session"]):
        response = await client.get(f"/v1/sessions/{hosted}/items", headers=token_only)
        assert response.status_code == 200, response.text
        for method in ("initialize", "tools/list"):
            response = await client.post(
                f"/v1/sessions/{hosted}/mcp",
                headers=token_only,
                json={"jsonrpc": "2.0", "id": 1, "method": method},
            )
            assert response.status_code == 200, response.text
    agent_id = SqlAlchemyConversationStore(db_uri).get_conversation(source).agent_id
    third = _session(db_uri, agent_id, project_id=await _project_id(client, "Third"))
    filed = {alice["own_session"], alice["other_child"], third}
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
    hosted = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    assert (
        await client.get(f"/v1/sessions/{hosted}/items", headers=token_only)
    ).status_code == 200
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


def test_with_factory_on_the_scope_keeps_the_resolvers_fail_closed_empty_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty verified origin reaches only sessions with resolved, unfiled ancestry."""
    from starlette.requests import HTTPConnection

    app = FastAPI()
    _set_factory(app, True)
    connection = HTTPConnection(
        {
            "type": "http",
            "app": app,
            "headers": [(ORCHESTRATION_SOURCE_HEADER.lower().encode(), b"unverified")],
        }
    )
    store = Mock()
    policy = AgentSessionScope(store, permission_store=None, auth_provider=None)
    monkeypatch.setattr(
        agent_session_scope, "resolve_agent_origin", lambda *_a, **_k: AgentOrigin(is_agent=True)
    )
    source = policy.source(connection)
    assert source == AgentSource(())
    for project in ("own", "other"):
        target = SimpleNamespace(
            id="target",
            project_id=project,
            parent_conversation_id=None,
            labels={CREATED_BY_SESSION_LABEL_KEY: "source"},
        )
        assert policy.hidden(target, source)
    target.project_id = None
    assert not policy.hidden(target, source)
    store.get_conversation.assert_not_called()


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
    token_only = _token_only(alice["agent"])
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


@pytest.mark.parametrize("event_type", ["interrupt", "message"])
@pytest.mark.parametrize("batch", [False, True])
async def test_hidden_events_are_denied_before_any_side_effect(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    batch: bool,
) -> None:
    from omnigent.server.routes.sessions import routes_events

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a denied event reached the handler")

    monkeypatch.setattr(routes_events, "_dispatch_session_event_to_runner", unexpected)
    monkeypatch.setattr(routes_events, "_publish_interrupted", unexpected)
    monkeypatch.setattr(routes_events, "require_orchestration_source", unexpected)
    event = {"type": event_type, "data": {"role": "user", "content": []}}
    body = [{"type": "session_message", "data": {"message": "hello"}}, event] if batch else event
    response = await multi_user_client.post(
        f"/v1/sessions/{alice['other_session']}/events",
        headers=alice["agent"],
        json=body,
    )
    assert response.status_code == 404, response.text


async def test_terminal_transfer_checks_target_before_forwarding_or_writing(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes.sessions import routes_resources

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a denied transfer forwarded or changed state")

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", unexpected)
    monkeypatch.setattr(SqlAlchemyConversationStore, "set_host_id", unexpected)
    monkeypatch.setattr(routes_resources, "_publish_and_persist_resource_event", unexpected)
    response = await multi_user_client.post(
        f"/v1/sessions/{alice['own_session']}/resources/terminals/terminal/transfer",
        headers=alice["agent"],
        json={"target_session_id": alice["other_session"]},
    )
    assert response.status_code == 404, response.text


async def test_truncated_target_ancestry_is_denied(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(alice["other_session"]).agent_id
    leaf = alice["other_session"]
    for _ in range(agent_session_scope._MAX_LINEAGE):
        leaf = _session(db_uri, agent_id, parent_conversation_id=leaf)
    response = await multi_user_client.get(f"/v1/sessions/{leaf}", headers=alice["agent"])
    assert response.status_code == 404, response.text
    assert leaf not in _listed(await multi_user_client.get(_LIST, headers=alice["agent"]))


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize(
    "target", ["other_session", "unfiled", "own_session", "own_child", "started"]
)
@pytest.mark.parametrize("event_type", ["session_message", "message"])
async def test_filed_agents_can_only_change_sessions_in_their_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
    target: str,
    event_type: str,
) -> None:
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    alice["own_child"] = _session(
        db_uri, store.get_conversation(source).agent_id, parent_conversation_id=source
    )
    captured = _stub_late_runner_bind(monkeypatch)
    data = (
        {"message": "Please help"}
        if event_type == "session_message"
        else {
            "role": "user",
            "content": [{"type": "input_text", "text": "Please help"}],
        }
    )
    event = {"type": event_type, "data": data}
    response = await multi_user_client.post(
        f"/v1/sessions/{alice[target]}/events",
        headers=alice["agent"],
        json=[event] if batch else event,
    )
    expected = (
        404 if target == "other_session" else 403 if target in {"unfiled", "started"} else 202
    )
    assert response.status_code == expected, response.text
    if expected >= 400:
        assert not captured.get("posts")
    else:
        assert captured.get("posts")


async def test_hosted_session_exception_follows_the_current_runner_binding(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    from omnigent.runner.identity import token_bound_runner_id

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["other_session"]
    _bind_runner(db_uri, target)
    path = f"/v1/sessions/{target}/items"
    headers = _token_only(alice["agent"])
    assert (await multi_user_client.get(path, headers=headers)).status_code == 200
    store = SqlAlchemyConversationStore(db_uri)
    store.replace_runner_id(target, token_bound_runner_id("replacement-runner"))
    assert (await multi_user_client.get(path, headers=headers)).status_code == 404


@pytest.mark.parametrize("caller", ["named", "token_only"])
@pytest.mark.parametrize("change", ["unfile_self", "move_other", "file_unfiled"])
async def test_agents_cannot_change_session_projects(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    change: str,
    caller: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    own_project = store.get_conversation(alice["own_session"]).project_id
    other_project = store.get_conversation(alice["other_session"]).project_id
    target, project = {
        "unfile_self": (alice["agent"][ORCHESTRATION_SOURCE_HEADER], ""),
        "move_other": (alice["own_session"], other_project),
        "file_unfiled": (alice["unfiled"], own_project),
    }[change]
    before = store.get_conversation(target).project_id
    headers = alice["agent"] if caller == "named" else _token_only(alice["agent"])
    response = await multi_user_client.patch(
        f"/v1/sessions/{target}",
        headers=headers,
        json={"project_id": project},
    )
    assert response.status_code == 403, response.text
    assert store.get_conversation(target).project_id == before


@pytest.mark.parametrize("factory_on,agent_caller", [(False, True), (True, False)])
async def test_project_edits_keep_person_and_factory_off_behavior(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    factory_on: bool,
    agent_caller: bool,
) -> None:
    _set_factory(multi_user_app, factory_on)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    response = await multi_user_client.patch(
        f"/v1/sessions/{source}",
        headers=alice["agent"] if agent_caller else _as_user(ALICE),
        json={"project_id": ""},
    )
    assert response.status_code == 200, response.text
    assert SqlAlchemyConversationStore(db_uri).get_conversation(source).project_id is None


async def test_agents_can_still_edit_titles_and_pins(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    from omnigent.stores.conversation_store import PINNED_LABEL_KEY

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    for update in ({"title": "Updated title"}, {"labels": {PINNED_LABEL_KEY: "1"}}):
        response = await multi_user_client.patch(
            f"/v1/sessions/{source}",
            headers=alice["agent"],
            json=update,
        )
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("project", [None, "", "other", "own", "omitted", "unfiled_sibling"])
@pytest.mark.parametrize("caller", ["named", "token_only"])
async def test_independent_agent_creates_keep_the_source_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    project: str | None,
    caller: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from uuid import uuid4

    from omnigent.stores.host_store import HostStore
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
    from tests.server.integration.test_sessions_permissions import _register_online_host

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    host_id = uuid4().hex
    multi_user_app.state.host_store = HostStore(db_uri)
    _register_online_host(multi_user_app, host_id, ALICE)
    store.set_host_id(source.id, host_id, workspace="/tmp")
    _stub_late_runner_bind(monkeypatch)
    monkeypatch.setattr(
        multi_user_app.state.host_registry, "send_text", _answer_workspace_and_launch
    )
    body = {"agent_id": source.agent_id}
    if project == "unfiled_sibling":
        body["sibling_source_id"] = alice["unfiled"]
    elif project != "omitted":
        body["project_id"] = (
            store.get_conversation(alice["other_session"]).project_id
            if project == "other"
            else source.project_id
            if project == "own"
            else project
        )
    before = {conv.id for conv in store.list_conversations().data}
    headers = alice["agent"] if caller == "named" else _token_only(alice["agent"])
    response = await multi_user_client.post("/v1/sessions", headers=headers, json=body)
    if project in {"own", "omitted"}:
        assert response.status_code == 201, response.text
        assert store.get_conversation(response.json()["id"]).project_id == source.project_id
    else:
        assert response.status_code == 403, response.text
        assert {conv.id for conv in store.list_conversations().data} == before


async def test_agents_cannot_change_project_by_nesting_into_an_unfiled_session(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    multi_user_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,sibling_sessions"}
    )
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    before = store.get_conversation(source).project_id
    response = await multi_user_client.patch(
        f"/v1/sessions/{source}",
        headers=alice["agent"],
        json={"nest_source_id": alice["unfiled"]},
    )
    assert response.status_code == 403, response.text
    assert store.get_conversation(source).project_id == before


@pytest.mark.parametrize("cursor", ["after", "before"])
async def test_session_list_cursors_cannot_name_hidden_sessions(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    cursor: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    response = await multi_user_client.get(
        "/v1/sessions",
        headers=alice["agent"],
        params={cursor: alice["other_session"]},
    )
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("batch", [False, True])
async def test_superseded_event_checks_its_target_before_any_batch_side_effect(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    batch: bool,
) -> None:
    from omnigent.server.routes.sessions import routes_events

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a hidden redirect caused an event side effect")

    monkeypatch.setattr(routes_events, "_publish_session_superseded", unexpected)
    monkeypatch.setattr(routes_events, "_persist_external_session_title", unexpected)
    event = {
        "type": "external_session_superseded",
        "data": {"target_conversation_id": alice["other_session"]},
    }
    body = (
        [{"type": "external_session_title", "data": {"title": "Changed"}}, event]
        if batch
        else event
    )
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    response = await multi_user_client.post(
        f"/v1/sessions/{source}/events",
        headers=alice["agent"],
        json=body,
    )
    assert response.status_code == 404, response.text


async def _mount_scope_host_routes(app: FastAPI, db_uri: str) -> str:
    from uuid import uuid4

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.hosts import create_hosts_router
    from omnigent.server.routes.skills import create_skills_router
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.host_store import HostStore
    from tests.server.integration.test_sessions_permissions import _register_online_host

    hosts = HostStore(db_uri)
    app.state.host_store = hosts
    auth = UnifiedAuthProvider(source="header", local_single_user=False)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    app.include_router(
        create_hosts_router(
            app.state.host_registry,
            hosts,
            conversations,
            auth_provider=auth,
            permission_store=permissions,
        ),
        prefix="/v1",
    )
    app.include_router(
        create_skills_router(
            app.state.host_registry,
            hosts,
            conversations,
            auth_provider=auth,
            permission_store=permissions,
            agent_store=SqlAlchemyAgentStore(db_uri),
        ),
        prefix="/v1",
    )
    host_id = uuid4().hex
    _register_online_host(app, host_id, ALICE)
    return host_id


async def test_host_launch_checks_body_session_before_binding(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    host_id = await _mount_scope_host_routes(multi_user_app, db_uri)

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a hidden session received a runner binding")

    monkeypatch.setattr(SqlAlchemyConversationStore, "set_runner_id", unexpected)
    response = await multi_user_client.post(
        f"/v1/hosts/{host_id}/runners",
        headers=alice["agent"],
        json={"session_id": alice["other_session"], "workspace": "/work"},
    )
    assert response.status_code == 404, response.text
    target = SqlAlchemyConversationStore(db_uri).get_conversation(alice["other_session"])
    assert target.runner_id is None and target.host_id is None


async def test_forced_import_checks_existing_session_before_replacement(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from tests.server.routes.test_imports import _seed_claude_agent

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    if SqlAlchemyAgentStore(db_uri).get(builtin_agent_id("claude-native-ui")) is None:
        _seed_claude_agent(db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_external_session_id(alice["other_session"], "hidden-existing-import")

    async def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a hidden session was deleted by import")

    monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", unexpected)
    response = await multi_user_client.post(
        "/v1/imports",
        headers=alice["agent"],
        json={
            "source": "claude",
            "external_session_id": "hidden-existing-import",
            "force": True,
            "items": [
                {
                    "type": "message",
                    "response_id": "turn",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "Imported"}],
                    },
                }
            ],
        },
    )
    assert response.status_code == 404, response.text
    assert store.get_conversation(alice["other_session"]) is not None


@pytest.mark.parametrize("kind", ["json", "bundle"])
@pytest.mark.parametrize("project", ["other", "null", "omitted", "same"])
async def test_agent_children_inherit_the_parent_project_before_runner_inheritance(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    kind: str,
    project: str,
) -> None:
    import json

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    body = {"parent_session_id": parent.id}
    if project != "omitted":
        body["project_id"] = {
            "other": store.get_conversation(alice["other_session"]).project_id,
            "null": None,
            "same": parent.project_id,
        }[project]
    before = {conv.id for conv in store.list_conversations().data}
    headers = _token_only(alice["agent"])
    if kind == "json":
        response = await multi_user_client.post(
            "/v1/sessions",
            headers=headers,
            json={**body, "agent_id": parent.agent_id},
        )
    else:
        response = await multi_user_client.post(
            "/v1/sessions",
            headers=headers,
            data={"metadata": json.dumps(body)},
            files={
                "bundle": ("agent.tar.gz", build_agent_bundle("scope-child"), "application/gzip")
            },
        )
    if project in {"other", "null"}:
        assert response.status_code == 403, response.text
        assert {conv.id for conv in store.list_conversations().data} == before
    else:
        assert response.status_code == 201, response.text
        created = response.json()
        child = store.get_conversation(created["id"] if kind == "json" else created["session_id"])
        assert child.project_id == parent.project_id
        assert child.parent_conversation_id == parent.id
        assert child.runner_id == parent.runner_id


@pytest.mark.parametrize("caller", ["named", "token_only"])
async def test_agents_cannot_widen_their_hosted_set_by_changing_runner_id(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    caller: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    runner = store.get_conversation(source).runner_id
    headers = alice["agent"] if caller == "named" else _token_only(alice["agent"])
    response = await multi_user_client.patch(
        f"/v1/sessions/{alice['started']}",
        headers=headers,
        json={"runner_id": runner},
    )
    assert response.status_code == 403, response.text
    assert store.get_conversation(alice["started"]).runner_id is None


async def test_skills_query_session_is_scoped_before_discovery(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    await _mount_scope_host_routes(multi_user_app, db_uri)
    response = await multi_user_client.get(
        "/v1/skills",
        headers=alice["agent"],
        params={"session_id": alice["other_session"]},
    )
    assert response.status_code == 404, response.text


@pytest.mark.parametrize("caller", ["person", "factory_off", "unfiled_source"])
async def test_input_scope_keeps_person_factory_off_and_unfiled_source_behavior(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
) -> None:
    from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind

    _set_factory(multi_user_app, caller != "factory_off")
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    captured = _stub_late_runner_bind(monkeypatch)
    headers = alice["agent"]
    if caller == "person":
        headers = _as_user(ALICE)
    elif caller == "unfiled_source":
        _bind_runner(db_uri, alice["unfiled"])
        headers = {**headers, ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}
    response = await multi_user_client.post(
        f"/v1/sessions/{alice['other_session']}/events",
        headers=headers,
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
        },
    )
    assert response.status_code == 202, response.text
    assert captured.get("posts")


@pytest.mark.parametrize("target", ["other_session", "unfiled", "own_session", "other_project"])
async def test_scheduled_run_checks_its_stored_input_target_before_dispatch(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    target: str,
) -> None:
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.server.routes.scheduled_tasks import create_scheduled_tasks_router
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    source = conversations.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    multi_user_app.include_router(
        create_scheduled_tasks_router(
            tasks,
            agent_store=SqlAlchemyAgentStore(db_uri),
            conversation_store=conversations,
            permission_store=SqlAlchemyPermissionStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        ),
        prefix="/v1",
    )
    run_now = AsyncMock(return_value=True)
    multi_user_app.state.scheduled_task_run_now = run_now
    multi_user_app.state.scheduled_task_dispatch_enabled = False
    task = tasks.create(
        uuid4().hex,
        "Scoped task",
        "Please help",
        "FREQ=DAILY",
        ALICE,
        source.agent_id,
        "UTC",
        session_mode="new" if target == "other_project" else "continue",
        session_id=None if target == "other_project" else alice[target],
        project_id=conversations.get_conversation(alice["other_session"]).project_id
        if target == "other_project"
        else None,
    )
    response = await multi_user_client.post(
        f"/v1/scheduled-tasks/{task.id}/run", headers=alice["agent"]
    )
    expected = 202 if target == "own_session" else 404 if target == "other_session" else 403
    assert response.status_code == expected, response.text
    if expected == 202:
        run_now.assert_awaited_once()
    else:
        run_now.assert_not_awaited()


@pytest.mark.parametrize("moved_target", [False, True])
async def test_side_chat_cannot_wake_or_bind_across_the_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    moved_target: bool,
) -> None:
    from unittest.mock import AsyncMock

    from starlette.requests import Request

    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.routes._sessions import orchestration
    from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, SIDE_CHAT_SOURCE_LABEL_KEY

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    side = _session(
        db_uri,
        source.agent_id,
        project_id=store.get_conversation(alice["other_session"]).project_id
        if moved_target
        else source.project_id,
        labels={
            SIDE_CHAT_LABEL_KEY: "1",
            SIDE_CHAT_SOURCE_LABEL_KEY: source.id if moved_target else alice["other_session"],
            CREATED_BY_SESSION_LABEL_KEY: source.id,
        },
    )
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "client": ("127.0.0.1", 1),
            "headers": [
                (key.lower().encode(), value.encode()) for key, value in alice["agent"].items()
            ],
        }
    )
    ensure = AsyncMock(side_effect=AssertionError("a hidden source was woken"))
    monkeypatch.setattr(orchestration, "ensure_runner_connected", ensure)
    with pytest.raises(OmnigentError) as refused:
        await orchestration._recover_side_chat_runner_via_source(
            store.get_conversation(side),
            app_state=multi_user_app.state,
            conversation_store=store,
            runner_router=None,
            user_id=ALICE,
            permission_store=SqlAlchemyPermissionStore(db_uri),
            request=request,
        )
    assert refused.value.code == (ErrorCode.FORBIDDEN if moved_target else ErrorCode.NOT_FOUND)
    ensure.assert_not_awaited()
    assert store.get_conversation(side).runner_id is None


async def test_interactive_terminal_input_cannot_reach_an_unfiled_session(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    with pytest.raises(WebSocketDisconnect) as refused:
        with TestClient(multi_user_app).websocket_connect(
            f"/v1/sessions/{alice['unfiled']}/resources/terminals/terminal/attach",
            headers=alice["agent"],
        ):
            raise AssertionError("an input socket was accepted")
    assert refused.value.code == 1008


@pytest.mark.parametrize(
    "caller", ["named", "token_only", "unverified", "person", "factory_off", "unfiled_source"]
)
async def test_project_summaries_do_not_read_hidden_session_labels(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    caller: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.stores.conversation_store import PROJECT_LABEL_KEY

    _set_factory(multi_user_app, caller != "factory_off")
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(alice["other_session"], {PROJECT_LABEL_KEY: "Hidden legacy"})
    headers = alice["agent"]
    restricted = caller in {"named", "token_only", "unverified"}
    if caller == "person":
        headers = _as_user(ALICE)
    elif caller == "token_only":
        headers = _token_only(headers)
    elif caller == "unfiled_source":
        _bind_runner(db_uri, alice["unfiled"])
        headers = {**headers, ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}
    elif caller == "unverified":
        headers = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "not-bound"}
    if restricted:

        def unexpected(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("a restricted caller read labels from hidden sessions")

        monkeypatch.setattr(SqlAlchemyConversationStore, "list_projects", unexpected)
    response = await multi_user_client.get("/v1/sessions/projects", headers=headers)
    assert response.status_code == 200, response.text
    names = {project["name"] for project in response.json()}
    expected = (
        set()
        if caller == "unverified"
        else {"Own"}
        if restricted
        else {"Own", "Other", "Hidden legacy"}
    )
    assert names == expected


@pytest.mark.parametrize(
    "event_type",
    [
        "external_conversation_item",
        "external_elicitation_resolved",
        "external_btw_dismiss",
        "subagent.status",
    ],
)
@pytest.mark.parametrize(
    "caller",
    ["unrelated", "foreign_runner", "hosted_token", "hosted_named", "hosted_unfiled", "source"],
)
@pytest.mark.parametrize("batch", [False, True])
async def test_runner_reports_require_hosting_authority_or_input_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    event_type: str,
    caller: str,
    batch: bool,
) -> None:
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from omnigent.runner.identity import token_bound_runner_id
    from omnigent.server._elicitation_registry import _harness_pre_resolved_elicitations
    from omnigent.server.routes.sessions import routes_events

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    target = (
        source
        if caller == "source"
        else alice["other_session"]
        if caller in {"hosted_token", "hosted_named"}
        else alice["unfiled"]
    )
    if caller.startswith("hosted_"):
        _bind_runner(db_uri, target)
    elif caller == "foreign_runner":
        store.set_runner_id(target, token_bound_runner_id("another-runners-token"))
    headers = (
        _token_only(alice["agent"])
        if caller in {"hosted_token", "hosted_unfiled"}
        else alice["agent"]
    )
    forward = AsyncMock()
    monkeypatch.setattr(routes_events, "_forward_session_change_to_runner", forward)
    elicitation_id = uuid4().hex
    event = {
        "type": event_type,
        "data": {
            "external_conversation_item": {
                "item_type": "message",
                "item_data": {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "A native user message"},
                    ],
                },
                "response_id": "reported-turn",
            },
            "external_elicitation_resolved": {"elicitation_id": elicitation_id},
            "external_btw_dismiss": {},
            "subagent.status": {"idle": True},
        }[event_type],
    }
    try:
        response = await multi_user_client.post(
            f"/v1/sessions/{target}/events",
            headers=headers,
            json=[event] if batch else event,
        )
        allowed = caller not in {"unrelated", "foreign_runner", "hosted_named"}
        assert response.status_code == (
            202 if allowed else 404 if caller == "hosted_named" else 403
        ), response.text
        items = store.list_items(target).data
        assert len(items) == int(allowed and event_type == "external_conversation_item")
        if items:
            assert items[0].data.role == "user"
        resolved = _harness_pre_resolved_elicitations.get(elicitation_id)
        if allowed and event_type == "external_elicitation_resolved":
            assert resolved is not None and resolved.session_id == target
        else:
            assert resolved is None
        if allowed and event_type == "external_btw_dismiss":
            forward.assert_awaited_once()
            assert forward.await_args.args[0] == target
            assert forward.await_args.args[2] == {"type": "btw_dismiss"}
        else:
            forward.assert_not_awaited()
    finally:
        _harness_pre_resolved_elicitations.pop(elicitation_id, None)


@pytest.mark.parametrize("event_type", ["external_unlisted_report", "subagent_status", "message"])
async def test_undeclared_reports_do_not_get_the_hosted_exception(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    event_type: str,
) -> None:
    from starlette.requests import Request

    from omnigent.errors import ErrorCode, OmnigentError

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    _bind_runner(db_uri, alice["other_session"])
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "client": ("127.0.0.1", 1),
            "headers": [
                (key.lower().encode(), value.encode()) for key, value in alice["agent"].items()
            ],
        }
    )
    with pytest.raises(OmnigentError) as refused:
        multi_user_app.state.agent_session_scope.require_events(
            request, alice["other_session"], (event_type,)
        )
    assert refused.value.code == ErrorCode.NOT_FOUND


async def test_a_hosted_report_cannot_authorize_other_input_in_the_batch(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["other_session"]
    _bind_runner(db_uri, target)
    response = await multi_user_client.post(
        f"/v1/sessions/{target}/events",
        headers=alice["agent"],
        json=[
            {
                "type": "external_conversation_item",
                "data": {
                    "item_type": "message",
                    "item_data": {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": "The report must not be saved"},
                        ],
                    },
                    "response_id": "reported-turn",
                },
            },
            {"type": "session_message", "data": {"message": "Cross-project input"}},
        ],
    )
    assert response.status_code == 404, response.text
    assert SqlAlchemyConversationStore(db_uri).list_items(target).data == []


@pytest.mark.parametrize("operation", ["title", "mode", "runner_launch", "force_import", "child"])
@pytest.mark.parametrize("caller", ["agent", "person", "factory_off"])
async def test_changes_to_unfiled_sessions_require_the_callers_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    caller: str,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.db.utils import builtin_agent_id
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_WRAPPER_LABEL_KEY,
        _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE,
    )
    from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.routes.test_imports import _seed_claude_agent

    _set_factory(multi_user_app, caller != "factory_off")
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["unfiled"]
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(target).agent_id
    headers = _as_user(ALICE) if caller == "person" else _token_only(alice["agent"])
    before = {conv.id for conv in store.list_conversations().data}
    forward = AsyncMock(return_value=_RunnerForwardResult(200, '{"permission_mode":"plan"}'))
    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)
    if operation == "title":
        response = await multi_user_client.patch(
            f"/v1/sessions/{target}", headers=headers, json={"title": "Changed"}
        )
    elif operation == "mode":
        store.set_labels(
            target, {_CLAUDE_NATIVE_WRAPPER_LABEL_KEY: _CLAUDE_NATIVE_WRAPPER_LABEL_VALUE}
        )
        response = await multi_user_client.patch(
            f"/v1/sessions/{target}", headers=headers, json={"permission_mode": "plan"}
        )
    elif operation == "runner_launch":
        host_id = await _mount_scope_host_routes(multi_user_app, db_uri)
        monkeypatch.setattr(
            multi_user_app.state.host_registry, "send_text", _answer_workspace_and_launch
        )
        response = await multi_user_client.post(
            f"/v1/hosts/{host_id}/runners",
            headers=headers,
            json={"session_id": target, "workspace": "/work"},
        )
    elif operation == "force_import":
        if SqlAlchemyAgentStore(db_uri).get(builtin_agent_id("claude-native-ui")) is None:
            _seed_claude_agent(db_uri)
        store.set_external_session_id(target, "unfiled-import")
        response = await multi_user_client.post(
            "/v1/imports",
            headers=headers,
            json={
                "source": "claude",
                "external_session_id": "unfiled-import",
                "force": True,
                "items": [
                    {
                        "type": "message",
                        "response_id": "turn",
                        "data": {
                            "role": "user",
                            "content": [{"type": "input_text", "text": "Imported"}],
                        },
                    }
                ],
            },
        )
    else:
        response = await multi_user_client.post(
            "/v1/sessions",
            headers=headers,
            json={"agent_id": agent_id, "parent_session_id": target},
        )
    if caller == "agent":
        assert response.status_code == 403, response.text
        assert store.get_conversation(target) is not None
        assert {conv.id for conv in store.list_conversations().data} == before
        assert store.get_conversation(target).title is None
        assert store.get_conversation(target).runner_id is None
        forward.assert_not_awaited()
    else:
        assert response.status_code == (201 if operation in {"force_import", "child"} else 200), (
            response.text
        )
        if operation == "title":
            assert store.get_conversation(target).title == "Changed"
        elif operation == "runner_launch":
            assert store.get_conversation(target).runner_id is not None
        elif operation == "force_import":
            assert store.get_conversation(target) is None
        elif operation == "child":
            assert store.get_conversation(response.json()["id"]).parent_conversation_id == target


@pytest.mark.parametrize("kind", ["json", "bundle"])
@pytest.mark.parametrize("parent", ["unfiled", "other_session", "started"])
async def test_a_filed_agent_cannot_create_under_a_parent_outside_its_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    kind: str,
    parent: str,
) -> None:
    import json

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = store.get_conversation(alice["own_session"]).agent_id
    before = {conv.id for conv in store.list_conversations().data}
    headers = _token_only(alice["agent"])
    body = {"parent_session_id": alice[parent]}
    if kind == "json":
        response = await multi_user_client.post(
            "/v1/sessions", headers=headers, json={**body, "agent_id": agent_id}
        )
    else:
        response = await multi_user_client.post(
            "/v1/sessions",
            headers=headers,
            data={"metadata": json.dumps(body)},
            files={"bundle": ("agent.tar.gz", build_agent_bundle("child"), "application/gzip")},
        )
    assert response.status_code == (404 if parent == "other_session" else 403), response.text
    assert {conv.id for conv in store.list_conversations().data} == before


@pytest.mark.parametrize("method", ["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"])
@pytest.mark.parametrize("target", ["unfiled", "started"])
async def test_new_session_routes_default_to_change_scope_except_get_and_head(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    method: str,
    target: str,
) -> None:

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    changed = []

    @multi_user_app.api_route(
        "/v1/sessions/{session_id}/future-operation",
        methods=["GET", "HEAD", "POST", "PATCH", "PUT", "DELETE"],
    )
    async def future_operation(request: Request, session_id: str) -> dict[str, str]:
        if request.method not in {"GET", "HEAD"}:
            changed.append(session_id)
        return {"id": session_id}

    response = await multi_user_client.request(
        method, f"/v1/sessions/{alice[target]}/future-operation", headers=alice["agent"]
    )
    assert response.status_code == (200 if method in {"GET", "HEAD"} else 403), response.text
    assert changed == []


@pytest.mark.parametrize("method", ["initialize", "tools/list", "tools/call"])
async def test_every_mcp_method_requires_an_own_session(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    method: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    response = await multi_user_client.post(
        f"/v1/sessions/{alice['unfiled']}/mcp",
        headers=alice["agent"],
        json={"jsonrpc": "2.0", "id": 1, "method": method},
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    "method,allowed", [("ReadFile", True), ("SearchText", True), ("UnlistedMethod", False)]
)
async def test_workspace_post_reads_use_the_declared_read_only_method_set(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    method: str,
    allowed: bool,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["unfiled"]
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "client": ("127.0.0.1", 1),
            "method": "POST",
            "scheme": "http",
            "server": ("test", 80),
            "query_string": b"",
            "path": f"/v1/sessions/{target}/workspace/example/{method}",
            "path_params": {"session_id": target, "method": method},
            "headers": [
                (key.lower().encode(), value.encode()) for key, value in alice["agent"].items()
            ],
        }
    )
    check = multi_user_app.state.agent_session_scope.dependency()
    if allowed:
        await check(request)
    else:
        with pytest.raises(OmnigentError) as denied:
            await check(request)
        assert denied.value.code == ErrorCode.FORBIDDEN


@pytest.mark.parametrize("level", [LEVEL_READ, LEVEL_EDIT])
@pytest.mark.parametrize("child", [False, True])
async def test_policy_evaluation_requires_own_session_even_for_read_only_callers(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    level: int,
    child: bool,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    parent = alice["unfiled"]
    target = parent
    if child:
        target = _session(
            db_uri, store.get_conversation(parent).agent_id, parent_conversation_id=parent
        )
    # A child's displayed grant can be higher than its parent's effective authority.
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, parent, level)
    before = store.get_conversation(target)
    response = await multi_user_client.post(
        f"/v1/sessions/{target}/policies/evaluate",
        headers=alice["agent"],
        json={"event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash", "arguments": {}}}},
    )
    assert response.status_code == 403, response.text
    after = store.get_conversation(target)
    assert after.labels == before.labels
    assert store.list_items(target).data == []


@pytest.mark.parametrize("action", ["snapshot", "screenshot", "click", "unlisted"])
@pytest.mark.parametrize("target", ["unfiled", "other_session"])
async def test_browser_observation_actions_keep_access_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    action: str,
    target: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    published = []

    def publish(session_id: str, event: Any) -> int:
        published.append((session_id, event))
        return 0

    monkeypatch.setattr(sessions.session_stream, "publish", publish)
    response = await multi_user_client.post(
        f"/v1/sessions/{alice[target]}/browser/action_request",
        headers=alice["agent"],
        json={"action": action, "args": {}},
    )
    read = action in {"snapshot", "screenshot"}
    expected = 200 if read and target == "unfiled" else 404 if target == "other_session" else 403
    assert response.status_code == expected, response.text
    assert bool(published) == (expected == 200)


@pytest.mark.parametrize(
    "calls,read",
    [
        ({"method": method}, True)
        for method in [
            "initialize",
            "tools/list",
            "ping",
            "resources/list",
            "prompts/list",
            "notifications/initialized",
        ]
    ]
    + [
        ([{"method": "ping"}, {"method": "resources/list"}], True),
        ([{"method": "ping"}, {"method": "tools/call"}], False),
        ([], False),
        ([{"method": "ping"}, {}], False),
        ({"method": []}, False),
        ({"method": "tools/call"}, False),
    ],
)
async def test_every_mcp_batch_requires_an_own_session(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    calls: Any,
    read: bool,
) -> None:
    import json

    from omnigent.errors import ErrorCode, OmnigentError

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["unfiled"]
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "method": "POST",
            "scheme": "http",
            "server": ("test", 80),
            "query_string": b"",
            "path": f"/v1/sessions/{target}/mcp",
            "path_params": {"session_id": target},
            "headers": [(k.lower().encode(), v.encode()) for k, v in alice["agent"].items()],
        }
    )
    request._body = json.dumps(calls).encode()
    check = multi_user_app.state.agent_session_scope.dependency()
    with pytest.raises(OmnigentError) as refused:
        await check(request)
    assert refused.value.code == ErrorCode.FORBIDDEN, (calls, read)


# E.12.1's statuses describe scope permission. These cases retain each real route's
# dependencies, replacing only its final handler with a side-effect sentinel. Main's
# independent orchestration/runner requirements therefore cannot obscure scope results.
_E12_ROWS = [
    ("t1_self", "named", "p_host", [200, 200, 200, 200, 200, 200]),
    ("t1_p", "named", "p", [200, 200, 200, 403, 403, 200]),
    ("t1_q", "named", "q", [404] * 6),
    ("t1_q_started", "named", "q_started", [200, 403, 403, 403, 403, 403]),
    ("t1_unfiled", "named", "u", [200, 403, 403, 403, 403, 403]),
    ("t1_unfiled_started", "named", "u_started", [200, 403, 403, 403, 403, 403]),
    ("t1_q_same_runner", "named", "q_host", [404] * 6),
    ("t1_unfiled_same_runner", "named", "u_host", [200, 403, 403, 403, 403, 403]),
    ("t1_unresolved_target", "named", "bad", [404] * 6),
    ("t1_unresolved_source_self", "broken_named", "p_host", [200, 200, 200, 200, 200, 403]),
    ("t1_unresolved_source_other", "broken_named", "u", [404] * 6),
    ("t2_hosted_p", "mixed", "p_host", [200] * 6),
    ("t2_hosted_q", "mixed", "q_host", [200] * 6),
    ("t2_hosted_unfiled", "mixed", "u_host", [200] * 6),
    ("t2_nonhosted_p_only_p", "single", "p", [200, 200, 200, 403, 403, 200]),
    ("t2_nonhosted_p_mixed", "mixed", "p", [404] * 6),
    ("t2_nonhosted_q_only_p", "single", "q", [404] * 6),
    ("t2_nonhosted_unfiled", "mixed", "u", [200, 403, 403, 403, 403, 403]),
    ("t2_started_in_p_single", "single", "p_started_single", [200, 200, 200, 403, 403, 200]),
    ("t2_started_in_q_single", "single", "q_started_single", [200, 403, 403, 403, 403, 403]),
    ("t2_started_by_one_mixed", "mixed", "q_started", [200, 403, 403, 403, 403, 403]),
    ("t2_started_by_all_mixed", "mixed", "q_started_all", [200, 403, 403, 403, 403, 403]),
    ("t2_overflow_hosted", "overflow", "p_host", [200] * 6),
    ("t2_overflow_nonhosted_p", "overflow", "p", [404] * 6),
    ("t2_overflow_unfiled", "overflow", "u", [200, 403, 403, 403, 403, 403]),
    ("t2_broken_hosted_healthy", "broken_runner", "q_host", [200] * 6),
    ("t2_broken_hosted_itself", "broken_runner", "p_host", [200] * 6),
    ("t2_broken_nonhosted", "broken_runner", "u", [404] * 6),
    ("t3_unknown_filed", "unknown", "p", [404] * 6),
    ("t3_unknown_unfiled", "unknown", "u", [200, 403, 403, 403, 403, 403]),
    ("t3_invalid_named_filed", "invalid_named", "p", [404] * 6),
    ("t3_invalid_named_unfiled", "invalid_named", "u", [200, 403, 403, 403, 403, 403]),
    ("t4_unfiled_named_filed", "unfiled_named", "q", [200] * 6),
    ("t4_unfiled_named_unfiled", "unfiled_named", "u", [200] * 6),
    ("t4_unfiled_runner_filed", "unfiled_runner", "q", [200] * 6),
    ("t4_unfiled_runner_unfiled", "unfiled_runner", "u", [200] * 6),
    ("t4_person", "person", "q", [200] * 6),
    ("t4_factory_off", "factory_off", "q", [200] * 6),
]
_E12_ROWS += [
    ("t2_p_and_unfiled_nonhosted_p", "p_unfiled", "p", [200, 200, 200, 403, 403, 200]),
    ("t2_p_and_unfiled_hosted_unfiled", "p_unfiled", "u_host", [200] * 6),
] + [
    (f"t4_factory_off_{actor}", f"off_{actor}", "q", [200] * 6)
    for actor in [
        "mixed",
        "single",
        "overflow",
        "unknown",
        "invalid_named",
        "broken_named",
        "broken_runner",
        "unfiled_named",
        "unfiled_runner",
    ]
]
_E12_OPS = ["read", "input", "change", "policy", "mcp", "child"]


async def _e12_fixture(
    client: httpx.AsyncClient,
    app: FastAPI,
    db_uri: str,
    actor: str,
    monkeypatch: pytest.MonkeyPatch,
    target: str | None = None,
) -> dict[str, Any]:
    from omnigent.runner.identity import token_bound_runner_id

    factory_off = actor == "factory_off" or actor.startswith("off_")
    actor = actor.removeprefix("off_")
    _set_factory(app, not factory_off)
    alice = await _alice_with_two_projects(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    p, q, agent = (
        source.project_id,
        store.get_conversation(alice["other_session"]).project_id,
        source.agent_id,
    )
    ids = {
        "p_host": source.id,
        "p": alice["own_session"],
        "q": alice["other_session"],
        "u": alice["unfiled"],
        "q_started": alice["started"],
    }
    for key, project in [
        ("q_host", q),
        ("u_host", None),
        ("single_host", p),
        ("unfiled_host", None),
        ("u_started", None),
        ("p_started_single", p),
        ("q_started_single", q),
        ("q_started_all", q),
        ("bad", q),
    ]:
        ids[key] = _session(db_uri, agent, project_id=project)
    for key in ["q_host", "u_host"]:
        store.set_runner_id(ids[key], source.runner_id)
    if actor == "p_unfiled":
        store.replace_runner_id(ids["u_host"], token_bound_runner_id("e12-single"))
    for key, token in [("single_host", "e12-single"), ("unfiled_host", "e12-unfiled")]:
        store.set_runner_id(ids[key], token_bound_runner_id(token))
    store.set_labels(ids["u_started"], {CREATED_BY_SESSION_LABEL_KEY: source.id})
    for key in ["p_started_single", "q_started_single"]:
        store.set_labels(ids[key], {CREATED_BY_SESSION_LABEL_KEY: ids["single_host"]})
    # All filed sources must agree: two labels along one target lineage cover both.
    all_parent = _session(
        db_uri, agent, project_id=q, labels={CREATED_BY_SESSION_LABEL_KEY: source.id}
    )
    ids["q_started_all"] = _session(
        db_uri,
        agent,
        parent_conversation_id=all_parent,
        labels={CREATED_BY_SESSION_LABEL_KEY: ids["q_host"]},
    )
    if actor == "overflow":
        for _ in range(MAX_RUNNER_SESSIONS - 2):
            sid = _session(db_uri, agent, project_id=p)
            store.set_runner_id(sid, source.runner_id)
    if target == "bad" or actor in {"broken_named", "broken_runner"}:
        key = "bad" if target == "bad" else "p_host"
        leaf = ids[key]
        for _ in range(agent_session_scope._MAX_LINEAGE):
            leaf = _session(db_uri, agent, parent_conversation_id=leaf)
        ids[key] = leaf
        if key == "p_host":
            store.set_runner_id(leaf, source.runner_id)
    headers = alice["agent"]
    if actor == "broken_named":
        headers = {**headers, ORCHESTRATION_SOURCE_HEADER: ids["p_host"]}
    if actor in {"mixed", "overflow", "broken_runner"}:
        headers = _token_only(headers)
    elif actor in {"single", "p_unfiled"}:
        headers = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "e12-single"}
    elif actor == "unfiled_runner":
        headers = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "e12-unfiled"}
    elif actor == "unfiled_named":
        headers = {
            **_as_user(ALICE),
            RUNNER_TUNNEL_TOKEN_HEADER: "e12-unfiled",
            ORCHESTRATION_SOURCE_HEADER: ids["unfiled_host"],
        }
    elif actor == "unknown":
        headers = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: "e12-unknown"}
    elif actor == "invalid_named":
        headers = {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: ids["u"]}
    elif actor == "person":
        headers = _as_user(ALICE)
    return {"ids": ids, "headers": headers, "agent": agent, "p": p, "q": q}


@pytest.mark.parametrize("row,actor,target,statuses", _E12_ROWS, ids=[r[0] for r in _E12_ROWS])
@pytest.mark.parametrize("operation", _E12_OPS)
async def test_e12_table_cells(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    actor: str,
    target: str,
    statuses: list[int],
    operation: str,
) -> None:
    from fastapi.routing import APIRoute

    from omnigent.server.agent_session_scope import (
        agent_project_for_create,
        require_session_in_agent_scope,
    )

    f = await _e12_fixture(
        multi_user_client, multi_user_app, db_uri, actor, monkeypatch, target=target
    )
    sid = f["ids"][target]
    effects = []

    async def accepted(**kwargs: Any) -> JSONResponse:
        project = None
        if operation == "child":
            request = kwargs["request"]
            await require_session_in_agent_scope(request, sid, changes_session=True)
            project = await agent_project_for_create(
                request, project_id=None, explicit=False, parent_session_id=sid
            )
        effects.append(sid)
        return JSONResponse({"ok": True, "project_id": project})

    routes = {
        "read": ("GET", "/v1/sessions/{session_id}/items", None),
        "input": (
            "POST",
            "/v1/sessions/{session_id}/events",
            {"type": "session_message", "data": {"message": "hi"}},
        ),
        "change": ("PATCH", "/v1/sessions/{session_id}", {"title": "Changed"}),
        "policy": (
            "POST",
            "/v1/sessions/{session_id}/policies/evaluate",
            {"event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash"}}},
        ),
        "mcp": (
            "POST",
            "/v1/sessions/{session_id}/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "test"}},
        ),
        "child": ("POST", "/v1/sessions", {"agent_id": f["agent"], "parent_session_id": sid}),
    }
    method, path, body = routes[operation]
    for route in multi_user_app.routes:
        if isinstance(route, APIRoute) and route.path == path and method in route.methods:
            monkeypatch.setattr(route.dependant, "call", accepted)
    before = {c.id for c in SqlAlchemyConversationStore(db_uri).list_conversations().data}
    response = await multi_user_client.request(
        method, path.replace("{session_id}", sid), headers=f["headers"], json=body
    )
    expected = statuses[_E12_OPS.index(operation)]
    assert response.status_code == expected, (row, operation, response.text)
    assert effects == ([sid] if expected == 200 else [])
    assert {c.id for c in SqlAlchemyConversationStore(db_uri).list_conversations().data} == before
    if (
        operation == "child"
        and expected == 200
        and actor not in {"person", "factory_off"}
        and not actor.startswith("off_")
    ):
        if actor == "broken_runner" and target == "p_host":
            assert response.json()["project_id"] is None
        else:
            assert response.json()[
                "project_id"
            ] == multi_user_app.state.agent_session_scope.project_for_session(sid)


@pytest.mark.parametrize(
    "actor",
    [
        "named",
        "single",
        "p_unfiled",
        "mixed",
        "overflow",
        "unknown",
        "invalid_named",
        "broken_named",
        "broken_runner",
        "unfiled_named",
        "unfiled_runner",
        "person",
        "factory_off",
        "off_mixed",
        "off_unknown",
        "off_overflow",
        "off_unfiled_named",
        "off_unfiled_runner",
    ],
)
@pytest.mark.parametrize("project", ["omitted", "p", "q", "null"])
async def test_e12_independent_create_cells(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    project: str,
) -> None:
    from fastapi.routing import APIRoute

    from omnigent.server.agent_session_scope import agent_project_for_create

    f = await _e12_fixture(multi_user_client, multi_user_app, db_uri, actor, monkeypatch)
    effects = []

    async def accepted(**kwargs: Any) -> JSONResponse:
        value = await agent_project_for_create(
            kwargs["request"],
            project_id=f.get(project),
            explicit=project != "omitted",
            parent_session_id=None,
        )
        effective = value if value is not None else f.get(project)
        effects.append(effective)
        return JSONResponse({"project_id": effective})

    for route in multi_user_app.routes:
        if (
            isinstance(route, APIRoute)
            and route.path == "/v1/sessions"
            and "POST" in route.methods
        ):
            monkeypatch.setattr(route.dependant, "call", accepted)
    response = await multi_user_client.post(
        "/v1/sessions", headers=f["headers"], json={"agent_id": f["agent"]}
    )
    allowed = (
        actor.startswith("off_")
        or actor in {"unfiled_named", "unfiled_runner", "person", "factory_off"}
        or (actor in {"named", "single", "p_unfiled"} and project in {"omitted", "p"})
    )
    assert response.status_code == (200 if allowed else 403), response.text
    assert len(effects) == int(allowed)
    if allowed and actor in {"named", "single", "p_unfiled"}:
        assert response.json()["project_id"] == f["p"]


@pytest.mark.parametrize("row,actor,target,statuses", _E12_ROWS, ids=[r[0] for r in _E12_ROWS])
async def test_e12_filing_cells(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    actor: str,
    target: str,
    statuses: list[int],
) -> None:
    from fastapi.routing import APIRoute

    f = await _e12_fixture(
        multi_user_client, multi_user_app, db_uri, actor, monkeypatch, target=target
    )
    sid = f["ids"][target]
    store = SqlAlchemyConversationStore(db_uri)
    before = store.get_conversation(sid).project_id
    effects = []

    async def accepted(**kwargs: Any) -> JSONResponse:
        effects.append(sid)
        return JSONResponse({"ok": True})

    for route in multi_user_app.routes:
        if (
            isinstance(route, APIRoute)
            and route.path == "/v1/sessions/{session_id}"
            and "PATCH" in route.methods
        ):
            monkeypatch.setattr(route.dependant, "call", accepted)
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}", headers=f["headers"], json={"project_id": f["q"]}
    )
    assert response.status_code == (
        200
        if actor in {"person", "factory_off"} or actor.startswith("off_")
        else 404
        if statuses[0] == 404
        else 403
    ), response.text
    assert effects == ([sid] if response.status_code == 200 else [])
    assert store.get_conversation(sid).project_id == before


@pytest.mark.parametrize("caller", ["named", "token_only"])
@pytest.mark.parametrize("operation", ["read", "change", "own"])
async def test_e12_identity_is_checked_before_any_runner_scan(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
    operation: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    policy = multi_user_app.state.agent_session_scope

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("identity was not checked before the runner scan/project walk")

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations_by_runner_id", unexpected)
    monkeypatch.setattr(policy, "_lineage", unexpected)
    headers = alice["agent"] if caller == "named" else _token_only(alice["agent"])
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "client": ("127.0.0.1", 1),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )
    policy.require_session(
        request, source, changes_session=operation == "change", own_session=operation == "own"
    )


async def test_e12_archived_filed_sessions_still_restrict_a_runners_other_targets(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation_with_changes(source, archived=True)
    _bind_runner(db_uri, alice["unfiled"])
    headers = _token_only(alice["agent"])
    response = await multi_user_client.patch(
        f"/v1/sessions/{alice['other_session']}", headers=headers, json={"title": "Forbidden"}
    )
    assert response.status_code == 404, response.text
    assert store.get_conversation(alice["other_session"]).title is None
    own = await multi_user_client.get(f"/v1/sessions/{source}/items", headers=headers)
    assert own.status_code == 200, own.text


@pytest.mark.parametrize("unnest", [False, True])
async def test_e12_unfiled_agents_cannot_file_through_inherited_project_nesting(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    unnest: bool,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    child = _session(
        db_uri, store.get_conversation(source).agent_id, parent_conversation_id=source
    )
    _bind_runner(db_uri, alice["unfiled"])
    headers = {**alice["agent"], ORCHESTRATION_SOURCE_HEADER: alice["unfiled"]}
    response = await multi_user_client.patch(
        f"/v1/sessions/{child}",
        headers=headers,
        json={"nest_source_id": None if unnest else alice["unfiled"]},
    )
    assert response.status_code == 403, response.text
    assert store.get_conversation(child).parent_conversation_id == source


@pytest.mark.parametrize("filed", [False, True])
async def test_e12_hosting_does_not_bypass_the_targets_owner(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    filed: bool,
) -> None:
    from tests.server.routes.test_projects_crud import BOB

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    target = alice["other_session"] if filed else alice["unfiled"]
    _bind_runner(db_uri, target)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.revoke(ALICE, target)
    permissions.grant(BOB, target, LEVEL_OWNER)
    headers = _token_only(alice["agent"])
    for suffix, method, body in [
        ("/items", "GET", None),
        (
            "/policies/evaluate",
            "POST",
            {"event": {"type": "PHASE_TOOL_CALL", "data": {"name": "Bash"}}},
        ),
    ]:
        response = await multi_user_client.request(
            method, f"/v1/sessions/{target}{suffix}", headers=headers, json=body
        )
        assert response.status_code == 404, response.text
    assert SqlAlchemyConversationStore(db_uri).list_items(target).data == []


@pytest.mark.parametrize(
    "actor", ["mixed", "unfiled_named", "unfiled_runner", "person", "factory_off"]
)
@pytest.mark.parametrize("parent", ["p_host", "u_host"])
@pytest.mark.parametrize("project", ["q", "null"])
async def test_e12_child_project_overrides_for_every_actor(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    parent: str,
    project: str,
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.server.agent_session_scope import agent_project_for_create

    f = await _e12_fixture(multi_user_client, multi_user_app, db_uri, actor, monkeypatch)
    request = Request(
        {
            "type": "http",
            "app": multi_user_app,
            "client": ("127.0.0.1", 1),
            "headers": [(k.lower().encode(), v.encode()) for k, v in f["headers"].items()],
        }
    )
    if actor in {"person", "factory_off"}:
        assert (
            await agent_project_for_create(
                request,
                project_id=f.get(project),
                explicit=True,
                parent_session_id=f["ids"][parent],
            )
            is None
        )
    else:
        with pytest.raises(OmnigentError) as refused:
            await agent_project_for_create(
                request,
                project_id=f.get(project),
                explicit=True,
                parent_session_id=f["ids"][parent],
            )
        assert refused.value.code == ErrorCode.FORBIDDEN


async def test_e12_hosted_child_preserves_an_unresolved_parents_project_link(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    root = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    agent = store.get_conversation(root).agent_id
    leaf = root
    for _ in range(agent_session_scope._MAX_LINEAGE):
        leaf = _session(db_uri, agent, parent_conversation_id=leaf)
    _bind_runner(db_uri, leaf)
    response = await multi_user_client.post(
        "/v1/sessions",
        headers=_token_only(alice["agent"]),
        json={"agent_id": agent, "parent_session_id": leaf},
    )
    assert response.status_code == 201, response.text
    child = store.get_conversation(response.json()["id"])
    assert child.parent_conversation_id == leaf
    assert child.root_conversation_id == root
    assert child.project_id is None
    assert store.get_conversation(root).project_id is not None


@pytest.mark.parametrize("target", ["own_session", "other_session", "unfiled"])
@pytest.mark.parametrize("project_choice", ["omitted", "same", "different", "null"])
async def test_e12_hosted_force_import_is_a_change_and_preserves_the_project(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    project_choice: str,
) -> None:
    from omnigent.db.utils import builtin_agent_id
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from tests.server.routes.test_imports import _seed_claude_agent

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    for key in ["own_session", "other_session", "unfiled"]:
        _bind_runner(db_uri, alice[key])
    sid = alice[target]
    project = store.get_conversation(sid).project_id
    external = f"e12-import-{target}-{project_choice}"
    store.set_external_session_id(sid, external)
    if SqlAlchemyAgentStore(db_uri).get(builtin_agent_id("claude-native-ui")) is None:
        _seed_claude_agent(db_uri)
    body: dict[str, Any] = {
        "source": "claude",
        "external_session_id": external,
        "force": True,
        "items": [
            {
                "type": "message",
                "response_id": "turn",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Imported"}]},
            }
        ],
    }
    if project_choice != "omitted":
        body["project_id"] = (
            project
            if project_choice == "same"
            else None
            if project_choice == "null"
            else store.get_conversation(
                alice["other_session"] if target == "own_session" else alice["own_session"]
            ).project_id
        )

    def unexpected(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a hosted replacement entered the independent-create scan")

    monkeypatch.setattr(SqlAlchemyConversationStore, "list_conversations_by_runner_id", unexpected)
    before = {c.id for c in store.list_conversations().data}
    response = await multi_user_client.post(
        "/v1/imports", headers=_token_only(alice["agent"]), json=body
    )
    refused = project_choice == "different" or (project_choice == "null" and project is not None)
    assert response.status_code == (403 if refused else 201), response.text
    if refused:
        assert {c.id for c in store.list_conversations().data} == before
        assert store.get_conversation(sid).project_id == project
    else:
        assert store.get_conversation(sid) is None
        replacement = store.find_conversation_by_external_session_id(external)
        assert replacement is not None and replacement.id != sid
        assert replacement.project_id == project


@pytest.mark.parametrize(
    "actor,target",
    [
        ("named", "p_host"),
        ("named", "p"),
        ("mixed", "p_host"),
        ("mixed", "q_host"),
        ("mixed", "u_host"),
        ("unfiled_named", "unfiled_host"),
        ("unfiled_runner", "unfiled_host"),
    ],
)
@pytest.mark.parametrize("value", ["clear", "null", "same"])
async def test_rev64_agent_runner_patches_are_refused_even_on_own_targets(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
    target: str,
    value: str,
) -> None:
    from omnigent.runner.identity import token_bound_runner_id

    f = await _e12_fixture(multi_user_client, multi_user_app, db_uri, actor, monkeypatch)
    sid = f["ids"][target]
    store = SqlAlchemyConversationStore(db_uri)
    before = store.get_conversation(sid).runner_id
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}",
        headers=f["headers"],
        json={
            "runner_id": None
            if value == "null"
            else ""
            if value == "clear"
            else token_bound_runner_id(f["headers"][RUNNER_TUNNEL_TOKEN_HEADER])
        },
    )
    assert response.status_code == 403, response.text
    assert store.get_conversation(sid).runner_id == before


@pytest.mark.parametrize("actor", ["person", "off_named", "off_mixed"])
async def test_rev64_runner_patch_keeps_person_and_factory_off_behavior(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    actor: str,
) -> None:
    f = await _e12_fixture(multi_user_client, multi_user_app, db_uri, actor, monkeypatch)
    sid = f["ids"]["p_host"]
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}", headers=f["headers"], json={"runner_id": ""}
    )
    assert response.status_code == 200, response.text
    assert SqlAlchemyConversationStore(db_uri).get_conversation(sid).runner_id is None


@pytest.mark.parametrize("row,actor,target,statuses", _E12_ROWS, ids=[r[0] for r in _E12_ROWS])
async def test_rev64_rebinding_cells_check_read_access_before_refusal(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    row: str,
    actor: str,
    target: str,
    statuses: list[int],
) -> None:
    f = await _e12_fixture(
        multi_user_client, multi_user_app, db_uri, actor, monkeypatch, target=target
    )
    sid = f["ids"][target]
    store = SqlAlchemyConversationStore(db_uri)
    before = store.get_conversation(sid).runner_id
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}", headers=f["headers"], json={"runner_id": ""}
    )
    outside = actor in {"person", "factory_off"} or actor.startswith("off_")
    expected = (
        403
        if actor in {"off_invalid_named", "off_broken_named"}
        else 200
        if outside
        else 404
        if statuses[0] == 404
        else 403
    )
    assert response.status_code == expected, response.text
    assert store.get_conversation(sid).runner_id == before


@pytest.mark.parametrize("field", ["runner_id", "project_id", "nest_source_id"])
@pytest.mark.parametrize("target", ["other_session", "started", "unfiled", "missing"])
async def test_rev64_read_check_precedes_filing_and_rebinding(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    field: str,
    target: str,
) -> None:
    from uuid import uuid4

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    sid = uuid4().hex if target == "missing" else alice[target]
    before = {
        c.id: (c.project_id, c.runner_id, c.parent_conversation_id)
        for c in store.list_conversations().data
    }
    value = (
        ""
        if field == "runner_id"
        else source
        if field == "nest_source_id"
        else store.get_conversation(source).project_id
    )
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}", headers=alice["agent"], json={field: value}
    )
    assert response.status_code == (404 if target in {"other_session", "missing"} else 403), (
        response.text
    )
    assert {
        c.id: (c.project_id, c.runner_id, c.parent_conversation_id)
        for c in store.list_conversations().data
    } == before


@pytest.mark.parametrize("parent", ["other_session", "started", "unfiled"])
async def test_rev64_nesting_destination_is_read_checked_first(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    parent: str,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    before = store.get_conversation(source)
    response = await multi_user_client.patch(
        f"/v1/sessions/{source}", headers=alice["agent"], json={"nest_source_id": alice[parent]}
    )
    assert response.status_code == (404 if parent == "other_session" else 403), response.text
    after = store.get_conversation(source)
    assert (after.project_id, after.parent_conversation_id) == (
        before.project_id,
        before.parent_conversation_id,
    )


@pytest.mark.parametrize("field", ["runner_id", "project_id", "nest_source_id"])
async def test_rev64_read_check_includes_normal_permissions(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    field: str,
) -> None:
    from tests.server.routes.test_projects_crud import BOB

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri)
    sid = alice["unfiled"]
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.revoke(ALICE, sid)
    permissions.grant(BOB, sid, LEVEL_OWNER)
    store = SqlAlchemyConversationStore(db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    value = (
        ""
        if field == "runner_id"
        else source
        if field == "nest_source_id"
        else store.get_conversation(source).project_id
    )
    before = store.get_conversation(sid)
    response = await multi_user_client.patch(
        f"/v1/sessions/{sid}", headers=alice["agent"], json={field: value}
    )
    assert response.status_code == 404, response.text
    after = store.get_conversation(sid)
    assert (after.project_id, after.runner_id, after.parent_conversation_id) == (
        before.project_id,
        before.runner_id,
        before.parent_conversation_id,
    )
