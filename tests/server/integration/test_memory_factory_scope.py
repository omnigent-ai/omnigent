"""``scope`` on ``/v1/memory`` through the real app, for Factory role sessions.

Role sessions are created the way the server stores them: a conversation in the
project with the role's label, granted to the project owner (role sessions run with
the owner's credentials), and bound to a runner. The calls go through the real
verified-session check, so ``require_private_bound_source`` runs unstubbed. The memory
store is wrapped in a spy so a refused call can be shown never to reach it.
"""

from __future__ import annotations

import json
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
from omnigent.factory.tools import _TICKET_MEMORY_CONTENT_MAX_CHARS, FactoryTools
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
from omnigent.stores.memory_store import MemoryEntry, MemoryHit
from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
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


async def test_startup_guidance_end_to_end_across_roles_and_flag(
    scoped_app: FastAPI, factory: FactoryRuntime, db_uri: str
) -> None:
    from omnigent.runner.memory_guidance import memory_startup_guidance
    from omnigent.spec.types import AgentSpec, ToolGroupsConfig

    project_id = _project(db_uri, factory)
    lead_agent = _agent(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER, agent_id=lead_agent
    )
    reviewer = identities.create_identity(project_id, actor_user_id=OWNER, name="Reviewer")
    lead_session = _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    reviewer_session = _role_session(db_uri, project_id, reviewer.id)
    regular_session = _owned_session(db_uri, None)
    spec = AgentSpec(
        spec_version=1,
        skills_filter="none",
        tool_groups=ToolGroupsConfig(memory=True),
        memory_search_available=False,
    )

    transport = httpx.ASGITransport(app=scoped_app)
    headers = {"X-Forwarded-Email": OWNER, RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_BINDING_TOKEN}
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", headers=headers
    ) as runner_client:
        assert (
            await _put(runner_client, _as_session(lead_session), "/user/tone", "brief")
        ).status_code == 200
        assert (
            await _put(
                runner_client, _as_session(lead_session), "/decisions/db", "Postgres", "project"
            )
        ).status_code == 200
        assert (
            await _put(
                runner_client, _as_session(lead_session), "/habits/checks", "lint first", "agent"
            )
        ).status_code == 200

        # Factory Lead with own agent sees all three labeled sections.
        lead_text = await memory_startup_guidance(
            runner_client,
            lead_session,
            spec,
            session_labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )
        assert lead_text is not None
        assert "### User memory (omit `scope`)" in lead_text
        assert '### Project memory (`scope="project"`)' in lead_text
        assert '### Agent memory (`scope="agent"`)' in lead_text
        assert "/user/tone" in lead_text
        assert "/decisions/db" in lead_text
        assert "/habits/checks" in lead_text

        # Non-Lead without own agent sees user + project sections, no agent section.
        reviewer_text = await memory_startup_guidance(
            runner_client,
            reviewer_session,
            spec,
            session_labels={PROJECT_IDENTITY_LABEL_KEY: reviewer.id},
        )
        assert reviewer_text is not None
        assert "### User memory (omit `scope`)" in reviewer_text
        assert '### Project memory (`scope="project"`)' in reviewer_text
        assert '### Agent memory (`scope="agent"`)' not in reviewer_text
        assert "/decisions/db" in reviewer_text

        # Regular session gets unchanged user-only guidance.
        regular_text = await memory_startup_guidance(runner_client, regular_session, spec)
        assert regular_text is not None
        assert "/user/tone" in regular_text
        assert "### Memory scopes" not in regular_text
        assert '### Project memory (`scope="project"`)' not in regular_text

        # Flag off drops scoped sections cleanly.
        scoped_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: "memory"})
        flag_off_text = await memory_startup_guidance(
            runner_client,
            lead_session,
            spec,
            session_labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )
        assert flag_off_text == regular_text

        # Shared project with another editor fails soft (server refuses owner-private session).
        scoped_app.state.feature_flags = resolve_feature_flags(
            {FEATURES_ENV_VAR: "memory,factory_memory,factory"}
        )
        project = factory.project(project_id)
        assert project is not None
        factory.access_provider.grant(project, "editor", LEVEL_EDIT, actor=OWNER)
        assert (
            await memory_startup_guidance(
                runner_client,
                lead_session,
                spec,
                session_labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
            )
            is None
        )


