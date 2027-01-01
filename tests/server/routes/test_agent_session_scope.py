"""Factory agents stay in their project while ordinary sessions can coordinate.

With the ``factory`` flag off, an agent can reach every session its person can, exactly
as before, and the scope runs no queries.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.planes.routes import iter_effective_routes, original_route
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server.agent_session_scope import SESSION_SCOPE_LABEL_KEYS, AgentSessionScope
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.routes import _agent_origin
from omnigent.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY, PINNED_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.routes.test_projects_crud import ALICE, BOB, _as_user
from tests.server.routes.test_projects_crud import multi_user_app as multi_user_app
from tests.server.routes.test_projects_crud import multi_user_client as multi_user_client

_LIST = "/v1/sessions?kind=any&limit=100"


def test_filed_projects_chunks_label_keys_and_reuses_ancestry(db_uri: str) -> None:
    """A large candidate page stays within compound-key limits and shares cached parents."""
    import re

    from sqlalchemy import event

    from omnigent.db.utils import get_or_create_engine

    store = SqlAlchemyConversationStore(db_uri)
    project = "a" * 32
    parent = store.create_conversation(project_id=project)
    session_ids = {
        store.create_conversation(parent_conversation_id=parent.id).id for _ in range(200)
    }
    scope = AgentSessionScope(store, permission_store=None, auth_provider=None)
    cache = {parent.id: parent}
    labels = []

    def capture(_conn, _cursor, statement, parameters, *_args):
        if "FROM conversation_labels" in statement:
            labels.append(statement)
            in_counts = [
                part.count("?") or len(part.split(","))
                for part in re.findall(r"IN \(([^)]+)\)", statement)
            ]
            assert len(in_counts) == 2, statement
            assert in_counts[0] * in_counts[1] <= 500, statement
            assert len(parameters) <= 500

    engine = get_or_create_engine(db_uri)
    event.listen(engine, "before_cursor_execute", capture)
    try:
        with recorded_statements(db_uri) as statements:
            result = scope.filed_projects(session_ids, cache=cache)
        assert result == dict.fromkeys(session_ids, (True, project))
        assert len(labels) == 2
        assert len([sql for sql in statements if "FROM conversations" in sql]) == 2
        with recorded_statements(db_uri) as repeated:
            assert scope.filed_projects(session_ids, cache=cache) == result
        assert repeated == []
    finally:
        event.remove(engine, "before_cursor_execute", capture)


def _set_factory(app: FastAPI, enabled: bool) -> None:
    app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory" if enabled else ""}
    )


@dataclass(frozen=True)
class _CallerFactoryOffFlags(FeatureFlags):
    deployment_enabled: bool = True

    def enabled(self, feature: Feature) -> bool:
        return feature is not Feature.FACTORY and super().enabled(feature)

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        return self.enabled(feature)

    def may_be_enabled(self, feature: Feature) -> bool:
        if feature is Feature.FACTORY and not self.deployment_enabled:
            return False
        return super().may_be_enabled(feature)


async def _project_id(client: httpx.AsyncClient, name: str) -> str:
    created = await client.post("/v1/projects", json={"name": name}, headers=_as_user(ALICE))
    assert created.status_code in (200, 201), created.text
    return created.json()["id"]


def _session(db_uri: str, agent_id: str, **values: Any) -> str:
    session = SqlAlchemyConversationStore(db_uri).create_conversation(agent_id=agent_id, **values)
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, session.id, LEVEL_OWNER)
    return session.id


async def _alice_with_two_projects(
    client: httpx.AsyncClient, db_uri: str, *, factory_source: bool = False
) -> dict[str, Any]:
    """Set up Alice's agent in project Own, with her other sessions: one in Own, one in
    Other with a sub-agent and a worker the agent started there, and one in no project."""
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    own = await _project_id(client, "Own")
    other = await _project_id(client, "Other")
    if factory_source:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            own, actor_user_id=ALICE, changes={"enabled": True}
        )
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


async def test_ordinary_worker_can_find_and_message_its_creator_across_projects(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    worker = alice["started"]
    creator = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    assert store.clear_runner_id(creator)
    store.set_labels(creator, {"omnigent.startup": "pending"})
    headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, worker),
        ORCHESTRATION_SOURCE_HEADER: worker,
    }
    _set_factory(multi_user_app, True)

    path = f"/v1/sessions/{creator}"
    for caller in (headers, _token_only(headers)):
        assert (await client.get(path, headers=caller)).status_code == 200
        listed = _listed(await client.get(_LIST, headers=caller))
        assert {creator, alice["unfiled"]} <= listed

    message = {"type": "session_message", "data": {"message": "Done"}}
    sent = await client.post(f"{path}/events", headers=headers, json=message)
    assert sent.status_code == 202, sent.text
    assert len(store.list_pending_inputs(creator)) == 1
    assert (
        await client.patch(path, headers=headers, json={"title": "Changed"})
    ).status_code == 200

    SqlAlchemyFactorySettingsStore(db_uri).update(
        store.get_conversation(creator).project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    assert (await client.get(path, headers=headers)).status_code == 404
    assert creator not in _listed(await client.get(_LIST, headers=headers))
    assert (await client.post(f"{path}/events", headers=headers, json=message)).status_code == 404
    assert len(store.list_pending_inputs(creator)) == 1


@pytest.mark.parametrize(
    "operation,mode",
    [
        (operation, mode)
        for operation in ("organize", "fork", "delete")
        for mode in ("off", "ordinary", "factory_target")
    ]
    + [("fork", "missing_target"), ("fork", "missing_off"), ("fork", "missing_origin")],
)
async def test_ordinary_route_actions_match_factory_off(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    operation: str,
    mode: str,
) -> None:
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    target = store.get_conversation(alice["other_session"])
    strict = mode in {"factory_target", "missing_origin"}
    missing = mode in {"missing_target", "missing_off"}
    if mode == "factory_target":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            target.project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    elif mode == "missing_origin":
        assert SqlAlchemyProjectStore(db_uri).delete(source.project_id, user_id=ALICE)
    elif missing:
        store.set_conversation_project(target.id, "e" * 32)
    _set_factory(multi_user_app, mode not in {"off", "missing_off"})
    headers = alice["agent"]
    if mode == "missing_origin":
        assert (await client.get(f"/v1/sessions/{target.id}", headers=headers)).status_code == 404
    if operation == "organize":
        assert (target.id in _listed(await client.get(_LIST, headers=headers))) == (not strict)
        for body in (
            {"title": "Changed"},
            {"labels": {PINNED_LABEL_KEY: "true"}},
            {"archived": True},
        ):
            with recorded_statements(db_uri) as statements:
                response = await client.patch(
                    f"/v1/sessions/{target.id}", headers=headers, json=body
                )
            assert response.status_code == (404 if strict else 200), response.text
            assert sum("FROM projects" in sql for sql in statements) == int(mode != "off")
    elif operation == "fork":
        direct_project = None if missing else target.project_id
        for session_id, project_id in ((alice["other_child"], None), (target.id, direct_project)):
            response = await client.post(
                f"/v1/sessions/{session_id}/fork", headers=headers, json={}
            )
            assert response.status_code == (404 if strict else 201), response.text
            if not strict:
                assert store.get_conversation(response.json()["id"]).project_id == project_id
    else:
        parent = alice["own_session"]
        child = _session(
            db_uri,
            source.agent_id,
            parent_conversation_id=parent,
            project_id=target.project_id,
            kind="sub_agent",
        )
        response = await client.delete(f"/v1/sessions/{parent}", headers=headers)
        assert response.status_code == (404 if strict else 200), response.text
        assert (store.get_conversation(parent) is None) == (not strict)
        assert (store.get_conversation(child) is None) == (not strict)


async def test_fork_reuses_its_verified_ancestors(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri, factory_source=True)
    store = SqlAlchemyConversationStore(db_uri)
    project = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER]).project_id
    ancestor = alice["other_session"]
    store.set_conversation_project(ancestor, project)
    ancestor_reads: list[str] = []
    get_conversation = SqlAlchemyConversationStore.get_conversation

    def record_read(self, conversation_id, *, label_keys=None):
        if conversation_id != ancestor or label_keys != SESSION_SCOPE_LABEL_KEYS:
            return get_conversation(self, conversation_id, label_keys=label_keys)
        with recorded_statements(db_uri) as statements:
            conversation = get_conversation(self, conversation_id, label_keys=label_keys)
        ancestor_reads.extend(sql for sql in statements if "FROM conversations" in sql)
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "get_conversation", record_read)
    response = await multi_user_client.post(
        f"/v1/sessions/{alice['other_child']}/fork", headers=alice["agent"], json={}
    )
    assert response.status_code == 201, response.text
    assert store.get_conversation(response.json()["id"]).project_id == project
    assert len(ancestor_reads) == 1


@pytest.mark.parametrize("caller_factory", [True, False], ids=["static", "caller_off"])
async def test_with_factory_on_an_agent_reaches_only_its_own_project_and_its_started_sessions(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller_factory: bool,
) -> None:
    _set_factory(multi_user_app, True)
    if not caller_factory:
        multi_user_app.state.feature_flags = _CallerFactoryOffFlags(
            enabled_features=multi_user_app.state.feature_flags.enabled_features
        )
    flags = multi_user_app.state.feature_flags
    assert flags.enabled(Feature.FACTORY) is caller_factory
    assert flags.enabled_for(Feature.FACTORY, ALICE) is caller_factory
    assert flags.may_be_enabled(Feature.FACTORY)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri, factory_source=True)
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

    readable = {alice["own_session"], alice["started"]}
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
    assert not {other, alice["other_child"], alice["unfiled"]} & seen_by_agent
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


@pytest.mark.parametrize("factory", [False, True])
async def test_child_listing_reuses_the_project_checks_from_authorization(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str, factory: bool
) -> None:
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    parent = alice["other_session"]
    with recorded_statements(db_uri) as statements:
        listed = await client.get(f"/v1/sessions/{parent}/child_sessions", headers=alice["agent"])
    assert alice["other_child"] in _listed(listed)
    project_reads = [statement for statement in statements if "FROM projects" in statement]
    assert len(project_reads) == int(factory), project_reads


async def test_stream_rechecks_an_unfiled_agents_project_after_filing(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    from omnigent.runtime import session_stream
    from tests._helpers.polling import poll_until_async
    from tests.server.integration.test_sessions_permissions import _end_stream_via_close

    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri, factory_source=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    source_id = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    project_id = conversations.get_conversation(source_id).project_id
    conversations.set_conversation_project(source_id, None)
    parent_id = alice["other_session"]
    stream = asyncio.create_task(
        client.get(f"/v1/sessions/{parent_id}/stream", headers=alice["agent"])
    )
    try:
        await poll_until_async(lambda: session_stream.has_subscribers(parent_id), timeout_s=5)
        conversations.set_conversation_project(source_id, project_id)
        for child_id in (alice["other_child"], alice["own_session"]):
            session_stream.publish(
                parent_id,
                {
                    "type": "session.child_session.updated",
                    "conversation_id": parent_id,
                    "child_session_id": child_id,
                    "child": {"id": child_id, "title": "After filing", "status": "idle"},
                },
            )
        response = await _end_stream_via_close(parent_id, stream)
        assert response.status_code == 200, response.text
        updates = [
            json.loads(line[6:])
            for line in response.text.splitlines()
            if line.startswith("data: {") and "After filing" in line
        ]
        assert [update["child_session_id"] for update in updates] == [alice["own_session"]]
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
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["agent"][ORCHESTRATION_SOURCE_HEADER])
    configured = await client.patch(
        f"/v1/projects/{source.project_id}",
        headers=_as_user(ALICE),
        json={"config": {"workspace": "/project-default", "git": {"base": "main"}}},
    )
    assert configured.status_code == 200, configured.text
    SqlAlchemyFactorySettingsStore(db_uri).update(
        source.project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    token_only = _token_only(alice["agent"])

    for suffix in ("", "/items", "/comments"):
        refused = await client.get(
            f"/v1/sessions/{alice['other_session']}{suffix}", headers=token_only
        )
        assert refused.status_code == 404, (suffix, refused.text)
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=token_only)
    assert own.status_code == 200, own.text
    assert alice["other_session"] not in _listed(await client.get(_LIST, headers=token_only))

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
    assert unfiled.status_code == 404, unfiled.text
    seen = _listed(await client.get(_LIST, headers=token_only))
    assert alice["unfiled"] not in seen
    assert not filed & seen
    assert alice["other_session"] in seen
    own = await client.get(f"/v1/sessions/{alice['own_session']}", headers=alice["agent"])
    assert own.status_code == 200, own.text

    # A worker created by one caller remains reachable when its runner hosts both projects.
    store.set_labels(saved.id, {CREATED_BY_SESSION_LABEL_KEY: source.id})
    path = f"/v1/sessions/{saved.id}"
    assert (await client.get(path, headers=token_only)).status_code == 404
    assert (await client.get(path, headers=alice["agent"])).status_code == 200
    client.headers.update(token_only)
    results = {}
    for tool_name, arguments in (
        ("sys_session_get_info", {"session_id": saved.id}),
        ("sys_session_update", {"session_id": saved.id, "title": "Updated worker"}),
        ("sys_session_list", {"created_by_this_session": True}),
    ):
        results[tool_name] = json.loads(
            await execute_tool(
                tool_name=tool_name,
                arguments=json.dumps(arguments),
                conversation_id=source.id,
                server_client=client,
            )
        )
    assert not {name: result for name, result in results.items() if "error" in result}
    assert results["sys_session_get_info"]["session_id"] == saved.id
    assert results["sys_session_update"]["status"] == "updated"
    assert store.get_conversation(saved.id).title == "Updated worker"
    assert saved.id in {row["session_id"] for row in results["sys_session_list"]["sessions"]}


async def test_with_factory_on_an_agent_is_refused_its_owners_unfiled_sessions(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    """Reading, listing and messaging an owner's unfiled session are refused to the agent,
    while its own project's session still accepts a message."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri, factory_source=True)
    agent = alice["agent"]
    unfiled = alice["unfiled"]
    message = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
    }

    assert (
        await client.get(f"/v1/sessions/{unfiled}", headers=_as_user(ALICE))
    ).status_code == 200
    assert (await client.get(f"/v1/sessions/{unfiled}", headers=agent)).status_code == 404
    assert unfiled not in _listed(await client.get(_LIST, headers=agent))
    refused = await client.post(f"/v1/sessions/{unfiled}/events", json=message, headers=agent)
    assert refused.status_code == 404, refused.text

    own = alice["own_session"]
    assert (await client.get(f"/v1/sessions/{own}", headers=agent)).status_code == 200
    assert own in _listed(await client.get(_LIST, headers=agent))


