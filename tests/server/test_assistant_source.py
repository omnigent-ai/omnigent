"""Otto's verified source: who it is, the projects it may use, and what it's refused.

An Otto request reaches the projects its owner owns, at the owner's level, and nothing
else. The in-person gates refuse it as they refuse any agent. Ordinary agents and
label-only sessions get no assistant privileges.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy.orm import Session
from starlette.requests import HTTPConnection

from omnigent.db.db_models import SqlAssistantProfile
from omnigent.db.utils import get_or_create_engine
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    SESSION_CREDENTIAL_HEADER,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_session_scope import AgentSource, require_automation_scope
from omnigent.server.app import create_app
from omnigent.server.assistant_sessions import set_assistant_label
from omnigent.server.assistant_source import assistant_may_use_project, assistant_source
from omnigent.server.auth import (
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests.server.assistant_support import bind_runner
from tests.server.routes.test_factory_identity_sessions import (
    AGENT_SPECS,
    IDENTITY_AGENT_ID,
    PARENT_AGENT_IDS,
    PROJECT_AGENT_ID,
    SUB_AGENTS,
    _spec,
)

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
BOB = "bob@example.com"
AS_ALICE = {"X-Forwarded-Email": ALICE}


def _app(db_uri: str, tmp_path: Path, *, sign_in: bool) -> FastAPI:
    """An app with Factory on and Otto wired; without *sign_in* there's one local owner."""
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agents = SqlAlchemyAgentStore(db_uri)
    for agent_id, (name, executor) in AGENT_SPECS.items():
        subs = SUB_AGENTS if agent_id in PARENT_AGENT_IDS else {}
        files = {"config.yaml": _spec(name, executor, subs)}
        files.update({f"agents/{sub}/config.yaml": _spec(sub, cfg) for sub, cfg in subs.items()})
        artifacts.put(f"{agent_id}/bundle", bundle_files(files))
        if agents.get(agent_id) is None:
            agents.create(agent_id, name, f"{agent_id}/bundle")
    return create_app(
        agent_store=agents,
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri) if sign_in else None,
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header") if sign_in else None,
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}),
        assistant_profile_store=AssistantProfileStore(db_uri),
    )


@pytest_asyncio.fixture
async def server(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = _app(db_uri, tmp_path, sign_in=True)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    yield app, client
    await client.aclose()
    app.state.factory.close()


@pytest_asyncio.fixture
async def local_server(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> AsyncIterator[tuple[FastAPI, httpx.AsyncClient]]:
    app = _app(db_uri, tmp_path, sign_in=False)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    yield app, client
    await client.aclose()
    app.state.factory.close()


def _connection(app: FastAPI, headers: dict[str, str]) -> HTTPConnection:
    """A request connection carrying *headers*, for calling the rule directly."""
    raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    return HTTPConnection(
        {"type": "http", "app": app, "headers": raw, "client": None, "path": "/"}
    )


def _session(db_uri: str, owner: str, **values: Any) -> str:
    """A session *owner* owns, filed as *values* say."""
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="A session", agent_id=PROJECT_AGENT_ID, **values
    )
    SqlAlchemyPermissionStore(db_uri).grant(owner, session.id, LEVEL_OWNER)
    return session.id


def _otto(db_uri: str, owner: str) -> str:
    """A new Otto session for *owner*, labelled as the server labels it. Not bound yet."""
    session_id = _session(db_uri, owner)
    set_assistant_label(SqlAlchemyConversationStore(db_uri), session_id, owner)
    return session_id


def _bind_otto(db_uri: str, owner: str, session_id: str) -> None:
    profiles = AssistantProfileStore(db_uri)
    profiles.claim(owner)
    profiles.bind(owner, session_id)


def _move_otto(db_uri: str, owner: str, session_id: str) -> None:
    """Point *owner*'s binding at *session_id*, as a rollover does; the old Otto is former."""
    with Session(get_or_create_engine(db_uri)) as session:
        row = session.get(SqlAssistantProfile, (0, owner))
        assert row is not None
        row.session_id = session_id
        session.commit()


def _runner_headers(db_uri: str, session_id: str, owner: str) -> dict[str, str]:
    """Headers of a verified request from *session_id*, bound to its runner."""
    token = f"runner-{uuid.uuid4().hex}"
    credential = bind_runner(SqlAlchemyConversationStore(db_uri), session_id, token)
    return {
        "X-Forwarded-Email": owner,
        ORCHESTRATION_SOURCE_HEADER: session_id,
        RUNNER_TUNNEL_TOKEN_HEADER: token,
        SESSION_CREDENTIAL_HEADER: credential,
    }


async def _project(client: httpx.AsyncClient, db_uri: str, owner: str, name: str) -> str:
    """A Factory project *owner* owns, with Factory on."""
    created = await client.post(
        "/v1/projects",
        json={"name": name, "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/p"}},
        headers={"X-Forwarded-Email": owner},
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=owner, changes={"enabled": True}
    )
    return project_id