class _SearchableSpyMemoryStore(SpyMemoryStore):
    """Spy memory store with deterministic keyword search for ticket pickup tests."""

    supports_search = True

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.search_calls: list[tuple[str, str, str, int]] = []
        self.fail_scope: str | None = None
        self.delay_seconds: float = 0.0

    def search(self, actor, query, *, path_prefix=None, limit=10) -> list[MemoryHit]:  # type: ignore[override]
        self.calls.append("search")
        self.search_calls.append((actor.type, actor.id, query, limit))
        if self.delay_seconds > 0:
            import time

            time.sleep(self.delay_seconds)
        if self.fail_scope == actor.type:
            raise RuntimeError("transient backend failure")
        page = self.list(actor, path_prefix=path_prefix, page_size=100)
        tokens = {word for word in query.lower().split() if len(word) >= 3}
        hits: list[MemoryHit] = []
        for entry in page.entries:
            full = self.get(actor, entry.path)
            if full is None:
                continue
            haystack = f"{full.path} {full.description or ''} {full.content}".lower()
            score = sum(1 for token in tokens if token in haystack)
            if score > 0:
                hits.append(MemoryHit(entry=full, score=float(score)))
        hits.sort(key=lambda item: (-item.score, item.entry.path))
        return hits[:limit]


def _seed_session_bundle(tmp_path: Path, db_uri: str, session_id: str) -> None:
    """Write a minimal agent bundle so ``/v1/factory/mcp`` can load the session's spec."""
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None and conv.agent_id is not None
    spec_yaml = (
        b"spec_version: 1\n"
        b"name: agent\n"
        b"executor:\n"
        b"  type: omnigent\n"
        b"  config:\n"
        b"    harness: claude-native\n"
    )
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        conv.agent_id, bundle_files({"config.yaml": spec_yaml})
    )