_SCOPE_ORIGIN_CASES = [
    pytest.param(("filed", "unfiled"), "filed", 200, id="started-by-filed-origin"),
    pytest.param(("filed", "unfiled"), "unfiled", 404, id="started-by-unfiled-origin-only"),
    pytest.param(("filed", "other"), "filed", 404, id="other-filed-origin-did-not-start"),
]


@pytest.mark.parametrize("origins,starter,expected", _SCOPE_ORIGIN_CASES)
async def test_with_factory_on_a_token_call_needs_every_filed_origin_to_start_an_unfiled_session(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    origins: tuple[str, ...],
    starter: str,
    expected: int,
) -> None:
    """A token-only call sees several origins; an unfiled session is its own only when every
    filed origin started it, so one unfiled origin can't grant access alone."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    projects = {
        "filed": await _project_id(client, "Own"),
        "other": await _project_id(client, "Other"),
        "unfiled": None,
    }
    SqlAlchemyFactorySettingsStore(db_uri).update(
        projects["filed"], actor_user_id=ALICE, changes={"enabled": True}
    )
    origin_ids: dict[str, str] = {}
    for role in origins:
        origin_ids[role] = _session(db_uri, agent_id, project_id=projects[role])
        runner_headers = _bind_runner(db_uri, origin_ids[role])
    target = _session(db_uri, agent_id, labels={CREATED_BY_SESSION_LABEL_KEY: origin_ids[starter]})
    response = await client.get(
        f"/v1/sessions/{target}", headers={**_as_user(ALICE), **runner_headers}
    )
    assert response.status_code == expected, response.text


def _token_only(headers: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}


@pytest.mark.parametrize(
    "caller,expected",
    [
        ("named", {"Own"}),
        ("token_only", {"Own", "Other"}),
        ("unverified", set()),
        ("person", {"Own", "Other", "Empty"}),
        ("factory_off", {"Own", "Other", "Empty"}),
        ("unfiled", {"Own", "Other", "Empty"}),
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

    with recorded_statements(db_uri) as statements:
        response = await multi_user_client.get("/v1/sessions/projects", headers=headers)
    project_reads = [statement for statement in statements if "FROM projects" in statement]
    if caller in {"named", "token_only"}:
        # A scoped caller reads its sessions' projects by id, not the owner's whole list.
        assert project_reads and all(" IN " in statement for statement in project_reads)
    elif caller == "unverified":
        assert project_reads == []
    assert response.status_code == 200, response.text
    assert {project["name"] for project in response.json()} == expected
    assert all(project["id"] is not None for project in response.json())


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
    # Nor can it switch the sessions it does reach to a mode that skips approval.
    skip = await client.patch(
        f"/v1/sessions/{alice['agent'][ORCHESTRATION_SOURCE_HEADER]}",
        headers=token_only,
        json={"terminal_launch_args": ["--dangerously-skip-permissions"]},
    )
    assert skip.status_code == 400 and "skips approval" in skip.text, skip.text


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
    _set_factory(multi_user_app, factory)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri, factory_source=True)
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


@pytest.mark.parametrize("per_user", [False, True], ids=["static", "per_user"])
async def test_with_factory_off_an_agent_reaches_what_its_person_does_and_no_scope_query_runs(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    per_user: bool,
) -> None:
    _set_factory(multi_user_app, False)
    if per_user:
        multi_user_app.state.feature_flags = _CallerFactoryOffFlags(
            enabled_features=multi_user_app.state.feature_flags.enabled_features,
            deployment_enabled=False,
        )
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


async def test_agent_list_workspace_factory_off_matches_main_statement_count(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    import hashlib

    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri, factory_source=True)
    multi_user_app.state.feature_flags = _CallerFactoryOffFlags(
        enabled_features=multi_user_app.state.feature_flags.enabled_features
    )
    flags = multi_user_app.state.feature_flags
    assert Feature.FACTORY in flags.enabled_features
    assert flags.may_be_enabled(Feature.FACTORY) and not flags.enabled(Feature.FACTORY)
    denied = alice["other_session"]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(sa.update(SqlConversation).values(created_at=2, updated_at=2))
        connection.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.id == denied)
            .values(created_at=1, updated_at=1)
        )
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await multi_user_client.get(
            "/v1/sessions",
            params={"order": "asc", "sort_by": "created_at", "limit": 1},
            headers=alice["agent"],
        )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "object": "list",
        "data": [],
        "first_id": denied,
        "last_id": denied,
        "has_more": True,
        "page_boundary": {"id": denied, "created_at": 1, "updated_at": 1},
    }
    assert len(statements) == 26, statements
    assert not any(
        "FROM (SELECT session_permissions.user_id AS user_id" in statement
        for statement in statements
    )

    prefix = "00" + "1" * 18
    forged = prefix + hashlib.sha256(prefix.encode()).hexdigest()[:12]
    stale = await multi_user_client.get(
        "/v1/sessions", params={"after": forged}, headers=alice["agent"]
    )
    assert stale.status_code == 400
    assert (
        stale.content
        == json.dumps(
            {
                "error": {
                    "code": "stale_cursor",
                    "message": (
                        f"pagination cursor {forged!r} no longer exists; "
                        "restart the enumeration without it"
                    ),
                }
            },
            separators=(",", ":"),
        ).encode()
    )


def test_every_route_naming_a_session_carries_the_scope(multi_user_app: FastAPI) -> None:
    """Session routes on any router, websockets included, get the scope dependency."""
    from fastapi.routing import APIWebSocketRoute
    from starlette.routing import Mount

    def routes(items: Any, prefix: str = "") -> Any:
        for route in items:
            if isinstance(original_route(route), Mount):
                # The view's path carries every include prefix; the unwrapped
                # mount's own path does not (see iter_effective_routes).
                yield from routes(original_route(route).routes, prefix + route.path)
            else:
                yield prefix + route.path, route

    # Flatten fastapi 0.162's included-router markers (see iter_effective_routes);
    # each yielded route still exposes its prefix-applied path and, unwrapped,
    # the original route for the class checks below.
    named = [
        (path, route)
        for path, route in routes(iter_effective_routes(multi_user_app.routes))
        if "{session_id}" in path or "{source_id}" in path
    ]
    assert len(named) > 100
    assert any(isinstance(original_route(route), APIWebSocketRoute) for _, route in named)
    unscoped = [
        path
        for path, route in named
        if not any(
            getattr(dependency.call, "__name__", "") == "refuse_other_project_session"
            # Read the dependant from the route view: included routes carry
            # their include-time dependencies there (fastapi 0.162), not on the
            # original route object.
            for dependency in getattr(getattr(route, "dependant", None), "dependencies", [])
        )
    ]
    assert unscoped == []


@pytest.mark.parametrize("caller_on", [True, False], ids=["caller_on", "caller_off"])
async def test_a_persons_requests_never_reach_the_scope(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caller_on: bool,
) -> None:
    """Calls without runner headers skip the scope inline, so the list and session reads
    don't add a trip to a worker thread, even with Factory on."""
    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    if not caller_on:
        multi_user_app.state.feature_flags = _CallerFactoryOffFlags(
            enabled_features=multi_user_app.state.feature_flags.enabled_features
        )

    def unreachable(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("the agent scope ran for a person's request")

    monkeypatch.setattr(AgentSessionScope, "hidden_ids", unreachable)
    monkeypatch.setattr(AgentSessionScope, "source", unreachable)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        assert alice["other_session"] in _listed(await client.get(_LIST, headers=_as_user(ALICE)))
    # With her own flag on, the project ACL adds an owner read for each of the page's two
    # boundary roots and one project read. Off, the list runs main's statements.
    assert len(statements) == (13 if caller_on else 10), statements
    assert (2 if caller_on else 0) == sum(
        "FROM (SELECT session_permissions.user_id AS user_id" in statement
        for statement in statements
    ), statements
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


@pytest.mark.parametrize("moved", [False, True], ids=["confirmation", "concurrent-move"])
async def test_a_capped_runner_confirmation_never_rebinds_or_restarts_a_relay(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    moved: bool,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.db.db_models import SqlSessionPermission, SqlUser
    from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
    from omnigent.server.routes.sessions import routes_core
    from tests._helpers.statements import recorded_statements
    from tests.server.helpers import register_test_runner

    app, client = multi_user_app, multi_user_client
    _set_factory(app, True)
    alice = await _alice_with_two_projects(client, db_uri)
    source = alice["agent"][ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    original = store.get_conversation(source).runner_id
    replacement = "runner_replacement"
    store.set_labels(source, {_TURN_LEVEL_CAP_LABEL: "2"})
    register_test_runner(app, original, owner=ALICE)
    register_test_runner(app, replacement, owner=ALICE)
    posts = []
    binding_writes = []
    owner_queries = []
    owner_access = routes_core.check_session_access

    def checked_owner_access(user_id, session_id, level, permissions, conversations, **kwargs):
        assert isinstance(permissions, SqlAlchemyPermissionStore)
        with recorded_statements(engines=[permissions._engine]) as statements:
            allowed = owner_access(
                user_id, session_id, level, permissions, conversations, **kwargs
            )
        permission_queries = [
            statement
            for statement in statements
            if SqlUser.__tablename__ in statement
            or SqlSessionPermission.__tablename__ in statement
        ]
        assert permission_queries, (
            "The authenticated owner check must exercise the real permission store"
        )
        owner_queries.append(permission_queries)
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise AssertionError("The handler's permission-store SQL ran on the event loop")
        return allowed

    monkeypatch.setattr(routes_core, "check_session_access", checked_owner_access)
    replace_runner_id = SqlAlchemyConversationStore.replace_runner_id

    def record_binding_write(conversations, session_id, runner_id, **kwargs):
        if session_id == source:
            binding_writes.append(runner_id)
        return replace_runner_id(conversations, session_id, runner_id, **kwargs)

    monkeypatch.setattr(SqlAlchemyConversationStore, "replace_runner_id", record_binding_write)

    def accept(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
        return httpx.Response(200, json={"status": "idle"})

    relay = AsyncMock()
    require = AgentSessionScope.require
    checked = []

    def check_then_move(scope, connection, session_id, operation="change", **kwargs):
        require(scope, connection, session_id, operation, **kwargs)
        if (
            session_id == source
            and operation == "change"
            and connection.scope.get("method") == "PATCH"
        ):
            checked.append(True)
            if moved:
                store.replace_runner_id(source, replacement)

    monkeypatch.setattr(AgentSessionScope, "require", check_then_move)
    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", relay)
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(accept), base_url="http://runner"
    ) as runner:
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=runner)
        )
        response = await client.patch(
            f"/v1/sessions/{source}?include_usage=false",
            headers=_token_only(alice["agent"]),
            json={"runner_id": original},
        )
        assert checked == [True]
        assert len(owner_queries) == 1
        assert response.status_code == (409 if moved else 200), response.text
        assert store.get_conversation(source).runner_id == (replacement if moved else original)
        assert binding_writes == ([replacement] if moved else [])
        assert posts == []
        relay.assert_not_awaited()
        # The owner in person still uses the ordinary binding operation.
        owner_binding = original if moved else replacement
        owned = await client.patch(
            f"/v1/sessions/{source}?include_usage=false",
            headers=_as_user(ALICE),
            json={"runner_id": owner_binding},
        )
        assert owned.status_code == 200, owned.text
        assert len(owner_queries) == 2
        assert store.get_conversation(source).runner_id == owner_binding
        assert "/v1/sessions" in posts


@pytest.mark.parametrize(
    "owner_enabled,caller_enabled",
    [(True, False), (False, True)],
    ids=["owner_on", "owner_off"],
)
async def test_shared_boundary_owner_controls_private_cursor(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    owner_enabled: bool,
    caller_enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from time import time

    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine
    from omnigent.runner.tool_dispatch import _encode_discovery_cursor, execute_tool
    from omnigent.util.uuid import uuid_to_bytes
    from tests._helpers.statements import is_write_statement

    enabled_owners = set()
    if owner_enabled:
        enabled_owners.add(BOB)
    if caller_enabled:
        enabled_owners.add(ALICE)

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return (
                user_id in enabled_owners
                if feature is Feature.FACTORY
                else super().enabled_for(feature, user_id)
            )

    _set_factory(multi_user_app, True)
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri, factory_source=True)
    first, hidden, last = (alice[key] for key in ("own_session", "other_session", "started"))
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.revoke(ALICE, hidden)
    permissions.grant(BOB, hidden, LEVEL_OWNER)
    permissions.grant(ALICE, hidden, LEVEL_READ)
    with get_or_create_engine(db_uri).begin() as connection:
        for position, session_id in enumerate((first, hidden, last), 1):
            connection.execute(
                sa.update(SqlConversation)
                .where(SqlConversation.id == session_id)
                .values(title="Owner selection", created_at=position, updated_at=position)
            )
    multi_user_app.state.feature_flags = OwnerFlags(
        enabled_features=multi_user_app.state.feature_flags.enabled_features
    )
    params = {
        "order": "asc",
        "sort_by": "created_at",
        "limit": 1,
        "search_query": "Owner selection",
        "search_scope": "title",
    }
    extra_grantees = [f"reader-{index}@example.com" for index in range(100)]
    for grantee in extra_grantees:
        permissions.grant(grantee, hidden, LEVEL_READ)
    grant_reads: list[tuple[str, tuple[Any, ...]]] = []
    hidden_key = uuid_to_bytes(hidden)

    def record_grant_read(
        _connection: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any
    ) -> None:
        if "FROM session_permissions" in statement and hidden_key in parameters:
            grant_reads.append((statement, parameters))

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_grant_read)
    try:
        with recorded_statements(db_uri, own_work_only=True) as statements:
            overflow = await client.get(
                "/v1/sessions", params={**params, "after": first}, headers=alice["agent"]
            )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_grant_read)
    assert overflow.status_code == 200, overflow.text
    assert len(statements) == 37, statements
    assert len(grant_reads) == 2, grant_reads
    (probe_sql, _), (enrichment_sql, enrichment_parameters) = grant_reads
    assert "LIMIT" in probe_sql and "NOT IN" not in probe_sql
    assert "NOT IN" not in enrichment_sql
    assert "session_permissions.user_id > ?" in enrichment_sql
    assert len(enrichment_parameters) == 4, enrichment_parameters
    assert enrichment_parameters[-2:] == (
        hidden_key,
        sorted([ALICE, BOB, *extra_grantees])[100],
    )
    overflow_page = overflow.json()
    assert overflow_page["data"] == [] and overflow_page["has_more"] is True
    assert hidden not in overflow.text and overflow_page["page_boundary"] is None
    for direction, field, expected in (
        ("after", "last_id", last),
        ("before", "first_id", first),
    ):
        assert _listed(
            await client.get(
                "/v1/sessions",
                params={**params, direction: overflow_page[field]},
                headers=alice["agent"],
            )
        ) == {expected}
    for grantee in extra_grantees:
        permissions.revoke(grantee, hidden)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await client.get(
            "/v1/sessions", params={**params, "after": first}, headers=alice["agent"]
        )
    assert response.status_code == 200, response.text
    page = response.json()
    if not owner_enabled:
        assert page == {
            "object": "list",
            "data": [],
            "first_id": hidden,
            "last_id": hidden,
            "has_more": True,
            "page_boundary": {"id": hidden, "created_at": 2, "updated_at": 2},
        }
        assert not any(map(is_write_statement, statements))
        return
    assert hidden not in response.text and page["page_boundary"] is None
    assert any(map(is_write_statement, statements))
    following = {**params, "after": page["last_id"]}
    assert _listed(await client.get("/v1/sessions", params=following, headers=alice["agent"])) == {
        last
    }
    backward = await client.get(
        "/v1/sessions", params={**params, "before": page["first_id"]}, headers=alice["agent"]
    )
    assert _listed(backward) == {first}
    enabled_owners.remove(BOB)
    with recorded_statements(db_uri, own_work_only=True) as statements:
        off = await client.get(
            "/v1/sessions", params={**params, "after": first}, headers=alice["agent"]
        )
    assert off.status_code == 200, off.text
    assert off.json() == {
        "object": "list",
        "data": [],
        "first_id": hidden,
        "last_id": hidden,
        "has_more": True,
        "page_boundary": {"id": hidden, "created_at": 2, "updated_at": 2},
    }
    assert not any(map(is_write_statement, statements))
    disabled = await client.get("/v1/sessions", params=following, headers=alice["agent"])
    assert disabled.status_code == 400 and hidden not in disabled.text
    enabled_owners.add(BOB)
    cursor_store = multi_user_app.state.user_settings_store
    cursor = _encode_discovery_cursor(
        "sys_session_list", {"agent_name": None}, {"sessions": ("at", page["last_id"])}
    )
    assert cursor is not None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=multi_user_app),
        base_url="http://example.com",
        headers=alice["agent"],
    ) as runner_client:
        for failure in ("factory_off", "store_unavailable", "evicted"):
            with monkeypatch.context() as fault:
                if failure == "factory_off":
                    fault.setattr(
                        multi_user_app.state,
                        "feature_flags",
                        _CallerFactoryOffFlags(
                            enabled_features=multi_user_app.state.feature_flags.enabled_features
                        ),
                    )
                elif failure == "store_unavailable":
                    fault.setattr(multi_user_app.state, "user_settings_store", None)
                else:
                    # Fill every slot at a later age so the issued position is overwritten.
                    with monkeypatch.context() as clock:
                        saved_at = time() + 1
                        clock.setattr("time.time", lambda saved_at=saved_at: saved_at)
                        for _ in range(64):
                            cursor_store.save_session_list_cursors(
                                user_id=ALICE, query="replacement", before=None, after=last
                            )
                stale = await client.get("/v1/sessions", params=following, headers=alice["agent"])
                assert stale.status_code == 400 and hidden not in stale.text
                if failure == "evicted":
                    assert stale.json()["error"]["details"] == {"private_cursor": True}
                else:
                    assert (
                        stale.content
                        == json.dumps(
                            {
                                "error": {
                                    "code": "stale_cursor",
                                    "message": (
                                        f"pagination cursor {page['last_id']!r} no longer exists; "
                                        "restart the enumeration without it"
                                    ),
                                }
                            },
                            separators=(",", ":"),
                        ).encode()
                    )
                rejected = json.loads(
                    await execute_tool(
                        tool_name="sys_session_list",
                        arguments=json.dumps({"limit": 1, "cursor": cursor}),
                        server_client=runner_client,
                        conversation_id=alice["agent"][ORCHESTRATION_SOURCE_HEADER],
                    )
                )
                assert rejected == {
                    "error": (
                        "sys_session_list: this listing's position expired; "
                        "list again without a cursor."
                    ),
                    "code": "stale_cursor",
                }, failure
                restarted = json.loads(
                    await execute_tool(
                        tool_name="sys_session_list",
                        arguments=json.dumps({"limit": 1}),
                        server_client=runner_client,
                        conversation_id=alice["agent"][ORCHESTRATION_SOURCE_HEADER],
                    )
                )
                assert "error" not in restarted and "sessions" in restarted, restarted
                assert restarted["page"]["next_cursor"] != cursor, restarted
    _, other_caller_token = cursor_store.save_session_list_cursors(
        user_id=BOB, query="other-caller", before=None, after=hidden
    )
    other_caller = await client.get(
        "/v1/sessions",
        params={**params, "after": other_caller_token},
        headers=alice["agent"],
    )
    assert other_caller.status_code == 400 and hidden not in other_caller.text
    assert other_caller.json()["error"]["details"] == {"private_cursor": True}
    multi_user_app.state.user_settings_store = None
    with recorded_statements(db_uri, own_work_only=True) as statements:
        unavailable = await client.get(
            "/v1/sessions", params={**params, "after": first}, headers=alice["agent"]
        )
    assert unavailable.status_code == 200 and unavailable.json() == off.json()
    assert not any(map(is_write_statement, statements))


