"""Correctness checks for the session-scope cache's label projection."""

from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.requests import Request

from omnigent.factory.access import FactoryAccess, require_project
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.runner import create_runner_app
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
from omnigent.server.agent_session_scope import (
    _EVENT_ANCESTRY_KEY,
    _SOURCE_ROWS_SCOPE_KEY,
    AUTOMATION_SOURCE_LABEL_KEYS,
    SESSION_SCOPE_LABEL_KEYS,
)
from omnigent.server.auth import LEVEL_MANAGE
from omnigent.server.routes._agent_origin import require_agent_origin
from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
from omnigent.stores.conversation_store import (
    CREATED_BY_SESSION_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from tests._helpers.statements import recorded_statements
from tests.server.helpers import register_test_runner
from tests.server.routes.test_factory_identity_sessions import (
    _agent_in,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)
from tests.server.test_factory_session_interrupt import _board
from tests.server.test_factory_tools import _rpc

pytestmark = pytest.mark.asyncio


def _request(app: Any, headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "app": app,
            "headers": [(key.lower().encode(), value.encode()) for key, value in headers.items()],
            "client": ("192.0.2.10", 12345),
        }
    )


def _verify(request: Request, *, extra_label_keys: tuple[str, ...] = ()) -> None:
    app = request.app
    require_agent_origin(
        request,
        action="Session changes",
        owner=app.state.mcp_registry_auth.get_user_id(request),
        auth_provider=app.state.mcp_registry_auth,
        conversation_store=app.state.factory.conversation_store,
        permission_store=app.state.permission_store,
        required=True,
        extra_label_keys=extra_label_keys,
    )


async def test_scope_cache_keeps_labels_across_every_entry_path(client_for: Any, db_uri: str):
    client, project, headers = await _board(client_for, db_uri)
    app = client._transport.app
    store = app.state.factory.conversation_store
    scope = app.state.agent_session_scope
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    parent = _agent_in(db_uri, project)[ORCHESTRATION_SOURCE_HEADER]
    child = _agent_in(db_uri, project, parent_session_id=parent)[ORCHESTRATION_SOURCE_HEADER]
    expected = {}
    for session_id in (parent, child, source):
        labels = {
            CREATED_BY_SESSION_LABEL_KEY: parent if session_id != parent else "",
            SIDE_CHAT_SOURCE_LABEL_KEY: parent if session_id == source else "",
            _TURN_LEVEL_CAP_LABEL: str(LEVEL_MANAGE),
            PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
            ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1",
        }
        assert set(labels) == set(SESSION_SCOPE_LABEL_KEYS)
        store.set_labels(session_id, labels)
        expected[session_id] = labels
    store.set_labels(source, {"example.extra": "included"})

    def assert_rows(cache, ids):
        assert set(cache) == set(ids)
        for session_id, row in cache.items():
            assert row is not None
            assert {key: row.labels[key] for key in SESSION_SCOPE_LABEL_KEYS} == expected[
                session_id
            ]

    cache = {}
    assert scope.filed_project(child, cache=cache) == (True, project)
    assert_rows(cache, (child, parent))
    cache = {}
    assert scope.filed_projects({child, source}, cache=cache) == {
        child: (True, project),
        source: (True, project),
    }
    assert_rows(cache, (child, parent, source))

    # Origin resolution and repeated source() copies populate real caches.
    for origin in ("named", "token-only", "automation", "verified"):
        request = _request(
            app,
            {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}
            if origin == "token-only"
            else headers,
        )
        if origin == "automation":
            scope.automation_origin(request)
        if origin == "verified":
            with recorded_statements(db_uri) as reads:
                _verify(request, extra_label_keys=("example.extra",))
            assert sum("FROM conversations" in sql for sql in reads) == 1
            assert request.state.verified_agent_origin.source.labels["example.extra"] == "included"
        cache = {}
        scope.require(request, child, cache=cache)
        assert_rows(cache, (child, parent, source))
        role = app.state.factory.identities.get_identity(
            project, cache[source].labels[PROJECT_IDENTITY_LABEL_KEY]
        )
        assert role is not None and role.active_session_id == source
        copied = {}
        with recorded_statements(db_uri) as repeated:
            assert scope.source(request, copied).sessions == ((source, project),)
        assert repeated == []
        assert_rows(copied, (source,))
        assert_rows(request.scope[_SOURCE_ROWS_SCOPE_KEY], (source,))
        target_cache = {}
        assert (
            scope.require_automation(
                request,
                child,
                cache=target_cache,
                load_session=partial(store.get_conversation, label_keys=SESSION_SCOPE_LABEL_KEYS),
            )
            is True
        )
        assert_rows(target_cache, (child, parent, source))


@pytest.mark.parametrize("resolve_automation", [False, True], ids=["direct", "automation-origin"])
async def test_verified_role_keeps_its_new_session_automation_grant(
    client_for: Any, db_uri: str, resolve_automation: bool
):
    client, project_id, headers = await _board(client_for, db_uri)
    app = client._transport.app
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    scope = app.state.agent_session_scope
    request = _request(app, headers)
    _verify(request)
    if resolve_automation:
        origin = scope.automation_origin(request)
        loaded = app.state.factory.conversation_store.get_conversation(
            source, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
        )
        assert origin.source.labels == loaded.labels
    project = app.state.factory.project(project_id)
    with recorded_statements(db_uri) as reads:
        assert (
            scope.require_automation(
                request, None, project_id, session_mode="new", automation_project=project
            )
            is True
        )
    assert not any("FROM conversations" in sql for sql in reads)


async def test_factory_interrupt_keeps_role_labels_in_ancestry(
    client_for: Any, db_uri: str, tmp_path: Path
):
    client, project, headers = await _board(client_for, db_uri)
    app = client._transport.app
    store = app.state.factory.conversation_store
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    creator = _agent_in(db_uri, project)[ORCHESTRATION_SOURCE_HEADER]
    labels = {
        PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1",
        CREATED_BY_SESSION_LABEL_KEY: creator,
    }
    store.set_labels(source, labels)
    target = _agent_in(db_uri, project)[ORCHESTRATION_SOURCE_HEADER]
    runner_id = store.get_conversation(target).runner_id
    manager = HarnessProcessManager(tmp_parent=tmp_path / "harnesses")
    await manager.start()
    runner_app = create_runner_app(server_client=client, process_manager=manager)
    ancestry = {}
    access = FactoryAccess(app.state.mcp_registry_auth, store, app.state.permission_store)

    async def observe(scope, receive, send):
        scope["app"] = app
        scope[_EVENT_ANCESTRY_KEY] = ancestry
        await require_project(Request(scope), project, access)
        await app(scope, receive, send)

    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=runner_app), base_url="http://runner"
            ) as runner,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observe),
                base_url="http://test",
                headers={ORCHESTRATION_SOURCE_HEADER: source},
            ) as observed,
        ):
            app.state.runner_router._clients[runner_id] = runner
            register_test_runner(app, runner_id, harnesses=["claude-sdk"])
            response = await _rpc(
                observed,
                headers,
                "tools/call",
                {"name": "session_interrupt", "arguments": {"session_id": target}},
            )
            assert response.status_code == 200, response.text
            assert not response.json()["result"].get("isError"), response.text
        assert source in ancestry and target in ancestry
        assert {key: ancestry[source].labels[key] for key in labels} == labels
    finally:
        app.state.runner_router._clients.pop(runner_id, None)
        await manager.shutdown()
