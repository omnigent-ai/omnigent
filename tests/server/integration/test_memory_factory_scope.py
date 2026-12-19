"""``scope`` on ``/v1/memory`` through the real app, for Factory role sessions.

Role sessions are created the way the server stores them: a conversation in the
project with the role's label, granted to the project owner (role sessions run with
the owner's credentials), and bound to a runner. The calls go through the real
verified-session check, so ``require_private_bound_source`` runs unstubbed. The memory
store is wrapped in a spy so a refused call can be shown never to reach it.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.memory_store import MemoryEntry
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.integration.test_sessions_attribution import (
    _RUNNER_BINDING_TOKEN,
    _bind_runner,
)

pytestmark = pytest.mark.asyncio

# The project owner. Factory role sessions run with this account's credentials.
OWNER = "owner"
ALICE = {"X-Forwarded-Email": "alice"}


class SpyMemoryStore(SqlAlchemyMemoryStore):
    """Records every call, so a refusal can be shown to happen before any store call."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.calls: list[str] = []

    def write(self, actor, path, content, description=None) -> MemoryEntry:  # type: ignore[override]
        self.calls.append("write")
        return super().write(actor, path, content, description)

    def get(self, actor, path):  # type: ignore[override]
        self.calls.append("get")
        return super().get(actor, path)

    def list(self, actor, path_prefix=None, page_token=None, page_size=100):  # type: ignore[override]
        self.calls.append("list")
        return super().list(actor, path_prefix, page_token, page_size)

    def delete(self, actor, path):  # type: ignore[override]
        self.calls.append("delete")
        return super().delete(actor, path)


@pytest.fixture
def spy_store(db_uri: str) -> SpyMemoryStore:
    return SpyMemoryStore(db_uri)


@pytest.fixture
def scoped_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spy_store: SpyMemoryStore,
) -> FastAPI:
    """An auth-enabled app whose own Factory runtime serves the memory routes.

    The Factory flag must be on at construction: the project-session access middleware
    that owner-private checks read is installed only then.
    """
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        host_store=HostStore(db_uri),
        memory_store=spy_store,
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: "memory,factory_memory,factory"}),
    )


@pytest.fixture
def factory(scoped_app: FastAPI) -> FactoryRuntime:
    runtime = scoped_app.state.factory
    assert isinstance(runtime, FactoryRuntime)
    return runtime


@pytest_asyncio.fixture
async def client(scoped_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=scoped_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _project(db_uri: str, factory: FactoryRuntime, config: dict[str, Any] | None = None) -> str:
    name = f"Board {uuid.uuid4().hex[:6]}"
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, name, OWNER, config)
    factory.settings.update(project.id, actor_user_id=OWNER, changes={"enabled": True})
    return project.id


def _agent(db_uri: str) -> str:
    agent_id = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(
        agent_id=agent_id, name=f"Agent {agent_id[:8]}", bundle_location=agent_id
    )
    return agent_id


def _owned_session(
    db_uri: str, project_id: str | None, labels: dict[str, str] | None = None
) -> str:
    """A session the owner holds, bound to the test runner, as Factory creates them."""
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Session", agent_id=_agent(db_uri), project_id=project_id, labels=labels
    )
    assert SqlAlchemyPermissionStore(db_uri).grant(OWNER, session.id, LEVEL_OWNER) is not None
    _bind_runner(db_uri, session.id)
    return session.id


def _role_session(db_uri: str, project_id: str, identity_id: str) -> str:
    """A role's session, made its role's active session."""
    session_id = _owned_session(db_uri, project_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, identity_id, session_id
    )
    return session_id


def _as_session(session_id: str) -> dict[str, str]:
    """Headers a runner sends for a tool call from *session_id*, as its owner."""
    return {
        "X-Forwarded-Email": OWNER,
        ORCHESTRATION_SOURCE_HEADER: session_id,
        RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_BINDING_TOKEN,
    }