@pytest.mark.parametrize("root_enabled", [True, False], ids=["root_on", "root_off"])
@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_agent_scope_private_cursor_traversal_and_live_owner_gate(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    order: str,
    root_enabled: bool,
) -> None:
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine
    from omnigent.util.uuid import uuid_to_bytes
    from tests._helpers.statements import is_write_statement

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri, factory_source=True)
    first, hidden, last = (alice[key] for key in ("own_session", "other_session", "started"))
    permissions = SqlAlchemyPermissionStore(db_uri)
    for session_id in (first, hidden, last):
        permissions.grant(BOB, session_id, LEVEL_READ)
    with get_or_create_engine(db_uri).begin() as connection:
        for index, session_id in enumerate((first, hidden, last), 1):
            position = index if order == "asc" else 4 - index
            connection.execute(
                sa.update(SqlConversation)
                .where(SqlConversation.id == session_id)
                .values(title="Cursor selection", created_at=position, updated_at=position)
            )
    params = {
        "order": order,
        "sort_by": "created_at",
        "limit": 1,
        "search_query": "Cursor selection",
        "search_scope": "title",
    }
    client = multi_user_client
    headers = alice["agent"]
    with recorded_statements(db_uri, own_work_only=True) as statements:
        page = await client.get("/v1/sessions", params=params, headers=headers)
    assert _listed(page) == {first}
    # Alice's flag is on and Bob holds grants on her filed rows: one project ACL read.
    assert len(statements) == 24, statements
    with recorded_statements(db_uri, own_work_only=True) as statements:
        denied = await client.get(
            "/v1/sessions", params={**params, "after": first}, headers=headers
        )
    assert denied.status_code == 200, denied.text
    forward = denied.json()
    assert forward["data"] == [] and forward["has_more"] is True
    assert hidden not in denied.text and forward["page_boundary"] is None
    assert len(forward["last_id"]) == 32
    assert any(map(is_write_statement, statements))
    following = {**params, "after": forward["last_id"]}
    with recorded_statements(db_uri, own_work_only=True) as statements:
        continuation = await client.get("/v1/sessions", params=following, headers=headers)
    assert _listed(continuation) == {last}
    assert len(statements) == 36, statements
    for changed, caller in (
        (following, _as_user(BOB)),
        ({**following, "order": "desc" if order == "asc" else "asc"}, headers),
        ({**params, "before": forward["last_id"]}, headers),
    ):
        invalid = await client.get("/v1/sessions", params=changed, headers=caller)
        assert invalid.status_code == 400 and hidden not in invalid.text
        # Bob's own flag is on, so his list resolves private cursors too.
        assert invalid.json()["error"]["details"] == {"private_cursor": True}
    flags = multi_user_app.state.feature_flags
    multi_user_app.state.feature_flags = _CallerFactoryOffFlags(
        enabled_features=flags.enabled_features
    )
    invalid = await client.get("/v1/sessions", params=following, headers=_as_user(BOB))
    multi_user_app.state.feature_flags = flags
    # Off, his list keeps main's plain stale cursor.
    assert invalid.status_code == 400 and hidden not in invalid.text
    assert "details" not in invalid.json()["error"]

    # Side chats disappear before agent scope, so their boundary rows must be checked too.
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(hidden, {"omnigent.side_chat": "1"})
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversation).where(SqlConversation.id == first).values(title="Outside")
        )
    with recorded_statements(db_uri, own_work_only=True) as statements:
        side = await client.get("/v1/sessions", params={**params, "before": last}, headers=headers)
    assert side.status_code == 200, side.text
    assert side.json()["data"] == [] and hidden not in side.text
    grant_reads = [
        statement
        for statement in statements
        if "FROM session_permissions" in statement
        and "session_permissions.conversation_id IN (" in statement
        and "SELECT session_permissions.workspace_id" in statement
    ]
    assert grant_reads == []
    assert len(statements) == 33, statements
    store.delete_label(hidden, "omnigent.side_chat")
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.id == first)
            .values(title="Cursor selection")
        )

    SqlAlchemyPermissionStore(db_uri).revoke(ALICE, hidden)
    stale = await client.get("/v1/sessions", params=following, headers=headers)
    assert stale.status_code == 400 and hidden not in stale.text
    assert stale.json()["error"]["details"] == {"private_cursor": True}

    child = _session(
        db_uri,
        store.get_conversation(first).agent_id,
        parent_conversation_id=first,
        title="Child selection",
    )
    permissions.revoke(ALICE, child)
    permissions.grant(BOB, child, LEVEL_OWNER)
    permissions.grant(ALICE, child, LEVEL_READ)
    children = await client.get(
        "/v1/sessions",
        params={**params, "kind": "any", "search_query": "Child selection"},
        headers=headers,
    )
    assert _listed(children) == {child}
    assert page.json()["data"][0]["permission_level"] == LEVEL_OWNER
    # With Alice's flag on, the child follows the project ACL of its root, which she owns.
    assert children.json()["data"][0]["permission_level"] == LEVEL_OWNER

    root_key = uuid_to_bytes(first)
    grant_reads: list[str] = []

    def record_root_grant_read(
        _connection: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any
    ) -> None:
        if "FROM session_permissions" in statement and root_key in parameters:
            grant_reads.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_root_grant_read)
    try:
        raw_child = await client.get(
            "/v1/sessions",
            params={
                **params,
                "kind": "any",
                "order": "asc",
                "after": first,
                "search_query": "Child selection",
            },
            headers=headers,
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_root_grant_read)
    assert _listed(raw_child) == {child}
    assert len(grant_reads) == 1, grant_reads
    assert "LIMIT" in grant_reads[0], grant_reads

    enabled_owners = {ALICE if root_enabled else BOB}

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return (
                user_id in enabled_owners
                if feature is Feature.FACTORY
                else super().enabled_for(feature, user_id)
            )

    multi_user_app.state.feature_flags = OwnerFlags(
        enabled_features=multi_user_app.state.feature_flags.enabled_features
    )
    store.set_conversation_project(first, store.get_conversation(hidden).project_id)
    child_params = {**params, "kind": "any", "search_query": "Child selection"}
    with recorded_statements(db_uri, own_work_only=True) as statements:
        private_child = await client.get("/v1/sessions", params=child_params, headers=headers)
    assert private_child.status_code == 200, private_child.text
    child_page = private_child.json()
    if not root_enabled:
        child_row = store.get_conversation(child)
        assert child_page == {
            "object": "list",
            "data": [],
            "first_id": child,
            "last_id": child,
            "has_more": False,
            "page_boundary": {
                "id": child,
                "created_at": child_row.created_at,
                "updated_at": child_row.updated_at,
            },
        }
        assert not any(map(is_write_statement, statements))
        return
    assert any(map(is_write_statement, statements))
    assert child_page["data"] == [] and child not in private_child.text
    assert child_page["page_boundary"] is None
    assert len(child_page["last_id"]) == 32
    child_continuation = {**child_params, "after": child_page["last_id"]}
    assert (
        _listed(await client.get("/v1/sessions", params=child_continuation, headers=headers))
        == set()
    )
    enabled_owners.remove(ALICE)
    enabled_owners.add(BOB)
    disabled = await client.get("/v1/sessions", params=child_continuation, headers=headers)
    assert disabled.status_code == 400 and child not in disabled.text
    assert disabled.json()["error"]["details"] == {"private_cursor": True}