def _reviewer(db_uri: str, project_id: str, owner: str | None) -> str:
    """A role identity in *project_id* for the Reviewer agent."""
    identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id,
        actor_user_id=owner,
        name="Reviewer",
        agent_id=IDENTITY_AGENT_ID,
        session_overrides={"workspace": "/work/reviewer"},
    )
    return identity.id


def _share_manage(db_uri: str, project_id: str, owner: str, grantee: str) -> None:
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=owner)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, grantee, LEVEL_MANAGE, actor=owner)


@pytest_asyncio.fixture
async def world(server: Any, db_uri: str) -> Any:
    """Alice and Bob each with a bound Otto, and Bob's project shared to Alice at MANAGE."""
    app, client = server
    alice_otto = _otto(db_uri, ALICE)
    _bind_otto(db_uri, ALICE, alice_otto)
    bob_otto = _otto(db_uri, BOB)
    _bind_otto(db_uri, BOB, bob_otto)
    own = await _project(client, db_uri, ALICE, "Own")
    theirs = await _project(client, db_uri, BOB, "Theirs")
    _share_manage(db_uri, theirs, BOB, ALICE)
    return SimpleNamespace(
        app=app,
        client=client,
        db_uri=db_uri,
        alice_otto=alice_otto,
        bob_otto=bob_otto,
        own=own,
        theirs=theirs,
    )


# --- The verified source -----------------------------------------------------------


async def test_a_verified_otto_is_its_owners(world: Any) -> None:
    headers = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    assert assistant_source(_connection(world.app, headers)) == ALICE


async def test_a_label_without_a_profile_is_not_otto(world: Any) -> None:
    unbound = _otto(world.db_uri, ALICE)
    headers = _runner_headers(world.db_uri, unbound, ALICE)
    assert assistant_source(_connection(world.app, headers)) is None


async def test_a_former_otto_session_is_not_otto(world: Any) -> None:
    current = _otto(world.db_uri, ALICE)
    _move_otto(world.db_uri, ALICE, current)
    former = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    assert assistant_source(_connection(world.app, former)) is None
    now = _runner_headers(world.db_uri, current, ALICE)
    assert assistant_source(_connection(world.app, now)) == ALICE


async def test_a_token_alone_never_counts(world: Any) -> None:
    headers = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    del headers[ORCHESTRATION_SOURCE_HEADER]
    assert assistant_source(_connection(world.app, headers)) is None


async def test_the_source_must_verify_through_its_runner(world: Any) -> None:
    """Without the runner's token and the session's credential, the source isn't Otto, and
    the token alone, which every session on that runner holds, isn't enough."""
    headers = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    token_only = {**headers}
    del token_only[SESSION_CREDENTIAL_HEADER]
    no_proof = {**token_only}
    del no_proof[RUNNER_TUNNEL_TOKEN_HEADER]
    assert assistant_source(_connection(world.app, no_proof)) is None
    assert assistant_source(_connection(world.app, token_only)) is None


async def test_the_sessions_credential_stands_in_for_the_runner_token(world: Any) -> None:
    """The session's own credential proves its runner, so a source without the token is Otto."""
    headers = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    del headers[RUNNER_TUNNEL_TOKEN_HEADER]
    assert assistant_source(_connection(world.app, headers)) == ALICE
    headers[SESSION_CREDENTIAL_HEADER] = "0" * 64
    assert assistant_source(_connection(world.app, headers)) is None


async def test_someone_elses_otto_is_not_yours(world: Any) -> None:
    # Alice names Bob's Otto: the session is Bob's, so Alice's request doesn't verify it.
    headers = _runner_headers(world.db_uri, world.bob_otto, ALICE)
    assert assistant_source(_connection(world.app, headers)) is None