async def _put(client, headers, path, content, scope=None):
    body = {"path": path, "content": content}
    if scope is not None:
        body["scope"] = scope
    return await client.put("/v1/memory/entry", json=body, headers=headers)


async def test_without_a_scope_the_users_memory_is_unchanged(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str
) -> None:
    project_id = _project(db_uri, factory)
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=OWNER, name="Reviewer"
    )
    session_id = _role_session(db_uri, project_id, reviewer.id)

    written = await _put(client, _as_session(session_id), "/notes/mine", "user note")

    assert written.status_code == 200, written.text
    got = await client.get(
        "/v1/memory/entry", params={"path": "/notes/mine"}, headers=_as_session(session_id)
    )
    assert got.json()["content"] == "user note"


async def test_flag_off_rejects_an_explicit_scope_and_keeps_user_memory(
    client: httpx.AsyncClient, scoped_app: FastAPI, spy_store: SpyMemoryStore
) -> None:
    scoped_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "memory"})

    refused = await _put(client, ALICE, "/notes/a", "x", scope="project")
    assert refused.status_code == 404
    assert spy_store.calls == []
    assert (await _put(client, ALICE, "/notes/a", "x")).status_code == 200


async def test_an_invalid_scope_is_a_bad_request(client: httpx.AsyncClient, spy_store) -> None:
    response = await client.get("/v1/memory/entries", params={"scope": "team"}, headers=ALICE)
    assert response.status_code == 400
    assert spy_store.calls == []


async def test_a_scope_outside_a_session_is_refused_before_the_store(
    client: httpx.AsyncClient, spy_store: SpyMemoryStore
) -> None:
    response = await _put(client, ALICE, "/notes/a", "x", scope="project")

    assert response.status_code == 403
    assert spy_store.calls == []


async def test_a_regular_session_is_refused_before_the_store(
    client: httpx.AsyncClient, db_uri: str, spy_store: SpyMemoryStore
) -> None:
    regular = _owned_session(db_uri, None)

    response = await client.post(
        "/v1/memory/search", json={"query": "x", "scope": "agent"}, headers=_as_session(regular)
    )

    assert response.status_code == 403
    assert spy_store.calls == []


async def test_the_lead_and_a_role_use_project_memory_through_real_sessions(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str, spy_store: SpyMemoryStore
) -> None:
    project_id = _project(db_uri, factory)
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=OWNER, name="Reviewer"
    )
    lead_session = _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    reviewer_session = _role_session(db_uri, project_id, reviewer.id)

    wrote = await _put(
        client, _as_session(lead_session), "/decisions/stack", "Use Python", "project"
    )
    assert wrote.status_code == 200, wrote.text

    read = await client.get(
        "/v1/memory/entry",
        params={"path": "/decisions/stack", "scope": "project"},
        headers=_as_session(reviewer_session),
    )
    assert read.json()["content"] == "Use Python"
    listed = await client.get(
        "/v1/memory/entries", params={"scope": "project"}, headers=_as_session(reviewer_session)
    )
    assert [entry["path"] for entry in listed.json()["entries"]] == ["/decisions/stack"]


async def test_a_non_lead_role_cannot_write_or_delete_project_memory(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str, spy_store: SpyMemoryStore
) -> None:
    project_id = _project(db_uri, factory)
    _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=OWNER, name="Reviewer"
    )
    reviewer_session = _role_session(db_uri, project_id, reviewer.id)
    spy_store.calls.clear()

    refused = await _put(
        client, _as_session(reviewer_session), "/decisions/stack", "No", "project"
    )
    assert refused.status_code == 403
    assert "Lead" in refused.text
    deleted = await client.delete(
        "/v1/memory/entry",
        params={"path": "/decisions/stack", "scope": "project"},
        headers=_as_session(reviewer_session),
    )
    assert deleted.status_code == 403
    # The refusals never reached the store: no write or delete call was made.
    assert spy_store.calls == []