@pytest.mark.parametrize("cursor", ["private", "raw_granted"])
async def test_split_database_cursor_grant_queries(
    runtime_init: None, db_uri: str, tmp_path: Path, cursor: str
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.server.auth import UnifiedAuthProvider
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    store = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path / 'conversations.db'}")
    permissions = SqlAlchemyPermissionStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        permission_store=permissions,
    )
    _set_factory(app, True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://example.com"
    ) as client:
        agent_id = (await create_test_agent(client, user=ALICE))["id"]
        own = await _project_id(client, "Own")
        other = await _project_id(client, "Other")
        SqlAlchemyFactorySettingsStore(db_uri).update(
            own, actor_user_id=ALICE, changes={"enabled": True}
        )
        first, hidden, last = [
            store.create_conversation(agent_id=agent_id, project_id=project_id).id
            for project_id in (own, other, own)
        ]
        for session_id in (first, hidden, last):
            permissions.grant(ALICE, session_id, LEVEL_OWNER)
        runner_token = "cursor-runner-token"
        assert store.set_runner_id(first, token_bound_runner_id(runner_token))
        headers = {
            **_as_user(ALICE),
            RUNNER_TUNNEL_TOKEN_HEADER: runner_token,
            ORCHESTRATION_SOURCE_HEADER: first,
        }
        params = {"order": "asc", "limit": 1}
        if cursor != "private":
            _set_factory(app, False)
            for granted in (True, False):
                if not granted:
                    permissions.revoke(ALICE, first)
                with recorded_statements(
                    engines=[store._engine, store._conv_engine], own_work_only=True
                ) as statements:
                    response = await client.get(
                        "/v1/sessions", params={**params, "after": first}, headers=_as_user(ALICE)
                    )
                assert response.status_code == (400 if not granted else 200)
                if granted:
                    assert _listed(response) == {hidden}
                else:
                    assert (
                        response.content
                        == json.dumps(
                            {
                                "error": {
                                    "code": "stale_cursor",
                                    "message": (
                                        f"pagination cursor {first!r} no longer exists; "
                                        "restart the enumeration without it"
                                    ),
                                }
                            },
                            separators=(",", ":"),
                        ).encode()
                    )
                expected_sequence = [
                    "PRAGMA foreign_keys = ON",
                    "PRAGMA busy_timeout = 20000",
                    "SELECT session_permissions.conversation_id FROM session_permissions "
                    "WHERE session_permissions.workspace_id = ? "
                    "AND session_permissions.user_id = ?",
                    "SELECT session_permissions.conversation_id FROM session_permissions "
                    "WHERE session_permissions.workspace_id = ? "
                    "AND session_permissions.conversation_id = ? "
                    "AND session_permissions.user_id = ?",
                ]
                if granted:
                    expected_sequence.extend(
                        [
                            "PRAGMA foreign_keys = ON",
                            "PRAGMA busy_timeout = 20000",
                            "SELECT conversations.created_at, conversations.rowid "
                            "FROM conversations",
                            "SELECT conversations.workspace_id, conversations.id,",
                            "SELECT conversation_labels.conversation_id AS conversation_id,",
                            "SELECT omnigent_conversation_metadata.workspace_id,",
                            "SELECT users.is_admin FROM users",
                            "SELECT session_permissions.workspace_id,",
                            "SELECT agents.workspace_id,",
                            "SELECT conversations.parent_conversation_id, conversations.id "
                            "FROM conversations",
                            "SELECT omnigent_conversation_metadata.id, "
                            "omnigent_conversation_metadata.pull_requests "
                            "FROM omnigent_conversation_metadata",
                        ]
                    )
                assert len(statements) == len(expected_sequence), statements
                for actual, expected in zip(statements, expected_sequence, strict=True):
                    assert " ".join(actual.split()).startswith(expected), statements
            return
        denied = await client.get(
            "/v1/sessions", params={**params, "after": first}, headers=headers
        )
        assert denied.status_code == 200, denied.text
        assert denied.json()["data"] == [] and hidden not in denied.text
        following = {**params, "after": denied.json()["last_id"]}
        with recorded_statements(
            engines=[store._engine, store._conv_engine], own_work_only=True
        ) as statements:
            continuation = await client.get("/v1/sessions", params=following, headers=headers)
        assert _listed(continuation) == {last}
        grant_enumerations = [
            sql
            for sql in statements
            if "SELECT session_permissions.conversation_id" in sql
            and "FROM session_permissions" in sql
            and "session_permissions.conversation_id =" not in sql
        ]
        assert len(grant_enumerations) == 1, grant_enumerations
        cursor_grant_reads = [
            sql
            for sql in statements
            if "SELECT session_permissions.conversation_id" in sql
            and "FROM session_permissions" in sql
            and "session_permissions.conversation_id =" in sql
        ]
        assert cursor_grant_reads == [], cursor_grant_reads
        assert len(statements) == 42, statements
        permissions.revoke(ALICE, hidden)
        stale = await client.get("/v1/sessions", params=following, headers=headers)
        assert stale.status_code == 400 and hidden not in stale.text
        assert stale.json()["error"]["details"] == {"private_cursor": True}


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_agent_scope_raw_and_private_before_with_tied_times(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    order: str,
) -> None:
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri, factory_source=True)
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(alice["own_session"])
    session_ids = [
        _session(db_uri, source.agent_id, project_id=source.project_id, title="Tied selection")
        for _ in range(6)
    ]
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.id.in_(session_ids))
            .values(created_at=100, updated_at=100)
        )
    params = {
        "order": order,
        "sort_by": "created_at",
        "search_query": "Tied selection",
        "search_scope": "title",
    }
    client = multi_user_client
    full = (await client.get("/v1/sessions", params=params, headers=alice["agent"])).json()["data"]
    previous = await client.get(
        "/v1/sessions",
        params={**params, "limit": 2, "before": full[4]["id"]},
        headers=alice["agent"],
    )
    assert previous.status_code == 200, previous.text
    result = previous.json()
    assert [row["id"] for row in result["data"]] == [row["id"] for row in full[:2]]
    assert result["first_id"] == full[0]["id"] and result["last_id"] == full[1]["id"]
    hidden = full[4]["id"]
    store.set_conversation_project(
        hidden, store.get_conversation(alice["other_session"]).project_id
    )
    denied = await client.get(
        "/v1/sessions",
        params={**params, "limit": 1, "after": full[3]["id"]},
        headers=alice["agent"],
    )
    assert denied.status_code == 200 and hidden not in denied.text
    assert denied.json()["data"] == []
    private_previous = await client.get(
        "/v1/sessions",
        params={**params, "limit": 2, "before": denied.json()["first_id"]},
        headers=alice["agent"],
    )
    assert private_previous.status_code == 200, private_previous.text
    result = private_previous.json()
    assert [row["id"] for row in result["data"]] == [row["id"] for row in full[2:4]]
    assert result["first_id"] == full[2]["id"] and result["last_id"] == full[3]["id"]
    assert result["has_more"] is True
    exhausted = await client.get(
        "/v1/sessions",
        params={**params, "limit": 4, "before": denied.json()["first_id"]},
        headers=alice["agent"],
    )
    assert exhausted.status_code == 200, exhausted.text
    result = exhausted.json()
    assert [row["id"] for row in result["data"]] == [row["id"] for row in full[:4]]
    assert result["first_id"] == full[0]["id"] and result["last_id"] == full[3]["id"]
    assert result["has_more"] is False


