"""The file write routes refuse a non-owner's change to harness configuration while gated."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities import Conversation
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes.sessions import routes_resources
from omnigent.server.routes.sessions.routes_resources import (
    executable_config_write_level,
    names_executable_config,
    record_executable_config_write_by_non_owner,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_sessions_permissions import (
    _create_session_as,
    _grant_permission,
)

OWNER = "owner-a"
EDITOR = "editor-b"
GATED_PATH = ".claude/settings.local.json"
WORKSPACE_PATH = "src/app.py"


def test_names_and_levels() -> None:
    assert names_executable_config(GATED_PATH)
    assert not names_executable_config(WORKSPACE_PATH)
    assert executable_config_write_level(GATED_PATH, LEVEL_EDIT, enforced=False) == LEVEL_EDIT
    assert executable_config_write_level(GATED_PATH, LEVEL_EDIT, enforced=True) > LEVEL_EDIT
    assert executable_config_write_level(WORKSPACE_PATH, LEVEL_EDIT, enforced=True) == LEVEL_EDIT


def test_feature_is_off_by_default_and_enabled_by_name() -> None:
    from omnigent.server.feature_flags import resolve_feature_flags

    assert not resolve_feature_flags({}).enabled(Feature.OWNER_ONLY_EXECUTABLE_CONFIG_WRITES)
    enabled = resolve_feature_flags({"OMNIGENT_FEATURES": "owner_only_executable_config_writes"})
    assert enabled.enabled(Feature.OWNER_ONLY_EXECUTABLE_CONFIG_WRITES)


def test_would_refuse_log_names_the_entry(caplog: pytest.LogCaptureFixture) -> None:
    from omnigent.server.routes.sessions import routes_resources

    with caplog.at_level("WARNING", logger=routes_resources._logger.name):
        record_executable_config_write_by_non_owner("PUT", "sess_1", "default", ".claude")
    [message] = [record.getMessage() for record in caplog.records]
    assert "owner_only_executable_config_writes would refuse" in message
    for part in ("PUT", "sess_1", "'.claude'", "default"):
        assert part in message


@pytest.fixture()
def auth_app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """The permission-enabled app with the owner-only harness configuration gate on."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        comment_store=SqlAlchemyCommentStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
        feature_flags=FeatureFlags(frozenset({Feature.OWNER_ONLY_EXECUTABLE_CONFIG_WRITES})),
    )


async def _shared_session(client: httpx.AsyncClient) -> str:
    agent = await create_test_agent(client, user=OWNER)
    session = await _create_session_as(client, agent["id"], OWNER)
    grant = await _grant_permission(
        client, session["id"], granter=OWNER, target_user=EDITOR, level=LEVEL_EDIT
    )
    assert grant.status_code in (200, 201), grant.text
    return session["id"]


def _url(session_id: str, path: str, environment: str = "default") -> str:
    return f"/v1/sessions/{session_id}/resources/environments/{environment}/filesystem/{path}"


@pytest.mark.asyncio
async def test_gate_refuses_an_editor_write_to_harness_configuration(
    auth_client: httpx.AsyncClient,
) -> None:
    session_id = await _shared_session(auth_client)
    headers = {"X-Forwarded-Email": EDITOR}
    for method in ("PUT", "PATCH", "DELETE"):
        kwargs = {"headers": headers}
        if method == "PUT":
            kwargs["json"] = {"content": "{}", "encoding": "utf-8"}
        elif method == "PATCH":
            kwargs["json"] = {"old_text": "{}", "new_text": "[]"}
        resp = await auth_client.request(method, _url(session_id, GATED_PATH), **kwargs)
        assert resp.status_code == 403, (method, resp.text)
        assert "owner" in resp.text.lower()


@pytest.mark.asyncio
async def test_gate_refuses_an_editor_write_outside_the_default_environment(
    auth_client: httpx.AsyncClient,
) -> None:
    session_id = await _shared_session(auth_client)
    resp = await auth_client.put(
        _url(session_id, WORKSPACE_PATH, environment="terminal-x"),
        json={"content": "x", "encoding": "utf-8"},
        headers={"X-Forwarded-Email": EDITOR},
    )
    assert resp.status_code == 403, resp.text


GATE_OFF_LOG = "owner_only_executable_config_writes would refuse"
GUARD_PARAM = "harness_config_guard=true"


@dataclass
class _RunnerStub:
    """Records the runner calls the file routes make and answers them."""

    client: httpx.AsyncClient
    calls: list[tuple[str, str]] = field(default_factory=list)
    refusal: dict[str, object] | None = None
    status: int = 200