async def test_an_ordinary_agent_is_not_otto(world: Any) -> None:
    plain = _session(world.db_uri, ALICE)
    headers = _runner_headers(world.db_uri, plain, ALICE)
    assert assistant_source(_connection(world.app, headers)) is None


async def test_the_project_check_passes_only_projects_the_owner_owns(world: Any) -> None:
    connection = _connection(world.app, _runner_headers(world.db_uri, world.alice_otto, ALICE))
    assert assistant_may_use_project(connection, world.own) is True
    # A MANAGE share is still not the owner's project.
    assert assistant_may_use_project(connection, world.theirs) is False
    assert assistant_may_use_project(connection, "e" * 32) is False
    bob_connection = _connection(world.app, _runner_headers(world.db_uri, world.bob_otto, BOB))
    assert assistant_may_use_project(bob_connection, world.own) is False


async def test_without_sign_in_the_local_owner_is_the_owner(
    local_server: tuple[FastAPI, httpx.AsyncClient], db_uri: str
) -> None:
    app, client = local_server
    otto = _session(db_uri, RESERVED_USER_LOCAL)
    set_assistant_label(SqlAlchemyConversationStore(db_uri), otto, RESERVED_USER_LOCAL)
    _bind_otto(db_uri, RESERVED_USER_LOCAL, otto)
    created = await client.post("/v1/projects", json={"name": "Local"})
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    connection = _connection(app, _runner_headers(db_uri, otto, RESERVED_USER_LOCAL))

    assert assistant_source(connection) == RESERVED_USER_LOCAL
    assert assistant_may_use_project(connection, project_id) is True
    # The project has no stored owner, so the identity check sees the local owner too.
    # Sign-in off, the project's stored owner is none, so the identity's actor is none too.
    reviewer = _reviewer(db_uri, project_id, None)
    project = SqlAlchemyProjectStore(db_uri).get_for_access([project_id])[project_id]
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, reviewer)
    assert identity is not None
    app.state.factory.check_identity_start(
        project, identity, source_session_id=otto, from_agent=True
    )


# --- The session scope --------------------------------------------------------------


async def test_the_scope_gives_an_otto_its_owners_projects(world: Any) -> None:
    connection = _connection(world.app, _runner_headers(world.db_uri, world.alice_otto, ALICE))
    scope = world.app.state.agent_session_scope

    assert scope.source(connection) == AgentSource((), assistant_owner=ALICE)
    own_session = _session(world.db_uri, ALICE, project_id=world.own)
    theirs_session = _session(world.db_uri, BOB, project_id=world.theirs)
    assert scope.require(connection, own_session, "change") is None
    with pytest.raises(OmnigentError) as hidden:
        scope.require(connection, theirs_session, "change")
    assert hidden.value.code == ErrorCode.NOT_FOUND


@pytest.mark.parametrize("factory_on", [True, False])
async def test_project_routes_let_an_otto_into_its_owners_projects(
    world: Any, factory_on: bool
) -> None:
    """The project scope leaves Otto, an unfiled agent, alone; only its writes are owner-only."""
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})
    for project in (world.own, world.theirs):
        read = await world.client.get(f"/v1/projects/{project}", headers=otto)
        assert read.status_code == 200, (project, read.text)
    renamed = await world.client.patch(
        f"/v1/projects/{world.own}", json={"name": "Own, renamed"}, headers=otto
    )
    assert renamed.status_code == 200, renamed.text
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    # The feature board's ticket routes keep their own calling-session rule, so they're not here.
    factory = await world.client.get(f"/v1/projects/{world.own}/factory", headers=otto)
    assert factory.status_code == 200, factory.text


@pytest.mark.parametrize("factory_on", [True, False])
async def test_an_otto_files_sessions_only_into_its_owners_projects(
    world: Any, factory_on: bool
) -> None:
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})

    async def create(project_id: str) -> httpx.Response:
        return await world.client.post(
            "/v1/sessions",
            json={"agent_id": PROJECT_AGENT_ID, "project_id": project_id},
            headers=otto,
        )

    allowed = await create(world.own)
    # The scope lets it through; the route may still answer for other reasons, such as a host.
    assert allowed.status_code not in (403, 404), allowed.text
    refused = await create(world.theirs)
    assert refused.status_code == 403, refused.text
    assert "its owner owns" in refused.json()["error"]["message"]
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})