async def test_private_cursor_content_search_uses_updated_time_and_worker_fingerprint(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import sys
    from time import time

    import sqlalchemy as sa

    from omnigent.db.db_models import SqlConversation
    from omnigent.db.utils import get_or_create_engine
    from omnigent.entities.conversation import MessageData, NewConversationItem
    from omnigent.server.routes.sessions import routes_core

    _set_factory(multi_user_app, True)
    alice = await _alice_with_two_projects(multi_user_client, db_uri, factory_source=True)
    first, hidden, last = (alice[key] for key in ("own_session", "other_session", "started"))
    query = "kestrel " * 599 + "kestrel!"
    store = SqlAlchemyConversationStore(db_uri)
    for session_id in (first, hidden, last):
        store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="content-search",
                    data=MessageData(role="user", content=[{"type": "input_text", "text": query}]),
                )
            ],
        )
    fingerprint_inputs = []
    fingerprint_chunks = []
    sha256 = hashlib.sha256

    def checked_sha256(data=b"", **kwargs):
        digest = sha256(data, **kwargs)
        if sys._getframe(1).f_code.co_filename != routes_core.__file__:
            return digest
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        fingerprint_inputs.append(data)

        def checked_update(chunk):
            fingerprint_chunks.append(chunk)
            digest.update(chunk)

        return SimpleNamespace(update=checked_update, hexdigest=digest.hexdigest)

    monkeypatch.setattr(hashlib, "sha256", checked_sha256)
    with get_or_create_engine(db_uri).begin() as connection:
        for position, session_id in enumerate((first, hidden, last), 1):
            connection.execute(
                sa.update(SqlConversation)
                .where(SqlConversation.id == session_id)
                .values(
                    title="Updated selection", created_at=4 - position, updated_at=position * 10
                )
            )
    params = {
        "order": "asc",
        "sort_by": "updated_at",
        "limit": 1,
        "search_query": query,
        "search_scope": "content",
    }
    client = multi_user_client
    denied = await client.get(
        "/v1/sessions", params={**params, "after": first}, headers=alice["agent"]
    )
    assert denied.status_code == 200 and hidden not in denied.text
    assert denied.json()["data"] == []
    continuation = await client.get(
        "/v1/sessions",
        params={**params, "after": denied.json()["last_id"]},
        headers=alice["agent"],
    )
    assert _listed(continuation) == {last}

    changed = await client.get(
        "/v1/sessions",
        params={**params, "search_query": query[:-1] + "?", "after": denied.json()["last_id"]},
        headers=alice["agent"],
    )
    assert changed.status_code == 400 and hidden not in changed.text
    assert changed.json()["error"]["details"] == {"private_cursor": True}
    fingerprint_inputs.clear()
    fingerprint_chunks.clear()
    changed_filter = await client.get(
        "/v1/sessions",
        params={**params, "agent_name": "\U0001f642" * 4_097, "after": denied.json()["last_id"]},
        headers=alice["agent"],
    )
    assert changed_filter.status_code == 400 and hidden not in changed_filter.text
    assert changed_filter.json()["error"]["details"] == {"private_cursor": True}
    assert fingerprint_inputs
    assert fingerprint_chunks
    assert all(len(data) < 1024 for data in fingerprint_inputs)
    assert all(len(chunk) <= 16 * 1024 for chunk in fingerprint_chunks)
    expired_at = time() + 901
    with monkeypatch.context() as clock:
        clock.setattr("time.time", lambda: expired_at)
        expired = await client.get(
            "/v1/sessions",
            params={**params, "after": denied.json()["last_id"]},
            headers=alice["agent"],
        )
    assert expired.status_code == 400 and hidden not in expired.text
    assert expired.json()["error"]["details"] == {"private_cursor": True}