async def _mcp_ticket_get(
    client: httpx.AsyncClient, session_id: str, ticket_id: str
) -> dict[str, Any]:
    response = await client.post(
        "/v1/factory/mcp",
        headers={
            "X-Forwarded-Email": OWNER,
            "X-Omnigent-Session-Id": session_id,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_BINDING_TOKEN,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ticket_get", "arguments": {"ticket_id": ticket_id}},
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


async def _create_ticket(
    client: httpx.AsyncClient, project_id: str, title: str, description: str
) -> str:
    response = await client.post(
        f"/v1/projects/{project_id}/tickets",
        headers={"X-Forwarded-Email": OWNER},
        json={"title": title, "description": description},
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


async def test_ticket_get_returns_relevant_project_and_agent_memory_by_role(
    scoped_app: FastAPI,
    factory: FactoryRuntime,
    db_uri: str,
    tmp_path: Path,
    client: httpx.AsyncClient,
) -> None:
    search_store = _SearchableSpyMemoryStore(db_uri)
    scoped_app.state.memory_store = search_store
    factory.register_tool_provider(FactoryTools(factory))

    project_id = _project(db_uri, factory)
    lead_agent = _agent(db_uri)
    coder_agent = _agent(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER, agent_id=lead_agent
    )
    coder = identities.create_identity(
        project_id, actor_user_id=OWNER, name="Coder", agent_id=coder_agent
    )
    planner = identities.create_identity(project_id, actor_user_id=OWNER, name="Planner")

    lead_session = _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    coder_session = _role_session(db_uri, project_id, coder.id)
    planner_session = _role_session(db_uri, project_id, planner.id)
    for sid in (lead_session, coder_session, planner_session):
        _seed_session_bundle(tmp_path, db_uri, sid)

    # Seed user, project (4 entries to check top-3 cap + truncation), Lead agent, and Coder agent.
    long_body = "migration " + ("x" * (_TICKET_MEMORY_CONTENT_MAX_CHARS + 500))
    assert (
        await _put(
            client, _as_session(lead_session), "/user/migration", "user private migration note"
        )
    ).status_code == 200
    for idx in range(4):
        body = long_body if idx == 0 else f"project migration rule {idx}"
        assert (
            await _put(
                client,
                _as_session(lead_session),
                f"/decisions/migration-{idx}",
                body,
                "project",
            )
        ).status_code == 200
    assert (
        await _put(
            client,
            _as_session(lead_session),
            "/techniques/lead-migration",
            "lead migration checklist",
            "agent",
        )
    ).status_code == 200
    assert (
        await _put(
            client,
            _as_session(coder_session),
            "/techniques/coder-migration",
            "coder migration script",
            "agent",
        )
    ).status_code == 200

    ticket_id = await _create_ticket(
        client,
        project_id,
        "Run schema migration",
        "Apply the migration safely and verify rollback.",
    )

    # Lead sees labeled project (top 3, content bounded) and Lead's own agent hits, never user.
    search_store.search_calls.clear()
    lead_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    lead_mem = lead_ticket["relevant_memory"]
    assert set(lead_mem.keys()) == {"project", "agent"}
    assert len(lead_mem["project"]) == 3
    assert [hit["path"] for hit in lead_mem["agent"]] == ["/techniques/lead-migration"]
    assert len(lead_mem["project"][0]["content"]) <= _TICKET_MEMORY_CONTENT_MAX_CHARS
    assert lead_mem["project"][0]["content"].endswith("…")
    assert all(actor_type != "user" for actor_type, _, _, _ in search_store.search_calls)
    assert "/user/migration" not in json.dumps(lead_ticket)

    # Non-Lead with own agent sees project + Coder's own agent hits, not Lead's agent or user.
    coder_ticket = await _mcp_ticket_get(client, coder_session, ticket_id)
    coder_mem = coder_ticket["relevant_memory"]
    assert set(coder_mem.keys()) == {"project", "agent"}
    assert len(coder_mem["project"]) == 3
    assert [hit["path"] for hit in coder_mem["agent"]] == ["/techniques/coder-migration"]
    assert "/user/migration" not in json.dumps(coder_ticket)

    # Non-Lead without own agent sees project hits only.
    planner_ticket = await _mcp_ticket_get(client, planner_session, ticket_id)
    assert set(planner_ticket["relevant_memory"].keys()) == {"project"}
    assert len(planner_ticket["relevant_memory"]["project"]) == 3

    # One scope failing fails soft and still returns the other scope.
    search_store.fail_scope = "agent"
    partial_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    assert set(partial_ticket["relevant_memory"].keys()) == {"project"}
    search_store.fail_scope = None

    # Human HTTP route is completely unchanged and triggers no memory search.
    search_store.search_calls.clear()
    http_resp = await client.get(
        f"/v1/projects/{project_id}/tickets/{ticket_id}",
        headers={"X-Forwarded-Email": OWNER},
    )
    assert http_resp.status_code == 200
    assert "relevant_memory" not in http_resp.json()
    assert search_store.search_calls == []


async def test_ticket_get_omits_memory_when_flag_off_without_search_or_shared(
    scoped_app: FastAPI,
    factory: FactoryRuntime,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    client: httpx.AsyncClient,
) -> None:
    factory.register_tool_provider(FactoryTools(factory))
    project_id = _project(db_uri, factory)
    lead_agent = _agent(db_uri)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=OWNER, agent_id=lead_agent
    )
    lead_session = _role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    _seed_session_bundle(tmp_path, db_uri, lead_session)
    assert (
        await _put(
            client, _as_session(lead_session), "/decisions/deploy", "deploy guide", "project"
        )
    ).status_code == 200
    ticket_id = await _create_ticket(client, project_id, "Deploy service", "Run deploy checks.")

    # Without search support (default SqlAlchemyMemoryStore): no field, no search calls.
    no_search_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    assert "relevant_memory" not in no_search_ticket

    # Swap in a searchable store, then test flag off (factory_memory or memory): no field/search.
    search_store = _SearchableSpyMemoryStore(db_uri)
    scoped_app.state.memory_store = search_store
    for flags in ("memory,factory", "factory_memory,factory"):
        scoped_app.state.feature_flags = resolve_feature_flags({FEATURES_ENV_VAR: flags})
        search_store.search_calls.clear()
        flag_off_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
        assert "relevant_memory" not in flag_off_ticket
        assert search_store.search_calls == []

    # Turn both flags back on: slow search times out fail-soft and still returns the ticket.
    scoped_app.state.feature_flags = resolve_feature_flags(
        {FEATURES_ENV_VAR: "memory,factory_memory,factory"}
    )
    monkeypatch.setattr("omnigent.factory.tools._TICKET_MEMORY_TIMEOUT_SECONDS", 0.05)
    search_store.delay_seconds = 0.2
    timed_out_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    assert timed_out_ticket["id"] == ticket_id
    assert "relevant_memory" not in timed_out_ticket
    search_store.delay_seconds = 0.0
    monkeypatch.setattr("omnigent.factory.tools._TICKET_MEMORY_TIMEOUT_SECONDS", 5.0)

    # Session shared directly with another editor: no field, zero search calls.
    permissions = SqlAlchemyPermissionStore(db_uri)
    assert permissions.grant("editor", lead_session, LEVEL_EDIT) is not None
    search_store.search_calls.clear()
    shared_session_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    assert "relevant_memory" not in shared_session_ticket
    assert search_store.search_calls == []
    permissions.revoke("editor", lead_session)

    # Project shared with another editor: no field, zero search calls.
    project = factory.project(project_id)
    assert project is not None
    factory.access_provider.grant(project, "editor", LEVEL_EDIT, actor=OWNER)
    search_store.search_calls.clear()
    shared_ticket = await _mcp_ticket_get(client, lead_session, ticket_id)
    assert "relevant_memory" not in shared_ticket
    assert search_store.search_calls == []


async def test_single_user_ticket_get_returns_relevant_memory(
    single_user_app: FastAPI,
    single_user_client: httpx.AsyncClient,
    db_uri: str,
    tmp_path: Path,
) -> None:
    factory = single_user_app.state.factory
    assert isinstance(factory, FactoryRuntime)
    search_store = _SearchableSpyMemoryStore(db_uri)
    single_user_app.state.memory_store = search_store
    factory.register_tool_provider(FactoryTools(factory))

    project_id = _single_user_project(db_uri, factory)
    lead_agent = _agent(db_uri)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=None, agent_id=lead_agent
    )
    lead_session = _single_user_role_session(db_uri, project_id, LEAD_IDENTITY_UUID)
    _seed_session_bundle(tmp_path, db_uri, lead_session)

    # Seed user, project, and agent memory on the single-user server.
    assert (
        await _put(single_user_client, {}, "/user/cache", "local user cache note")
    ).status_code == 200
    assert (
        await _put(
            single_user_client,
            _single_user_headers(lead_session),
            "/decisions/cache",
            "project cache invalidation rule",
            "project",
        )
    ).status_code == 200
    assert (
        await _put(
            single_user_client,
            _single_user_headers(lead_session),
            "/techniques/cache",
            "agent cache debugging recipe",
            "agent",
        )
    ).status_code == 200

    ticket_resp = await single_user_client.post(
        f"/v1/projects/{project_id}/tickets",
        json={"title": "Fix cache invalidation", "description": "Check cache keys on write."},
    )
    assert ticket_resp.status_code == 200, ticket_resp.text
    ticket_id = ticket_resp.json()["id"]

    search_store.search_calls.clear()
    mcp_resp = await single_user_client.post(
        "/v1/factory/mcp",
        headers={
            "X-Omnigent-Session-Id": lead_session,
            RUNNER_TUNNEL_TOKEN_HEADER: _RUNNER_BINDING_TOKEN,
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ticket_get", "arguments": {"ticket_id": ticket_id}},
        },
    )
    assert mcp_resp.status_code == 200, mcp_resp.text
    result = mcp_resp.json()["result"]
    assert not result.get("isError"), result
    payload = json.loads(result["content"][0]["text"])
    assert set(payload["relevant_memory"].keys()) == {"project", "agent"}
    assert [hit["path"] for hit in payload["relevant_memory"]["project"]] == ["/decisions/cache"]
    assert [hit["path"] for hit in payload["relevant_memory"]["agent"]] == ["/techniques/cache"]
    assert "/user/cache" not in json.dumps(payload)
    assert all(actor_type != "user" for actor_type, _, _, _ in search_store.search_calls)

    # Human HTTP route remains unchanged on single-user servers too.
    search_store.search_calls.clear()
    http_resp = await single_user_client.get(f"/v1/projects/{project_id}/tickets/{ticket_id}")
    assert http_resp.status_code == 200
    assert "relevant_memory" not in http_resp.json()
    assert search_store.search_calls == []