async def test_an_otto_moves_sessions_only_within_its_owners_projects(world: Any) -> None:
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)

    async def move(session_id: str, project_id: str) -> httpx.Response:
        return await world.client.patch(
            f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=otto
        )

    # With Factory on no agent moves a session, Otto included.
    refused_on = await move(_session(world.db_uri, ALICE), world.own)
    assert refused_on.status_code == 403, refused_on.text
    world.app.state.feature_flags = resolve_feature_flags({})
    assert (await move(_session(world.db_uri, ALICE), world.own)).status_code == 200
    in_theirs = _session(world.db_uri, ALICE, project_id=world.theirs)
    for session_id, project_id in (
        (_session(world.db_uri, ALICE), world.theirs),
        (in_theirs, world.own),
    ):
        refused = await move(session_id, project_id)
        assert refused.status_code == 403, refused.text
        assert "its owner owns" in refused.json()["error"]["message"]
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})


async def test_an_ordinary_unfiled_agent_keeps_its_scope(world: Any) -> None:
    plain = _session(world.db_uri, ALICE)
    connection = _connection(world.app, _runner_headers(world.db_uri, plain, ALICE))
    scope = world.app.state.agent_session_scope

    assert scope.source(connection) is None
    assert scope.project_for_create(connection, None, world.theirs, True) == world.theirs


async def test_project_for_create_keeps_an_otto_to_its_owned_projects(world: Any) -> None:
    connection = _connection(world.app, _runner_headers(world.db_uri, world.alice_otto, ALICE))
    scope = world.app.state.agent_session_scope

    assert scope.project_for_create(connection, None, world.own, True) == world.own
    assert scope.project_for_create(connection, None, None, False) is None
    with pytest.raises(OmnigentError) as refused:
        scope.project_for_create(connection, None, world.theirs, True)
    assert refused.value.code == ErrorCode.FORBIDDEN


async def test_an_automation_for_a_shared_project_is_refused_for_an_otto(world: Any) -> None:
    connection = _connection(world.app, _runner_headers(world.db_uri, world.alice_otto, ALICE))
    scope = world.app.state.agent_session_scope

    # Owner-level, as for a person: an unfiled automation and an owned project are fine.
    assert scope.require_automation(connection, None, None) is False
    assert scope.require_automation(connection, None, world.own) is False
    with pytest.raises(OmnigentError) as refused:
        scope.require_automation(connection, None, world.theirs)
    assert refused.value.code == ErrorCode.FORBIDDEN


@pytest.mark.parametrize("factory_on", [True, False])
async def test_a_source_naming_another_session_is_never_otto(world: Any, factory_on: bool) -> None:
    """Otto's token with a source naming Alice's own filed session is not Otto. With Factory off
    its writes get what the token alone gets, and with Factory on they are refused as unverified.
    Otto's own honest source is still Otto."""
    honest = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    filed = _session(world.db_uri, ALICE, project_id=world.own)
    forged = {**honest, ORCHESTRATION_SOURCE_HEADER: filed}
    assert assistant_source(_connection(world.app, honest)) == ALICE
    assert assistant_source(_connection(world.app, forged)) is None
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})

    async def create(headers: dict[str, str], project_id: str) -> httpx.Response:
        return await world.client.post(
            "/v1/sessions",
            json={"agent_id": PROJECT_AGENT_ID, "project_id": project_id},
            headers=headers,
        )

    # The forged source is refused in both states: with Factory on as unverified, and with Factory
    # off by the create route's own check of the named session on its runner.
    for project_id in (world.own, world.theirs):
        refused = await create(forged, project_id)
        assert refused.status_code == 403, (project_id, refused.text)
    assert (await create(honest, world.own)).status_code not in (403, 404)
    refused = await create(honest, world.theirs)
    assert refused.status_code == 403, refused.text
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})