async def test_agent_can_read_a_directly_shared_session_in_an_ordinary_project(
    multi_user_app: FastAPI, multi_user_client: httpx.AsyncClient, db_uri: str
) -> None:
    client = multi_user_client
    alice = await _alice_with_two_projects(client, db_uri)
    project = await client.post(
        "/v1/projects", headers=_as_user(BOB), json={"name": "Bob's project"}
    )
    assert project.status_code == 200, project.text
    bob_agent = (await create_test_agent(client, user=BOB))["id"]
    target = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=bob_agent, project_id=project.json()["id"]
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(BOB, target.id, LEVEL_OWNER)
    _set_factory(multi_user_app, True)
    path = f"/v1/sessions/{target.id}"
    assert (await client.get(path, headers=alice["agent"])).status_code == 404
    permissions.grant(ALICE, target.id, LEVEL_READ)
    assert (await client.get(path, headers=alice["agent"])).status_code == 200
    assert target.id in _listed(await client.get(_LIST, headers=alice["agent"]))
    assert (
        await client.patch(path, headers=alice["agent"], json={"title": "Changed"})
    ).status_code == 403


@pytest.fixture
async def answering_runner(monkeypatch: pytest.MonkeyPatch):
    """Stand in for live runners: they accept whatever the server forwards to them."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("omnigent.server.routes.sessions._ensure_runner_relay_ready", AsyncMock())
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={})),
        base_url="http://runner",
    ) as runner:
        monkeypatch.setattr(
            "omnigent.server.routes.sessions._get_runner_client", AsyncMock(return_value=runner)
        )
        yield


async def _native_session(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, *, filed: bool
) -> SimpleNamespace:
    """Alice's session on a registered runner, with the headers its forwarder sends."""
    from tests.server.helpers import register_test_runner

    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    project = await _project_id(client, "Ordinary") if filed else None
    session = _session(db_uri, agent_id, project_id=project)
    token = _bind_runner(db_uri, session)
    runner_id = token_bound_runner_id(token[RUNNER_TUNNEL_TOKEN_HEADER])
    register_test_runner(app, runner_id, owner=ALICE)
    return SimpleNamespace(
        agent_id=agent_id,
        project=project,
        session=session,
        runner_id=runner_id,
        headers={**_as_user(ALICE), **token},
    )