async def test_a_project_with_another_editor_refuses_scoped_calls(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str, spy_store: SpyMemoryStore
) -> None:
    """Owner-private checks refuse a session whose project another editor can write to.

    This is the server's existing rule for owner-private data, not something scope adds.
    Role sessions run as the owner, so every scoped call in such a project is refused.
    """
    project_id = _project(db_uri, factory)
    lead_session = _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    project = factory.project(project_id)
    assert project is not None
    factory.access_provider.grant(project, "editor", LEVEL_EDIT, actor=OWNER)
    spy_store.calls.clear()

    response = await _put(client, _as_session(lead_session), "/decisions/stack", "x", "project")

    assert response.status_code == 403
    assert "edit access" in response.text
    assert spy_store.calls == []


async def test_each_role_agent_has_its_own_memory(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str
) -> None:
    project_id = _project(db_uri, factory)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    coder = identities.create_identity(
        project_id, actor_user_id=OWNER, name="Coder", agent_id=_agent(db_uri)
    )
    tester = identities.create_identity(
        project_id, actor_user_id=OWNER, name="Tester", agent_id=_agent(db_uri)
    )
    coder_session = _role_session(db_uri, project_id, coder.id)
    tester_session = _role_session(db_uri, project_id, tester.id)

    assert (
        await _put(client, _as_session(coder_session), "/habits/style", "tabs", "agent")
    ).status_code == 200
    seen_by_tester = await client.get(
        "/v1/memory/entry",
        params={"path": "/habits/style", "scope": "agent"},
        headers=_as_session(tester_session),
    )
    assert seen_by_tester.status_code == 404


async def test_a_role_without_its_own_agent_cannot_use_agent_memory(
    client: httpx.AsyncClient, factory: FactoryRuntime, db_uri: str, spy_store: SpyMemoryStore
) -> None:
    project_id = _project(db_uri, factory, {"agent_id": _agent(db_uri)})
    planner = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=OWNER, name="Planner"
    )
    session_id = _role_session(db_uri, project_id, planner.id)

    response = await _put(client, _as_session(session_id), "/habits/style", "x", "agent")

    assert response.status_code == 403
    assert spy_store.calls == []


async def test_info_advertises_scope_only_while_the_flag_is_on(
    client: httpx.AsyncClient, scoped_app: FastAPI
) -> None:
    assert (await client.get("/v1/info")).json()["memory_scope"] is True

    scoped_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "memory"})

    assert (await client.get("/v1/info")).json()["memory_scope"] is False


# ── Single-user server (auth_provider=None) ─────────────────────────────────


@pytest.fixture
def single_user_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spy_store: SpyMemoryStore,
) -> FastAPI:
    """A default local OSS server with no sign-in provider and no permission store."""
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=None,
        project_store=SqlAlchemyProjectStore(db_uri),
        auth_provider=None,
        host_store=HostStore(db_uri),
        memory_store=spy_store,
        feature_flags=resolve_feature_flags({FEATURES_ENV_VAR: "memory,factory_memory,factory"}),
    )


@pytest_asyncio.fixture
async def single_user_client(single_user_app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=single_user_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _single_user_project(db_uri: str, factory: FactoryRuntime) -> str:
    project = SqlAlchemyProjectStore(db_uri).create(
        uuid.uuid4().hex, f"Local {uuid.uuid4().hex[:6]}", None, None
    )
    factory.settings.update(project.id, actor_user_id=None, changes={"enabled": True})
    return project.id


def _single_user_role_session(
    db_uri: str, project_id: str, identity_id: str, *, runner_token: str = _RUNNER_BINDING_TOKEN
) -> str:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(
        title="Local Role Session",
        agent_id=_agent(db_uri),
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
    )
    assert conversations.set_runner_id(session.id, token_bound_runner_id(runner_token)) is True
    assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
        project_id, identity_id, session.id
    )
    return session.id