@pytest.mark.parametrize("factory_on", [True, False])
async def test_an_otto_schedules_only_into_its_owners_projects(
    world: Any, factory_on: bool
) -> None:
    """A task may name only the owner's projects and unfiled sessions, Factory on or off.

    With Factory on a shared session is hidden (404); with it off the refusal names the project.
    """
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})
    connection = _connection(world.app, _runner_headers(world.db_uri, world.alice_otto, ALICE))
    owned_session = _session(world.db_uri, ALICE, project_id=world.own)
    unfiled_session = _session(world.db_uri, ALICE)

    for session_id, project_id in (
        (None, None),
        (None, world.own),
        (owned_session, None),
        (unfiled_session, None),
    ):
        assert await require_automation_scope(connection, session_id, project_id) is False
    with pytest.raises(OmnigentError) as shared_project:
        await require_automation_scope(connection, None, world.theirs)
    assert shared_project.value.code == ErrorCode.FORBIDDEN
    assert "its owner owns" in shared_project.value.message
    if factory_on:
        return
    shared_session = _session(world.db_uri, ALICE, project_id=world.theirs)
    with pytest.raises(OmnigentError) as shared_session_refused:
        await require_automation_scope(connection, shared_session, None)
    assert shared_session_refused.value.code == ErrorCode.FORBIDDEN
    assert "its owner owns" in shared_session_refused.value.message


@pytest.mark.parametrize("factory_on", [True, False])
async def test_an_otto_forks_only_within_its_owners_projects(world: Any, factory_on: bool) -> None:
    """A fork keeps its source's project, so Otto forks its owned and unfiled sessions only.

    With Factory on a session in a shared project is hidden (404); with it off the refusal
    names the project (403).
    """
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)

    async def fork(session_id: str) -> httpx.Response:
        return await world.client.post(f"/v1/sessions/{session_id}/fork", json={}, headers=otto)

    for session_id in (
        _session(world.db_uri, ALICE, project_id=world.own),
        _session(world.db_uri, ALICE),
    ):
        allowed = await fork(session_id)
        assert allowed.status_code not in (403, 404), allowed.text
    refused = await fork(_session(world.db_uri, ALICE, project_id=world.theirs))
    if factory_on:
        assert refused.status_code == 404, refused.text
    else:
        assert refused.status_code == 403, refused.text
        assert "its owner owns" in refused.json()["error"]["message"]


# --- Factory's project-equality checks ----------------------------------------------


async def test_the_identity_start_check_passes_an_otto_in_its_owners_project(world: Any) -> None:
    reviewer = _reviewer(world.db_uri, world.own, ALICE)
    project = SqlAlchemyProjectStore(world.db_uri).get(world.own, user_id=ALICE)
    identity = SqlAlchemyProjectIdentityStore(world.db_uri).get_identity(world.own, reviewer)
    assert project is not None and identity is not None

    world.app.state.factory.check_identity_start(
        project, identity, source_session_id=world.alice_otto, from_agent=True
    )


@pytest.mark.parametrize("level", [LEVEL_MANAGE, LEVEL_READ, None])
async def test_the_identity_start_check_gives_an_otto_its_owners_level_on_a_shared_project(
    world: Any, level: int | None
) -> None:
    # Bob's project at MANAGE (the world's share), at READ, or not shared with Alice at all.
    project_id = world.theirs
    if level != LEVEL_MANAGE:
        project_id = await _project(world.client, world.db_uri, BOB, f"Bob at {level}")
        if level is not None:
            shared = SqlAlchemyProjectStore(world.db_uri).get(project_id, user_id=BOB)
            assert shared is not None
            SqlProjectShareProvider(world.db_uri).grant(shared, ALICE, level, actor=BOB)
    reviewer = _reviewer(world.db_uri, project_id, BOB)
    project = SqlAlchemyProjectStore(world.db_uri).get(project_id, user_id=BOB)
    identity = SqlAlchemyProjectIdentityStore(world.db_uri).get_identity(project_id, reviewer)
    assert project is not None and identity is not None

    def check() -> None:
        world.app.state.factory.check_identity_start(
            project, identity, source_session_id=world.alice_otto, from_agent=True
        )

    if level == LEVEL_MANAGE:
        check()
    else:
        with pytest.raises(OmnigentError) as refused:
            check()
        assert refused.value.code == ErrorCode.FORBIDDEN