def _notice(text: str) -> dict[str, Any]:
    return {
        "type": "external_conversation_item",
        "data": {
            "item_type": "message",
            "item_data": {
                "role": "assistant",
                "agent": "codex-native-ui",
                "content": [{"type": "output_text", "text": text}],
            },
        },
    }


@pytest.mark.parametrize("filed", [False, True], ids=["unfiled", "ordinary-project"])
async def test_a_native_clear_rotates_an_ordinary_session_while_factory_is_on(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    answering_runner: None,
    filed: bool,
) -> None:
    """A forwarder's `/clear`: a fresh session takes the runner, and the old one hears it ended."""
    client = multi_user_client
    native = await _native_session(multi_user_app, client, db_uri, filed=filed)
    _set_factory(multi_user_app, True)
    store = SqlAlchemyConversationStore(db_uri)

    body: dict[str, Any] = {"agent_id": native.agent_id}
    if native.project:
        body |= {"project_id": native.project, "workspace": None, "git": None}
    created = await client.post("/v1/sessions", headers=native.headers, json=body)
    assert created.status_code == 201, created.text
    replacement = created.json()["id"]
    bound = await client.patch(
        f"/v1/sessions/{replacement}", headers=native.headers, json={"runner_id": native.runner_id}
    )
    assert bound.status_code == 200, bound.text
    released = await client.patch(
        f"/v1/sessions/{native.session}", headers=native.headers, json={"runner_id": ""}
    )
    assert released.status_code == 200, released.text
    assert store.get_conversation(replacement).runner_id == native.runner_id
    assert store.get_conversation(replacement).project_id == native.project
    assert store.get_conversation(native.session).runner_id is None

    # The runner no longer hosts the old session, and still closes it out.
    for event in (
        {"type": "external_session_status", "data": {"status": "idle"}},
        _notice("Continue in the new chat."),
        {"type": "external_session_superseded", "data": {"target_conversation_id": replacement}},
    ):
        sent = await client.post(
            f"/v1/sessions/{native.session}/events", headers=native.headers, json=event
        )
        assert sent.status_code == 202, (event["type"], sent.text)
    items = await client.get(f"/v1/sessions/{native.session}/items", headers=_as_user(ALICE))
    assert "Continue in the new chat." in items.text