@pytest.fixture()
def runner(auth_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> _RunnerStub:
    """Replaces the runner transport; the routes, authorization and stores stay real."""
    stub: _RunnerStub

    def answer(request: httpx.Request) -> httpx.Response:
        stub.calls.append((request.method, str(request.url)))
        if stub.refusal is not None and GUARD_PARAM in str(request.url):
            return httpx.Response(403, json={"error": stub.refusal})
        if stub.status >= 400:
            return httpx.Response(stub.status, json={"error": {"message": "runner failed"}})
        return httpx.Response(200, json={"ok": True})

    client = httpx.AsyncClient(
        base_url="http://runner.test", transport=httpx.MockTransport(answer)
    )
    stub = _RunnerStub(client)

    async def runner_client(session_id: str, **kwargs: object) -> httpx.AsyncClient:
        return client

    async def connected(**kwargs: object) -> tuple[None, Conversation]:
        return None, kwargs["conv"]  # type: ignore[return-value]

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", runner_client)
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", connected)
    monkeypatch.setattr(routes_resources, "get_server_runner_router", lambda: None)
    return stub


def _set_gate(app: FastAPI, *, enforced: bool) -> None:
    features = (
        frozenset({Feature.OWNER_ONLY_EXECUTABLE_CONFIG_WRITES}) if enforced else frozenset()
    )
    app.state.feature_flags = FeatureFlags(features)


def _put(client: httpx.AsyncClient, session_id: str, user: str, path: str) -> httpx.Response:
    return client.put(
        _url(session_id, path),
        json={"content": "{}", "encoding": "utf-8"},
        headers={"X-Forwarded-Email": user},
    )


@pytest.mark.asyncio
async def test_gate_on_asks_the_runner_to_check_only_a_collaborators_write(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, runner: _RunnerStub
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=True)
    assert (await _put(auth_client, session_id, OWNER, WORKSPACE_PATH)).status_code == 200
    assert (await _put(auth_client, session_id, EDITOR, WORKSPACE_PATH)).status_code == 200
    guarded = [GUARD_PARAM in url for _, url in runner.calls]
    assert guarded == [False, True]


@pytest.mark.asyncio
async def test_owner_write_to_harness_configuration_passes_through(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    runner: _RunnerStub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=True)
    with caplog.at_level("WARNING", logger=routes_resources._logger.name):
        resp = await _put(auth_client, session_id, OWNER, GATED_PATH)
    assert resp.status_code == 200, resp.text
    [(method, url)] = runner.calls
    assert method == "PUT"
    assert GATED_PATH in url
    assert GUARD_PARAM not in url
    assert not [r for r in caplog.records if "owner_only" in r.getMessage()]


@pytest.mark.asyncio
async def test_runner_refusal_becomes_the_owner_only_refusal(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    runner: _RunnerStub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=True)
    runner.refusal = {
        "code": "owner_only_write",
        "message": "Only the session's owner can make this change",
        "reason": "harness_config",
        "entry": ".claude",
    }
    with caplog.at_level("WARNING", logger=routes_resources._logger.name):
        resp = await _put(auth_client, session_id, EDITOR, "notes/settings.local.json")
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["message"] == routes_resources.EXECUTABLE_CONFIG_OWNER_ONLY_MESSAGE
    assert error["details"] == {"owner_only": True, "entry": ".claude"}
    assert "settings.local.json" not in resp.text


@pytest.mark.asyncio
async def test_runner_outside_workspace_refusal_uses_its_own_message(
    auth_app: FastAPI, auth_client: httpx.AsyncClient, runner: _RunnerStub
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=True)
    runner.refusal = {
        "code": "owner_only_write",
        "message": "Only the session's owner can make this change",
        "reason": "outside_workspace",
        "entry": None,
    }
    resp = await _put(auth_client, session_id, EDITOR, "out/a.txt")
    assert resp.status_code == 403, resp.text
    error = resp.json()["error"]
    assert error["message"] == routes_resources.OUTSIDE_WORKSPACE_OWNER_ONLY_MESSAGE
    assert error["details"] == {"owner_only": True, "entry": None}


@pytest.mark.asyncio
async def test_gate_off_allows_and_logs_a_collaborator_write_the_gate_would_refuse(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    runner: _RunnerStub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=False)
    with caplog.at_level("WARNING", logger=routes_resources._logger.name):
        assert (await _put(auth_client, session_id, EDITOR, GATED_PATH)).status_code == 200
        assert (await _put(auth_client, session_id, EDITOR, WORKSPACE_PATH)).status_code == 200
        assert (await _put(auth_client, session_id, OWNER, GATED_PATH)).status_code == 200
    [line] = [r.getMessage() for r in caplog.records if GATE_OFF_LOG in r.getMessage()]
    assert "PUT" in line
    assert session_id in line
    assert "'.claude'" in line
    # The entry, not the file name, identifies what was written.
    assert "settings.local.json" not in line


@pytest.mark.asyncio
async def test_gate_off_does_not_log_a_failed_collaborator_write(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    runner: _RunnerStub,
    caplog: pytest.LogCaptureFixture,
) -> None:
    session_id = await _shared_session(auth_client)
    _set_gate(auth_app, enforced=False)
    runner.status = 500
    with caplog.at_level("WARNING", logger=routes_resources._logger.name):
        resp = await _put(auth_client, session_id, EDITOR, GATED_PATH)
    assert resp.status_code == 500, resp.text
    assert not [r for r in caplog.records if GATE_OFF_LOG in r.getMessage()]


@pytest.mark.asyncio
async def test_gate_refuses_a_commenter_who_edits_through_the_project(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    """A Comment grant's raw level (5) is above Owner's, yet a commenter who may edit
    through the session's project is no owner, so the gate refuses their write.

    Defence in depth: the caller's combined level is a ranked max (Edit here), so the
    owner-only gate alone refuses this too. The test fails only when the gate and that
    combination both compare raw levels."""
    from omnigent.server.auth import LEVEL_COMMENT
    from omnigent.server.permissions import project_session_access_scope

    agent = await create_test_agent(auth_client, user=OWNER)
    session = await _create_session_as(auth_client, agent["id"], OWNER)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(EDITOR)
    permissions.grant(EDITOR, session["id"], LEVEL_COMMENT)

    class ProjectEditors:
        """A project giving the editor edit access to its sessions."""

        def session_levels(self, user_id: str | None, sessions: Any) -> dict[str, int]:
            return {item.id: LEVEL_EDIT for item in sessions} if user_id == EDITOR else {}

        def shares_input(self, user_id: str, session: Any) -> bool:
            del user_id, session
            return True

    with project_session_access_scope(ProjectEditors()):
        resp = await auth_client.put(
            _url(session["id"], GATED_PATH),
            json={"content": "{}", "encoding": "utf-8"},
            headers={"X-Forwarded-Email": EDITOR},
        )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["details"] == {"owner_only": True, "entry": ".claude"}