async def test_the_lead_start_check_passes_only_the_owners_otto(world: Any) -> None:
    store = SqlAlchemyProjectStore(world.db_uri)
    identities = SqlAlchemyProjectIdentityStore(world.db_uri)
    factory = world.app.state.factory
    reviewers: dict[str, str] = {}
    for project_id, owner, otto, passes in (
        (world.own, ALICE, world.alice_otto, True),
        # Bob's project is shared with Alice at MANAGE; only Bob or his Otto starts its Lead.
        (world.theirs, BOB, world.alice_otto, False),
        (world.own, ALICE, world.bob_otto, False),
    ):
        project = store.get(project_id, user_id=owner)
        if project_id not in reviewers:
            reviewers[project_id] = _reviewer(world.db_uri, project_id, owner)
        reviewer = identities.get_identity(project_id, reviewers[project_id])
        assert project is not None and reviewer is not None
        lead = dataclasses.replace(reviewer, id=LEAD_IDENTITY_UUID)
        if passes:
            factory.check_identity_start(project, lead, source_session_id=otto, from_agent=True)
            continue
        with pytest.raises(OmnigentError) as refused:
            factory.check_identity_start(project, lead, source_session_id=otto, from_agent=True)
        assert "in person" in refused.value.message


async def test_an_otto_is_no_identity_in_any_project(world: Any) -> None:
    factory = world.app.state.factory

    assert factory.session_identity(world.alice_otto, world.own) is None
    assert factory.session_identity(world.alice_otto, world.theirs) is None


async def test_an_otto_reaches_its_owners_sessions_over_http(world: Any) -> None:
    client = world.client
    own_session = _session(world.db_uri, ALICE, project_id=world.own)
    theirs_session = _session(world.db_uri, BOB, project_id=world.theirs)
    unfiled = _session(world.db_uri, ALICE)
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    bob_otto = _runner_headers(world.db_uri, world.bob_otto, BOB)

    assert (await client.get(f"/v1/sessions/{own_session}", headers=otto)).status_code == 200
    assert (await client.get(f"/v1/sessions/{unfiled}", headers=otto)).status_code == 200
    renamed = await client.patch(
        f"/v1/sessions/{own_session}", json={"title": "Renamed"}, headers=otto
    )
    assert renamed.status_code == 200, renamed.text
    archived = await client.patch(f"/v1/sessions/{unfiled}", json={"archived": True}, headers=otto)
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived"] is True
    # Bob's session in his shared project is his, not Alice's, so Otto doesn't manage it.
    assert (await client.get(f"/v1/sessions/{theirs_session}", headers=otto)).status_code == 404
    refused = await client.patch(
        f"/v1/sessions/{theirs_session}", json={"title": "Renamed"}, headers=otto
    )
    assert refused.status_code == 404, refused.text
    # Another person's Otto never reaches Alice's project.
    assert (await client.get(f"/v1/sessions/{own_session}", headers=bob_otto)).status_code == 404


async def test_an_otto_starts_a_role_in_its_owners_project_and_resumes_it(world: Any) -> None:
    reviewer = _reviewer(world.db_uri, world.own, ALICE)
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    url = f"/v1/projects/{world.own}/factory/identities/{reviewer}/session"

    started = await world.client.post(url, headers=otto)
    assert started.status_code == 200 and started.json()["created"] is True, started.text
    resumed = await world.client.post(url, headers=otto)
    assert resumed.json() == {**started.json(), "created": False}


async def test_only_the_current_otto_of_the_owner_starts_a_role(world: Any) -> None:
    reviewer = _reviewer(world.db_uri, world.own, ALICE)
    url = f"/v1/projects/{world.own}/factory/identities/{reviewer}/session"
    unbound = _otto(world.db_uri, ALICE)
    current = _otto(world.db_uri, ALICE)
    _move_otto(world.db_uri, ALICE, current)
    plain = _session(world.db_uri, ALICE)
    cases = {
        "label-only": (_runner_headers(world.db_uri, unbound, ALICE), 403),
        "former": (_runner_headers(world.db_uri, world.alice_otto, ALICE), 403),
        "ordinary agent": (_runner_headers(world.db_uri, plain, ALICE), 403),
        # Bob can't see Alice's project, so neither can his Otto.
        "another person's Otto": (_runner_headers(world.db_uri, world.bob_otto, BOB), 404),
    }
    for name, (headers, status) in cases.items():
        response = await world.client.post(url, headers=headers)
        assert response.status_code == status, (name, response.text)


async def test_an_otto_cannot_start_a_role_in_a_shared_project(world: Any) -> None:
    reviewer = _reviewer(world.db_uri, world.theirs, BOB)
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    response = await world.client.post(
        f"/v1/projects/{world.theirs}/factory/identities/{reviewer}/session", headers=otto
    )
    assert response.status_code == 403, response.text