async def test_a_resumed_sessions_runner_reports_for_an_earlier_subagent(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    answering_runner: None,
) -> None:
    """A sub-agent keeps the runner it was created under; its session's next runner reports."""
    from tests.server.helpers import register_test_runner

    client = multi_user_client
    native = await _native_session(multi_user_app, client, db_uri, filed=True)
    _set_factory(multi_user_app, True)
    store = SqlAlchemyConversationStore(db_uri)
    started = await client.post(
        f"/v1/sessions/{native.session}/events",
        headers=native.headers,
        json={"type": "external_codex_subagent_start", "data": {"thread_id": "thread-child"}},
    )
    assert started.status_code == 202, started.text
    child = started.json()["child_session_id"]

    next_token = "runner-token-after-a-restart"
    next_runner_id = token_bound_runner_id(next_token)
    register_test_runner(multi_user_app, next_runner_id, owner=ALICE)
    store.replace_runner_id(native.session, next_runner_id)
    assert store.get_conversation(child).runner_id == native.runner_id
    next_runner = {**_as_user(ALICE), RUNNER_TUNNEL_TOKEN_HEADER: next_token}
    for event in (
        {"type": "external_session_status", "data": {"status": "running"}},
        _notice("Sub-agent result."),
    ):
        sent = await client.post(f"/v1/sessions/{child}/events", headers=next_runner, json=event)
        assert sent.status_code == 202, (event["type"], sent.text)
    items = await client.get(f"/v1/sessions/{child}/items", headers=_as_user(ALICE))
    assert "Sub-agent result." in items.text


async def test_agent_costs_pages_a_2001_session_tree_within_d1_bind_limit(
    multi_user_app: FastAPI,
    multi_user_client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1 bind-limit batches preserve all costs across three tree pages."""
    from sqlalchemy import event, insert

    from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
    from omnigent.db.enum_codecs import encode_conversation_kind

    store = SqlAlchemyConversationStore(db_uri)
    if store._conv_engine.dialect.name != "sqlite":
        pytest.skip("D1 dialect simulation requires SQLite")
    client = multi_user_client
    agent_id = (await create_test_agent(client, user=ALICE))["id"]
    project_id = await _project_id(client, "Costs")
    parent_id = _session(db_uri, agent_id, project_id=project_id)
    headers = {
        **_as_user(ALICE),
        **_bind_runner(db_uri, parent_id),
        ORCHESTRATION_SOURCE_HEADER: parent_id,
    }
    store.set_session_usage(parent_id, {"total_cost_usd": 1.0})
    child_ids = [f"{index + 1:032x}" for index in range(2000)]
    with store._conv_engine.begin() as connection:
        connection.execute(
            insert(SqlConversation),
            [
                {
                    "workspace_id": 0,
                    "id": child_id,
                    "root_conversation_id": parent_id,
                    "parent_conversation_id": parent_id,
                    "created_at": 1000 + index,
                    "updated_at": 1000 + index,
                    "title": f"worker:{index}",
                    "next_position": 0,
                    "archived": False,
                }
                for index, child_id in enumerate(child_ids)
            ],
        )
    with store._engine.begin() as connection:
        connection.execute(
            insert(SqlConversationMetadata),
            [
                {
                    "workspace_id": 0,
                    "id": child_id,
                    "kind": encode_conversation_kind("sub_agent"),
                    "session_usage": json.dumps({"total_cost_usd": 1.0}),
                }
                for child_id in child_ids
            ],
        )
    multi_user_app.state.feature_flags = resolve_feature_flags(
        {"OMNIGENT_FEATURES": "factory,bounded_store_reads"}
    )
    engines = list(dict.fromkeys([store._conv_engine, store._engine]))
    pages: list[dict[str, Any]] = []
    statements: list[tuple[str, Any]] = []

    def capture(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_args: Any) -> None:
        statements.append((statement, parameters))

    for engine in engines:
        event.listen(engine, "before_cursor_execute", capture)
    try:
        with monkeypatch.context() as d1:
            for engine in engines:
                d1.setattr(engine.dialect, "name", "cloudflare_d1")
            while not pages or pages[-1]["has_more"]:
                response = await client.get(
                    f"/v1/sessions/{parent_id}/agent_costs",
                    headers=headers,
                    params={
                        "limit": 1000,
                        **({"after": pages[-1]["last_id"]} if pages else {}),
                    },
                )
                assert response.status_code == 200, response.text
                pages.append(response.json())
                assert len(pages) <= 3
    finally:
        for engine in engines:
            event.remove(engine, "before_cursor_execute", capture)
    rows = [row for page in pages for row in page["data"]]
    assert [len(page["data"]) for page in pages] == [1000, 1000, 1]
    assert len(rows) == 2001
    assert {row["id"]: row["cost_usd"] for row in rows} == {
        parent_id: 2001.0,
        **dict.fromkeys(child_ids, 1.0),
    }
    assert statements and all(len(parameters) <= 100 for _, parameters in statements), [
        (statement, len(parameters))
        for statement, parameters in statements
        if len(parameters) > 100
    ]