def _single_user_headers(
    session_id: str, runner_token: str | None = _RUNNER_BINDING_TOKEN
) -> dict[str, str]:
    headers = {ORCHESTRATION_SOURCE_HEADER: session_id}
    if runner_token is not None:
        headers[RUNNER_TUNNEL_TOKEN_HEADER] = runner_token
    return headers


async def test_single_user_lead_writes_and_reads_project_memory_and_non_lead_is_refused(
    single_user_app: FastAPI,
    single_user_client: httpx.AsyncClient,
    db_uri: str,
    spy_store: SpyMemoryStore,
) -> None:
    factory = single_user_app.state.factory
    assert isinstance(factory, FactoryRuntime)
    project_id = _single_user_project(db_uri, factory)
    reviewer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=None, name="Reviewer"
    )
    lead_session = _single_user_role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    reviewer_session = _single_user_role_session(db_uri, project_id, reviewer.id)

    wrote = await _put(
        single_user_client,
        _single_user_headers(lead_session),
        "/decisions/stack",
        "SQLite",
        "project",
    )
    assert wrote.status_code == 200, wrote.text

    read = await single_user_client.get(
        "/v1/memory/entry",
        params={"path": "/decisions/stack", "scope": "project"},
        headers=_single_user_headers(reviewer_session),
    )
    assert read.status_code == 200
    assert read.json()["content"] == "SQLite"

    # Non-Lead project write is refused with 403 and makes no store call.
    spy_store.calls.clear()
    refused = await _put(
        single_user_client,
        _single_user_headers(reviewer_session),
        "/decisions/stack",
        "No",
        "project",
    )
    assert refused.status_code == 403
    assert spy_store.calls == []


async def test_single_user_refuses_missing_wrong_or_mismatched_runner_token_and_archived_session(
    single_user_app: FastAPI,
    single_user_client: httpx.AsyncClient,
    db_uri: str,
    spy_store: SpyMemoryStore,
) -> None:
    factory = single_user_app.state.factory
    assert isinstance(factory, FactoryRuntime)
    project_id = _single_user_project(db_uri, factory)
    lead_session = _single_user_role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    other_role = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=None, name="Other"
    )
    other_session = _single_user_role_session(
        db_uri, project_id, other_role.id, runner_token="other-runner-token"
    )

    spy_store.calls.clear()
    # Missing session header.
    assert (
        await _put(
            single_user_client,
            {RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_BINDING_TOKEN},
            "/decisions/a",
            "x",
            "project",
        )
    ).status_code == 403
    # Missing runner token.
    assert (
        await _put(
            single_user_client,
            _single_user_headers(lead_session, runner_token=None),
            "/decisions/a",
            "x",
            "project",
        )
    ).status_code == 403
    # Wrong runner token.
    assert (
        await _put(
            single_user_client,
            _single_user_headers(lead_session, runner_token="wrong-token"),
            "/decisions/a",
            "x",
            "project",
        )
    ).status_code == 403
    # Header naming another session bound to a different runner.
    assert (
        await single_user_client.get(
            "/v1/memory/entries",
            params={"scope": "project"},
            headers=_single_user_headers(other_session, runner_token=_RUNNER_BINDING_TOKEN),
        )
    ).status_code == 403
    # Archived session is refused.
    assert SqlAlchemyConversationStore(db_uri).update_conversation(lead_session, archived=True)
    assert (
        await single_user_client.get(
            "/v1/memory/entries",
            params={"scope": "project"},
            headers=_single_user_headers(lead_session),
        )
    ).status_code == 403
    assert spy_store.calls == []


async def test_single_user_unscoped_memory_is_unchanged(
    single_user_client: httpx.AsyncClient,
) -> None:
    wrote = await _put(single_user_client, {}, "/notes/local", "local note")
    assert wrote.status_code == 200, wrote.text
    got = await single_user_client.get("/v1/memory/entry", params={"path": "/notes/local"})
    assert got.status_code == 200
    assert got.json()["content"] == "local note"
