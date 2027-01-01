"""The calling session's source row keeps the role labels the session-scope checks read.

The Factory-tool interrupt path caches this row.
"""

from functools import partial
from typing import Any

import pytest
from starlette.requests import Request

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.agent_session_scope import (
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
from tests.server.routes.test_factory_identity_sessions import (
    _agent_in,
)
from tests.server.routes.test_factory_identity_sessions import (
    client_for as client_for,
)
from tests.server.test_factory_session_interrupt import _board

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


@pytest.mark.parametrize("origin", ["verified", "automation"], ids=["verified", "automation"])
async def test_origin_keeps_scope_cache_labels(client_for: Any, db_uri: str, origin: str):
    assert set(SESSION_SCOPE_LABEL_KEYS) <= set(AUTOMATION_SOURCE_LABEL_KEYS)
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

    request = _request(app, headers)
    if origin == "verified":
        with recorded_statements(db_uri) as reads:
            _verify(request, extra_label_keys=("example.extra",))
        assert sum("FROM conversations" in sql for sql in reads) == 1
        assert request.state.verified_agent_origin.source.labels["example.extra"] == "included"
    else:
        scope.automation_origin(request)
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


async def test_verified_role_keeps_its_new_session_automation_grant(client_for: Any, db_uri: str):
    client, project_id, headers = await _board(client_for, db_uri)
    app = client._transport.app
    source = headers[ORCHESTRATION_SOURCE_HEADER]
    scope = app.state.agent_session_scope
    request = _request(app, headers)
    _verify(request)
    loaded = app.state.factory.conversation_store.get_conversation(
        source, label_keys=AUTOMATION_SOURCE_LABEL_KEYS
    )
    project = app.state.factory.project(project_id)
    with recorded_statements(db_uri) as reads:
        origin = scope.automation_origin(request)
        assert origin.source.labels == loaded.labels
        assert (
            scope.require_automation(
                request, None, project_id, session_mode="new", automation_project=project
            )
            is True
        )
    assert not any("FROM conversations" in sql for sql in reads)