@pytest.mark.parametrize("factory_on", [True, False])
async def test_an_otto_changes_shared_projects_at_its_owners_level(
    world: Any, factory_on: bool
) -> None:
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    body = {"title": "Ship it"}
    read_only = await _project(world.client, world.db_uri, BOB, "Read only")
    shared_read = SqlAlchemyProjectStore(world.db_uri).get(read_only, user_id=BOB)
    assert shared_read is not None
    SqlProjectShareProvider(world.db_uri).grant(shared_read, ALICE, LEVEL_READ, actor=BOB)
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})
    board = "factory/tickets" if factory_on else "tickets"
    # Bob shares one project with Alice at MANAGE and one at READ: Otto gets what she gets.
    for project_id, writes in ((world.own, True), (world.theirs, True), (read_only, False)):
        path = f"/v1/projects/{project_id}/{board}"
        through_otto = await world.client.post(path, json=body, headers=otto)
        if writes:
            assert through_otto.status_code in (200, 201), (project_id, through_otto.text)
        else:
            assert through_otto.status_code == 403, (project_id, through_otto.text)
        in_person = await world.client.post(path, json=body, headers=AS_ALICE)
        assert (in_person.status_code in (200, 201)) == writes, (project_id, in_person.text)
        # Reads keep the route's own rule: both shared projects are readable.
        assert (await world.client.get(path, headers=otto)).status_code == 200
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})


@pytest.mark.parametrize("factory_on", [True, False])
async def test_an_otto_messages_only_its_owners_sessions(world: Any, factory_on: bool) -> None:
    """A shared project's sessions are someone else's, so Otto's sends there are refused."""
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    bobs_role = _session(world.db_uri, BOB, project_id=world.theirs)
    if not factory_on:
        world.app.state.feature_flags = resolve_feature_flags({})
    sent = await world.client.post(
        f"/v1/sessions/{bobs_role}/events",
        json={"type": "session_message", "data": {"message": "DO_NOT_DELIVER"}},
        headers=otto,
    )
    # With Factory on the scope hides the session; with it off the same-owner rule refuses.
    assert sent.status_code == (404 if factory_on else 403), sent.text
    if not factory_on:
        assert "not owned" in sent.json()["error"]["message"]
    lead = await world.client.post(
        f"/v1/projects/{world.theirs}/lead-messages",
        json={"message": "DO_NOT_DELIVER"},
        headers=otto,
    )
    assert lead.status_code == 403, lead.text
    assert "Only a project's Lead can message" in lead.json()["error"]["message"]
    world.app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})


# --- In-person refusals -------------------------------------------------------------

IN_PERSON_ROUTES = (
    "turn Factory off",
    "settings",
    "share",
    "sign-off",
    "mandate accept",
)


@pytest.mark.parametrize("route", IN_PERSON_ROUTES)
async def test_an_otto_source_is_refused_on_an_in_person_route(world: Any, route: str) -> None:
    """Each in-person route refuses an Otto source, as it refuses any agent."""
    client = world.client
    otto = _runner_headers(world.db_uri, world.alice_otto, ALICE)
    ticket = await client.post(
        f"/v1/projects/{world.own}/factory/tickets", json={"title": "Ship it"}, headers=AS_ALICE
    )
    assert ticket.status_code == 200, ticket.text
    proposal = await client.post(
        f"/v1/projects/{world.own}/factory/mandate-proposals",
        json={"text": "Keep changes small."},
        headers=AS_ALICE,
    )
    assert proposal.status_code == 200, proposal.text
    own = f"/v1/projects/{world.own}/factory"
    routes = {
        "turn Factory off": ("PUT", own, {"enabled": False}, "turn Factory off"),
        "settings": (
            "PATCH",
            f"{own}/settings",
            {"mandate": "Keep changes small."},
            "not an agent",
        ),
        "share": ("PUT", f"{own}/shares/{BOB}", {"level": "viewer"}, "not an agent"),
        "sign-off": (
            "PATCH",
            f"{own}/tickets/{ticket.json()['id']}",
            {"add_labels": [{"key": "product-ok", "value": ""}]},
            "Only a person can add product-ok",
        ),
        "mandate accept": (
            "POST",
            f"{own}/mandate-proposals/{proposal.json()['id']}/accept",
            None,
            "not an agent",
        ),
    }
    method, path, body, message = routes[route]
    response = await client.request(method, path, json=body, headers=otto)
    assert response.status_code == 403, response.text
    assert message in response.text, response.text
