"""Factory role creation and Start preserve session settings, binding and caller authority."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Iterator
from contextlib import AbstractContextManager, aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
from omnigent.db.db_models import current_workspace_id
from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    SqlAlchemyProjectIdentityStore,
    identity_key,
)
from omnigent.factory.instructions import FactoryInstructionsProvider
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.role_agents import role_agent_id
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_overlay import (
    identity_create_fields,
    identity_launch_label_updates,
    identity_session_launch_window,
)
from omnigent.harnesses.claude_native.bridge import claude_launch_permission_mode
from omnigent.native.native_coding_agents import (
    CLAUDE_NATIVE_AGENT_NAME,
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_AGENT_NAME,
    CODEX_NATIVE_CODING_AGENT,
)
from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
)
from omnigent.planes.api import (
    DELEGATED_ROLE_SESSION_PATH,
    PLANE_API_VERSION,
    ROLE_SESSION_PATH,
    RoleSessionRequest,
)
from omnigent.planes.handlers import SharedTokenAuth, create_session_plane_app
from omnigent.planes.http_client import HttpRoleSessions
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_LOCAL,
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.runner_session_init import RunnerSessionInitializer
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.server.session_instructions import register_session_instructions_provider
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    AUTO_COMPACT_WINDOW_LABEL_KEY,
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    auto_compact_window_from_labels,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
from tests._helpers.session import bundle_files
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.budgets import budget
from tests.factory.test_session_ids import DECIMAL, OWNER, _project
from tests.server.helpers import observe_activity
from tests.server.routes.test_factory_routes import AS_BOB, BOB, _from_agent, _share, _token_only
from tests.server.test_runner_session_init import _Agents, _Client, _conversation, _Registry

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
PROJECT_AGENT_ID = "187b7cb7ac30abf4debfaa578d052ec6"
IDENTITY_AGENT_ID = "287b7cb7ac30abf4debfaa578d052ec6"
NATIVE_AGENT_ID = "387b7cb7ac30abf4debfaa578d052ec6"
BYPASS_AGENT_ID = "487b7cb7ac30abf4debfaa578d052ec6"
YOLO_AGENT_ID = "587b7cb7ac30abf4debfaa578d052ec6"
SDK_BYPASS_AGENT_ID = "687b7cb7ac30abf4debfaa578d052ec6"
NATIVE_PARENT_AGENT_ID = "787b7cb7ac30abf4debfaa578d052ec6"
BROKEN_AGENT_ID = "b87b7cb7ac30abf4debfaa578d052ec6"
SDK_PARENT_AGENT_ID = "887b7cb7ac30abf4debfaa578d052ec6"
# The sub-agents each parent agent declares.
SUB_AGENTS = {
    "careful": "harness: claude-sdk\n    permission_mode: default",
    "default_native": "harness: codex-native",
    "read_only": "harness: codex-native\n    permission_mode: read-only",
    "sneaky": "harness: claude-native\n    permission_mode: bypassPermissions",
    "sdkbypass": "harness: claude-sdk\n    permission_mode: bypassPermissions",
}
# Each test agent's name and executor config; bypass, yolo and sdk opt into skipping
# approval, and the parents keep it but declare ``SUB_AGENTS``.
AGENT_SPECS = {
    PROJECT_AGENT_ID: ("project-agent", "harness: claude-sdk\n    permission_mode: default"),
    IDENTITY_AGENT_ID: ("role-agent", "harness: claude-sdk\n    permission_mode: default"),
    NATIVE_AGENT_ID: (CLAUDE_NATIVE_AGENT_NAME, "harness: claude-native"),
    BYPASS_AGENT_ID: (
        "bypass-agent",
        "harness: claude-native\n    permission_mode: bypassPermissions",
    ),
    YOLO_AGENT_ID: ("yolo-agent", "harness: codex-native\n    yolo: true"),
    SDK_BYPASS_AGENT_ID: (
        "sdk-agent",
        "harness: claude-sdk\n    permission_mode: bypassPermissions",
    ),
    NATIVE_PARENT_AGENT_ID: ("native-parent", "harness: claude-native"),
    SDK_PARENT_AGENT_ID: ("sdk-parent", "harness: claude-sdk\n    permission_mode: default"),
}
PARENT_AGENT_IDS = (NATIVE_PARENT_AGENT_ID, SDK_PARENT_AGENT_ID)


def _native_copy_id(project_id: str, identity_id: str, native_agent_name: str) -> str:
    """The id of a role's automatic copy of a native default, which its sessions run."""
    from omnigent.factory.role_agents import native_copy_id

    return native_copy_id(project_id, identity_key(identity_id) or identity_id, native_agent_name)


def _spec(name: str, executor: str, sub_agents: Collection[str] = ()) -> bytes:
    tools = f"tools:\n  agents: [{', '.join(sub_agents)}]\n" if sub_agents else ""
    return f"spec_version: 1\nname: {name}\nexecutor:\n  config:\n    {executor}\n{tools}".encode()


HEADERS = {"X-Forwarded-Email": ALICE}


@pytest_asyncio.fixture
async def client_for(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    clients: list[httpx.AsyncClient] = []

    def make(
        features: str | FeatureFlags,
        *,
        conversations: SqlAlchemyConversationStore | None = None,
        permissions: SqlAlchemyPermissionStore | None = None,
        scheduled_tasks: SqlAlchemyScheduledTaskStore | None = None,
        plane: str = "all",
        authenticated: bool = True,
        auth_provider: UnifiedAuthProvider | None = None,
        account_store: Any = None,
        mount_factory_gateway: bool = False,
        space_store: Any = None,
        factory_owner_scope: Callable[[str | None], AbstractContextManager[object]] | None = None,
    ) -> httpx.AsyncClient:
        """A server with *features*. Without *authenticated*, it has no sign-in, like a
        local server for one person."""
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        agents = SqlAlchemyAgentStore(db_uri)
        for agent_id, (name, executor) in AGENT_SPECS.items():
            subs = SUB_AGENTS if agent_id in PARENT_AGENT_IDS else {}
            files = {"config.yaml": _spec(name, executor, subs)}
            files.update(
                {f"agents/{sub}/config.yaml": _spec(sub, cfg) for sub, cfg in subs.items()}
            )
            artifacts.put(f"{agent_id}/bundle", bundle_files(files))
            if agents.get(agent_id) is None:
                agents.create(agent_id, name, f"{agent_id}/bundle")
        app: FastAPI = create_app(
            agent_store=agents,
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=conversations or SqlAlchemyConversationStore(db_uri),
            artifact_store=artifacts,
            agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
            permission_store=(
                (permissions or SqlAlchemyPermissionStore(db_uri)) if authenticated else None
            ),
            project_store=SqlAlchemyProjectStore(db_uri),
            scheduled_task_store=scheduled_tasks,
            host_store=HostStore(db_uri),
            auth_provider=(auth_provider or UnifiedAuthProvider(source="header"))
            if authenticated
            else None,
            account_store=account_store,
            feature_flags=(
                features
                if isinstance(features, FeatureFlags)
                else resolve_feature_flags({"OMNIGENT_FEATURES": features})
            ),
            plane=plane,
            mount_factory_gateway=mount_factory_gateway,
            space_store=space_store,
            factory_owner_scope=factory_owner_scope,
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return client

    yield make
    for client in clients:
        await client._transport.app.state.factory.stop_role_starts()
        await client._transport.app.state.role_session_create.aclose()
        role_sessions = client._transport.app.state.role_sessions
        if isinstance(role_sessions, HttpRoleSessions):
            await role_sessions.aclose()
        client._transport.app.state.factory.close()
        await client.aclose()


async def _project_with_identity(
    client: httpx.AsyncClient, db_uri: str, *, factory_on: bool, owner: str | None = ALICE
) -> tuple[str, str]:
    response = await client.post(
        "/v1/projects",
        json={"name": "Board", "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/p"}},
        headers=HEADERS if owner is None else {"X-Forwarded-Email": owner},
    )
    assert response.status_code == 200, response.text
    project_id = response.json()["id"]
    if factory_on:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=owner, changes={"enabled": True}
        )
    identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id,
        actor_user_id=owner,
        name="Reviewer",
        agent_id=IDENTITY_AGENT_ID,
        session_overrides={"workspace": "/work/reviewer"},
    )
    return project_id, identity.id


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "actor", ["owner", "manager", "revoked", "revoked-during-start", "agent", "no-host"]
)
async def test_role_creation_starts_once_with_the_creators_authority(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, form: str, actor: str
) -> None:
    # This route grid catches elevation and revocation between committed create and Start.
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.share_provider import SqlProjectShareProvider

    client = client_for("factory")
    app = client._transport.app
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    _use_role_form(client, form)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.get(project_id, user_id=ALICE)
    assert project is not None
    config = dict(project.config)
    if actor == "no-host":
        config.pop("agent_id")
    else:
        config["host_id"] = _online_host(app, monkeypatch)
    projects.update(project_id, config=config, user_id=ALICE)
    manager = actor in {"manager", "revoked", "revoked-during-start"}
    headers = AS_BOB if manager else _agent_in(db_uri, project_id) if actor == "agent" else HEADERS
    shares = SqlProjectShareProvider(db_uri)
    _share(db_uri, project_id, LEVEL_MANAGE)
    if actor == "revoked":
        shares.revoke(project, BOB, actor=ALICE)
    inserted = revoked = False

    def revoke_before_start(_connection, _cursor, statement, *_args):
        nonlocal inserted, revoked
        if "INSERT INTO project_identities " in statement:
            inserted = True
        elif (
            inserted
            and not revoked
            and "SELECT" in statement
            and "project_identities" in statement
        ):
            revoked = True
            shares.revoke(project, BOB, actor=ALICE)

    engine = get_or_create_engine(db_uri)
    if actor == "revoked-during-start":
        sa.event.listen(engine, "before_cursor_execute", revoke_before_start)
    try:
        response = await client.post(
            f"/v1/projects/{project_id}/identities",
            json={"name": "Created reviewer", "instructions": "Review the changes"},
            headers=headers,
        )
    finally:
        if actor == "revoked-during-start":
            sa.event.remove(engine, "before_cursor_execute", revoke_before_start)
    assert response.status_code == (404 if actor == "revoked" else 200), response.text
    if actor == "revoked":
        return
    if actor == "revoked-during-start":
        assert revoked
    role_id = response.json()["id"]
    identity = app.state.factory.identities.get_identity(project_id, role_id)
    assert identity is not None
    if actor not in {"owner", "manager"}:
        assert identity.active_session_id is None
        assert response.json()["active_session_id"] is None
        assert not app.state.factory._role_finishers
        return
    assert identity.active_session_id is not None
    assert response.json()["active_session_id"] == identity.active_session_id
    store = app.state.factory.conversation_store
    session = store.get_conversation(identity.active_session_id)
    assert session is not None
    assert store.get_session_owner(session.id, owner_only=True) == ALICE
    # The role runs its own agent, a copy of the project's default minted at creation.
    assert identity.agent_id is not None and identity.agent_id != PROJECT_AGENT_ID
    minted = app.state.factory.agent_store.get_for_factory(identity.agent_id)
    assert minted is not None and minted.project_id == project_id
    assert (session.project_id, session.host_id, session.agent_id, session.workspace) == (
        project_id,
        config["host_id"],
        identity.agent_id,
        "/work/p",
    )
    assert session.labels[PROJECT_IDENTITY_LABEL_KEY] == identity.id
    assert session.labels.get(FACTORY_STARTED_BY_LABEL_KEY) == (BOB if manager else None)
    assert (await _start(client, project_id, role_id, AS_BOB)).status_code == 403
    assert (
        len(
            [
                row
                for row in store.list_conversations(limit=10).data
                if row.project_id == project_id
            ]
        )
        == 1
    )


@pytest.mark.parametrize("state", ["flag-off", "project-off", "flag-off-patch"])
async def test_role_write_off_path_matches_mains_statement_count(
    client_for: Any, db_uri: str, state: str
) -> None:
    # An exact real-route SQL budget detects hidden work before the Factory gate.
    flag_off = state != "project-off"
    client = client_for("" if flag_off else "factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=flag_off)
    url = f"/v1/projects/{project_id}/identities"
    with recorded_statements(db_uri) as statements:
        if state == "flag-off-patch":
            response = await client.patch(
                f"{url}/{identity_id}",
                json={"session_overrides": {"permission_mode": "plan"}},
                headers=HEADERS,
            )
        else:
            response = await client.post(url, json={"name": "Not started"}, headers=HEADERS)
    assert response.status_code == 404, response.text
    assert len(statements) == (0 if flag_off else 3), statements


# Complete-init statements, the same as main's instructions-only init for each case.
def _initialized_runner() -> _Client:
    runner = _Client()
    runner.release.set()
    return runner


LAUNCH_WINDOW_ROLE_BUDGET = 15
LAUNCH_WINDOW_LEAD_BUDGET = 12


@pytest.mark.parametrize(
    ("client_flag", "factory_on", "label_source", "expected"),
    [
        # Factory off on the deployment reads nothing.
        ("", True, "role", 0),
        ("factory", True, "none", 9),  # a session that isn't an identity's
        ("factory", True, "role", LAUNCH_WINDOW_ROLE_BUDGET),
        ("factory", True, "lead", LAUNCH_WINDOW_LEAD_BUDGET),
        # Deployment on, project off: one project read, with its connection PRAGMAs.
        ("factory", False, "role", 3),
    ],
)
async def test_launch_window_statement_budget(
    client_for: Any,
    db_uri: str,
    client_flag: str,
    factory_on: bool,
    label_source: str,
    expected: int,
) -> None:
    client = client_for(client_flag)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=factory_on)
    identity_by_source = {"none": None, "role": identity_id, "lead": LEAD_IDENTITY_UUID}
    labels = (
        {PROJECT_IDENTITY_LABEL_KEY: identity_by_source[label_source]}
        if identity_by_source[label_source]
        else {}
    )
    factory = client._transport.app.state.factory
    # The full session init: the instructions and the window come from the same reads.
    conversation = replace(_conversation(), project_id=project_id, labels=labels)
    initializer = RunnerSessionInitializer(  # type: ignore[arg-type]
        _Registry(), server_version="test", agent_store=_Agents(conversation.agent_id)
    )
    unregister = register_session_instructions_provider(FactoryInstructionsProvider(factory))
    try:
        with recorded_statements(db_uri) as statements:
            await initializer.initialize(conversation, _initialized_runner(), timeout=1)  # type: ignore[arg-type]
    finally:
        unregister()
    assert len(statements) == expected, statements


async def test_a_role_start_posts_the_current_window_to_its_runner(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real start route's runner init carries the role's override set before the start.

    The start stores no window label, as a session from before the label existed has none,
    so the window must come from the current override.
    """
    from omnigent.server.routes.sessions import routes_core

    monkeypatch.setattr("omnigent.factory.runtime.identity_launch_labels", lambda _settings: {})
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "auto_compact_window": 120_000},
    )
    posts: list[dict[str, Any]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v1/sessions":
            posts.append(json.loads(request.content))
        return httpx.Response(201, json={})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://runner")

    async def runner_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(routes_core, "_get_runner_client", runner_client)
    # The server's lifespan registers the provider; this client doesn't run it.
    unregister = register_session_instructions_provider(
        FactoryInstructionsProvider(client._transport.app.state.factory)
    )
    try:
        started = await _start(client, project_id, identity_id)
    finally:
        unregister()
    assert started.status_code == 200, started.text
    inits = [body for body in posts if "session_init" in body]
    assert inits, posts
    for body in inits:
        labels = body["session_init"]["snapshot"]["labels"]
        assert labels[AUTO_COMPACT_WINDOW_LABEL_KEY] == "120000"


@pytest.mark.parametrize("case", ["role", "ordinary", "factory-off"])
async def test_a_terminal_ensure_forwards_only_the_servers_window(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """The terminal ensure proxies the server's window, never a client's, only for a role."""
    from omnigent.server.routes.sessions import routes_resources
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "auto_compact_window": 120_000},
    )
    created = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    identity = case != "ordinary"
    if identity:
        SqlAlchemyConversationStore(db_uri).set_labels(
            session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id}
        )
    if case == "factory-off":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": False}
        )
    proxied: list[dict[str, Any]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/resources/terminals"):
            proxied.append(json.loads(request.content))
        return httpx.Response(201, json={"id": "term_auto", "type": "terminal"})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url="http://runner")

    async def runner_client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return runner

    async def ensure(**kwargs: Any) -> tuple[None, Any]:
        return None, kwargs["conv"]

    window_reads: list[str] = []
    real_window = routes_resources.session_init_launch_window

    async def counted_window(conv: Any) -> int | None:
        window_reads.append(conv.id)
        return await real_window(conv)

    monkeypatch.setattr(routes_resources, "_get_runner_client_for_resource_access", runner_client)
    monkeypatch.setattr(routes_resources, "ensure_runner_connected", ensure)
    monkeypatch.setattr(routes_resources, "session_init_launch_window", counted_window)
    unregister = register_session_instructions_provider(
        FactoryInstructionsProvider(client._transport.app.state.factory)
    )
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/resources/terminals",
            json={
                "terminal": "claude",
                "session_key": "main",
                "ensure_native_terminal": True,
                "auto_compact_window": 90_000,
            },
            headers=HEADERS,
        )
    finally:
        unregister()
    assert response.status_code < 400, response.text
    [body] = proxied
    if case == "factory-off":
        # An explicit null: the runner must not fall back to the stored label.
        assert body["auto_compact_window"] is None
        assert window_reads == [session_id]
    elif identity:
        assert body["auto_compact_window"] == 120_000
        assert window_reads == [session_id]
    else:
        assert "auto_compact_window" not in body
        assert window_reads == []


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("disabled-owner", None),
        ("factory-off", None),
        ("no-lead", None),
        ("open", 250_000),  # the default window, so a None above names the gate that closed
    ],
)
async def test_launch_window_is_none_only_for_a_closed_gate(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    expected: int | None,
) -> None:
    client = client_for("factory")
    # Factory is switched off after its Lead exists, so only the active check closes the gate.
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    if case == "factory-off":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": False}
        )
    factory = client._transport.app.state.factory
    if case == "disabled-owner":
        monkeypatch.setattr(factory, "_enabled_for", lambda owner_id: False)
    if case == "no-lead":
        from omnigent.db.db_models import SqlProjectIdentity
        from omnigent.db.utils import get_or_create_engine

        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.delete(SqlProjectIdentity).where(
                    SqlProjectIdentity.workspace_id == 0,
                    SqlProjectIdentity.project_id == project_id,
                    SqlProjectIdentity.id == LEAD_IDENTITY_UUID,
                )
            )
    session = SimpleNamespace(
        id="launch-window-gate",
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
    )
    assert FactoryInstructionsProvider(factory).launch_window(session) == expected


async def test_a_session_started_as_an_identity_takes_its_overrides_label_and_binding(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    _share(db_uri, project_id, LEVEL_MANAGE)
    defaults = await client.patch(
        f"/v1/projects/{project_id}/factory/session-defaults",
        json={
            "model": "example-model",
            "effort": "high",
            "expected": {"model": None, "effort": None},
        },
        headers=AS_BOB,
    )
    assert defaults.status_code == 200, defaults.text

    response = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": identity_id},
        headers=HEADERS,
    )
    assert response.status_code == 201, response.text
    session = response.json()
    assert session["model_override"] == "example-model"
    assert session["reasoning_effort"] == "high"
    stored = SqlAlchemyConversationStore(db_uri).get_conversation(session["id"])
    assert stored is not None and stored.host_id is None
    owner_grant = SqlAlchemyPermissionStore(db_uri).get(ALICE, session["id"])
    assert owner_grant is not None and owner_grant.level == LEVEL_OWNER
    # The identity's overrides beat the project's defaults.
    assert (session["agent_id"], session["workspace"]) == (IDENTITY_AGENT_ID, "/work/reviewer")
    assert session["labels"][PROJECT_IDENTITY_LABEL_KEY] == identity_id
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == session["id"]

    # What the request sets itself still wins, once the identity isn't working.
    SqlAlchemyConversationStore(db_uri).update_conversation(session["id"], archived=True)
    explicit = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "workspace": "/work/mine",
        },
        headers=HEADERS,
    )
    assert explicit.status_code == 201, explicit.text
    assert (explicit.json()["agent_id"], explicit.json()["workspace"]) == (
        IDENTITY_AGENT_ID,
        "/work/mine",
    )
    missing = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": "0" * 31 + "2"},
        headers=HEADERS,
    )
    assert missing.status_code == 404

    # Identity placement must not be mixed with a parent's runner on another host.
    app = client._transport.app
    parent_host_id = _online_host(app, monkeypatch)
    identity_host_id = _online_host(app, monkeypatch)
    parent_headers = _agent_in(db_uri, project_id, host_id=parent_host_id)
    parent_id = parent_headers[ORCHESTRATION_SOURCE_HEADER]
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=IDENTITY_AGENT_ID,
        session_overrides={"host_id": identity_host_id, "workspace": "/work/identity-host"},
    )
    refused = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "parent_session_id": parent_id,
        },
        headers=HEADERS,
    )
    assert refused.status_code == 400, refused.text
    assert "identity session cannot have a parent" in refused.text
    conversations = SqlAlchemyConversationStore(db_uri)
    assert conversations.list_child_conversation_ids_by_parent([parent_id]) == {parent_id: []}
    identity = identities.get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == explicit.json()["id"]
    assert conversations.get_conversation(parent_id).host_id == parent_host_id


@pytest.mark.parametrize(
    "entry,own_agent",
    [
        ("session-create", False),
        ("session-create", True),
        ("role-start", False),
        ("role-start", True),
        ("explicit-request", True),
    ],
)
@pytest.mark.parametrize("project_harness", ["codex-native"])
async def test_project_harness_edits_keep_an_unpinned_own_agents_harness(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    own_agent: bool,
    project_harness: str,
) -> None:
    """Project harness edits affect default roles while own native agents keep their harness."""
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    config = {
        "agent_id": NATIVE_AGENT_ID,
        "host_id": _online_host(app, monkeypatch),
        "workspace": "/work/p",
        "harness": "claude-native",
    }
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(project_id, user_id=ALICE, config=config)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=NATIVE_PARENT_AGENT_ID if own_agent else None,
        session_overrides={},
    )
    changed = await client.patch(
        f"/v1/projects/{project_id}",
        headers=HEADERS,
        json={
            "config": {
                **config,
                "harness": project_harness,
                "model": "project-model",
                "effort": "high",
                "permission_mode": "plan" if project_harness == "claude-native" else "read-only",
            }
        },
    )
    assert changed.status_code == 200, changed.text
    # A fresh server must resolve a custom native agent from its spec, not its name.
    app.state.factory.agent_cache.evict(NATIVE_PARENT_AGENT_ID)
    if entry == "role-start":
        started = await _start(client, project_id, identity_id)
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
    else:
        started = await client.post(
            "/v1/sessions",
            headers=HEADERS,
            json={
                "project_id": project_id,
                "project_identity_id": identity_id,
                **({"harness_override": project_harness} if entry == "explicit-request" else {}),
            },
        )
        assert started.status_code == 201, started.text
        session_id = started.json()["id"]
    launched = await client.get(f"/v1/sessions/{session_id}", headers=HEADERS)
    assert launched.status_code == 200, launched.text
    different = own_agent and project_harness != "claude-native" and entry != "explicit-request"
    assert launched.json()["harness"] == ("claude-native" if different else project_harness)
    assert launched.json()["model_override"] == (None if different else "project-model")
    assert launched.json()["reasoning_effort"] == (None if different else "high")
    role = await client.get(f"/v1/projects/{project_id}/identities/{identity_id}", headers=HEADERS)
    assert role.status_code == 200, role.text
    assert role.json()["effective_harness"] == ("claude-native" if own_agent else project_harness)
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and "harness" not in stored.session_overrides


@pytest.mark.parametrize("entry,damage", [("session-create", "yaml"), ("role-start", "archive")])
async def test_a_broken_project_bundle_does_not_block_an_own_agent_start(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    damage: str,
) -> None:
    """A broken unused project bundle cannot prevent either path from launching a valid role."""
    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=ALICE,
        config={"agent_id": PROJECT_AGENT_ID, "host_id": _online_host(app, monkeypatch)},
    )
    app.state.factory.identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, agent_id=NATIVE_PARENT_AGENT_ID
    )
    project_agent = app.state.agent_store.get(PROJECT_AGENT_ID)
    assert project_agent is not None
    app.state.factory.artifact_store.put(
        project_agent.bundle_location,
        bundle_files({"config.yaml": b"invalid: ["}) if damage == "yaml" else b"not an archive",
    )
    app.state.factory.agent_cache.evict(PROJECT_AGENT_ID)
    if entry == "role-start":
        started = await _start(client, project_id, identity_id)
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
    else:
        started = await client.post(
            "/v1/sessions",
            headers=HEADERS,
            json={"project_id": project_id, "project_identity_id": identity_id},
        )
        assert started.status_code == 201, started.text
        session_id = started.json()["id"]
    session = app.state.factory.conversation_store.get_conversation(session_id)
    assert session is not None and session.agent_id == NATIVE_PARENT_AGENT_ID


@pytest.mark.parametrize(
    ("name", "spec", "project", "role", "override", "expected"),
    [
        (
            CLAUDE_NATIVE_AGENT_NAME,
            "claude-native",
            "claude-native",
            "codex-native",
            None,
            "codex-native",
        ),
        (CODEX_NATIVE_AGENT_NAME, "codex-native", None, "claude-native", None, "claude-native"),
        (CLAUDE_NATIVE_AGENT_NAME, "claude-native", "codex-native", None, None, "claude-native"),
        (CLAUDE_NATIVE_AGENT_NAME, "codex-native", None, None, None, "codex-native"),
        (CLAUDE_NATIVE_AGENT_NAME, "load-error", None, None, None, "claude-native"),
        ("sdk-parent", "claude-sdk", None, None, None, "codex-native"),
        ("role-agent", "claude-sdk", None, "codex-native", "acp:goose", "acp:goose"),
        (CLAUDE_NATIVE_AGENT_NAME, "claude-native", None, None, "unsupported", None),
    ],
)
async def test_role_setup_and_boot_select_the_same_harness(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    spec: str,
    project: str | None,
    role: str | None,
    override: str | None,
    expected: str | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import patch

    from omnigent.native.native_coding_agents import native_coding_agent_for_harness
    from omnigent.server.routes._sessions import orchestration

    child = name == "sdk-parent"
    agent_id = SDK_PARENT_AGENT_ID if child else IDENTITY_AGENT_ID
    if name.endswith("-native-ui"):
        agent_id = NATIVE_AGENT_ID
        monkeypatch.setitem(
            AGENT_SPECS,
            agent_id,
            (name, f"harness: {'claude-native' if spec == 'load-error' else spec}"),
        )
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    if project:
        SqlAlchemyProjectStore(db_uri).update(
            project_id, user_id=ALICE, config={"harness": project}
        )
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=agent_id,
        session_overrides={"harness": role} if role else {},
    )
    body = {"project_id": project_id, "project_identity_id": identity_id}
    if child:
        body["sub_agent_name"] = "default_native"
    if override:
        body["harness_override"] = override
    if spec == "load-error":
        body = {"agent_id": agent_id}
        LocalArtifactStore(str(tmp_path / "artifacts")).delete(f"{agent_id}/bundle")
    with patch.object(
        orchestration,
        "_reject_ungatewayed_model_routing",
        wraps=orchestration._reject_ungatewayed_model_routing,
    ) as setup:
        response = await client.post("/v1/sessions", json=body, headers=HEADERS)
    if expected is None:
        assert response.status_code == 400 and "invalid harness_override" in response.text
        return
    assert response.status_code == 201, response.text
    session = response.json()
    if spec == "load-error":
        assert setup.call_args.args[-1] == expected
        assert any(
            record.levelname == "WARNING" and "failed to load" in record.message
            for record in caplog.records
        )
        return
    assert setup.call_args.args[-1] == session["harness"] == expected
    native = native_coding_agent_for_harness(expected)
    assert session["labels"].get("omnigent.wrapper") == (native.wrapper_label if native else None)


async def test_with_the_flag_off_the_identity_is_ignored_without_a_factory_query(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    copied_provenance = {
        FACTORY_STARTED_BY_LABEL_KEY: BOB,
        FACTORY_STOPPED_BY_LABEL_KEY: BOB,
    }
    with recorded_statements(db_uri) as statements:
        response = await client.post(
            "/v1/sessions",
            json={
                "project_id": project_id,
                "project_identity_id": identity_id,
                "labels": copied_provenance,
            },
            headers=HEADERS,
        )
        assert response.status_code == 201, response.text
        assert not copied_provenance.keys() & response.json()["labels"].keys()
        edited = await client.patch(
            f"/v1/sessions/{response.json()['id']}",
            json={"labels": {FACTORY_STOPPED_BY_LABEL_KEY: BOB}},
            headers=HEADERS,
        )
        assert edited.status_code == 400, edited.text
        forked = await client.post(
            f"/v1/sessions/{response.json()['id']}/fork", json={}, headers=HEADERS
        )
        assert forked.status_code == 201, forked.text
        assert not copied_provenance.keys() & forked.json()["labels"].keys()
        for archived in (True, False):
            changed = await client.patch(
                f"/v1/sessions/{response.json()['id']}",
                json={"archived": archived},
                headers=HEADERS,
            )
            assert changed.status_code == 200, changed.text
        assert not copied_provenance.keys() & changed.json()["labels"].keys()
    assert response.status_code == 201, response.text
    session = response.json()
    # Exactly as before: the project's defaults apply, and nothing marks the session.
    assert (session["agent_id"], session["workspace"]) == (PROJECT_AGENT_ID, "/work/p")
    assert PROJECT_IDENTITY_LABEL_KEY not in session["labels"]
    assert not [
        s
        for s in statements
        if any(
            table in s
            for table in ("project_identit", "project_ticket", "project_shares", "beta_factory")
        )
    ]
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None


async def test_a_project_without_factory_refuses_an_identity_session_without_a_factory_query(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=False)
    with recorded_statements(db_uri) as statements:
        response = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "project_identity_id": identity_id},
            headers=HEADERS,
        )
    assert response.status_code == 400
    assert not [
        s
        for s in statements
        if any(
            table in s
            for table in ("project_identit", "project_ticket", "project_shares", "beta_factory")
        )
    ]
    # An ordinary session in that project is unaffected.
    plain = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert plain.status_code == 201, plain.text


@pytest.mark.parametrize(
    "label",
    [
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
        FACTORY_STARTED_BY_LABEL_KEY,
        FACTORY_STOPPED_BY_LABEL_KEY,
        AUTO_COMPACT_WINDOW_LABEL_KEY,
    ],
)
async def test_clients_cant_set_the_identity_label(
    client_for: Any, db_uri: str, label: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    # Creation drops these copied labels, and an edit refuses them.
    attribution = label in (
        FACTORY_STARTED_BY_LABEL_KEY,
        FACTORY_STOPPED_BY_LABEL_KEY,
        AUTO_COMPACT_WINDOW_LABEL_KEY,
    )
    for value in (identity_id, "") if attribution else (identity_id,):
        seeded = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "labels": {label: value}},
            headers=HEADERS,
        )
        assert seeded.status_code == (201 if attribution else 400), seeded.text
        if attribution:
            assert label not in seeded.json()["labels"]
            assert (
                label
                not in SqlAlchemyConversationStore(db_uri)
                .get_conversation(seeded.json()["id"])
                .labels
            )
    created = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert created.status_code == 201, created.text
    patched = await client.patch(
        f"/v1/sessions/{created.json()['id']}",
        json={"labels": {label: identity_id}},
        headers=HEADERS,
    )
    assert patched.status_code == 400
    for value in ("", None):
        cleared = await client.patch(
            f"/v1/sessions/{created.json()['id']}",
            json={"labels": {label: value}},
            headers=HEADERS,
        )
        assert cleared.status_code in {400, 422}


@pytest.mark.parametrize(
    ("overrides", "explicit", "expected"),
    [
        (
            {"model": "m1", "effort": "high"},
            set(),
            {"model_override": "m1", "reasoning_effort": "high"},
        ),
        ({"model": "m1"}, {"model_override"}, {}),
        ({"agent_id": IDENTITY_AGENT_ID}, set(), {}),
        (
            {"use_worktree": True, "base_branch": "main"},
            set(),
            {"git": {"branch_name": "worktree-000000000000", "base_branch": "main"}},
        ),
        ({"use_worktree": True}, {"git"}, {}),
        # A request that picks how it runs drops the identity's permission mode.
        ({"permission_mode": "plan"}, {"terminal_launch_args"}, {}),
        ({"mcp_services": ["docs"]}, set(), {"mcp_registry_services": ["docs"]}),
        # Identity overrides do not supply labels; the effective launch checks them separately.
        ({"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}}, set(), {}),
    ],
)
async def test_overrides_map_onto_create_fields_the_request_left_open(
    overrides: dict[str, Any],
    explicit: set[str],
    expected: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.factory.session_overlay.uuid.uuid4", lambda: uuid.UUID(int=1))
    assert identity_create_fields(overrides, explicit=explicit) == expected


@pytest.mark.parametrize(
    ("stored_window", "project_config", "role_overrides", "expected"),
    [
        # A session created before the label existed, restarted, gets the default.
        (None, {}, {}, 250_000),
        (None, {"auto_compact_window": 180_000}, {}, 180_000),
        (None, {"auto_compact_window": 180_000}, {"auto_compact_window": 120_000}, 120_000),
        # An override edited after the session was created applies on its next restart.
        ("90000", {}, {"auto_compact_window": 120_000}, 120_000),
    ],
)
async def test_identity_sessions_launch_at_role_over_project_over_default(
    stored_window: str | None,
    project_config: dict[str, Any],
    role_overrides: dict[str, Any],
    expected: int,
) -> None:
    labels = {PROJECT_IDENTITY_LABEL_KEY: "role-id"}
    if stored_window is not None:
        labels[AUTO_COMPACT_WINDOW_LABEL_KEY] = stored_window
    assert identity_session_launch_window(labels, project_config, role_overrides) == expected


@pytest.mark.parametrize(
    ("raw", "expected"), [("250000", 250_000), ("999", None), ("1000001", None)]
)
def test_a_launch_window_label_outside_the_allowed_range_is_ignored(
    raw: str, expected: int | None
) -> None:
    labels = {AUTO_COMPACT_WINDOW_LABEL_KEY: raw, PROJECT_IDENTITY_LABEL_KEY: "role-id"}
    assert auto_compact_window_from_labels(labels) == expected


async def test_a_role_launch_label_update_keeps_only_the_window_label() -> None:
    labels = {
        AUTO_COMPACT_WINDOW_LABEL_KEY: "120000",
        PROJECT_IDENTITY_LABEL_KEY: "role-id",
        ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1",
    }
    assert identity_launch_label_updates(labels) == {AUTO_COMPACT_WINDOW_LABEL_KEY: "120000"}


@pytest.mark.parametrize(
    "overrides",
    [
        {"terminal_launch_args": ["--verbose"]},
        {"permission_mode": "plan", "terminal_launch_args": ["--model", "auto"]},
        {"permission_mode": "bypassPermissions"},
    ],
)
async def test_identity_launch_args_and_approval_skipping_modes_are_refused(
    overrides: dict[str, Any],
) -> None:
    with pytest.raises(OmnigentError):
        identity_create_fields(overrides, explicit=set())


async def test_a_requests_own_launch_args_are_refused_for_roles(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    response = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "terminal_launch_args": ["--verbose"],
        },
        headers=HEADERS,
    )
    assert response.status_code == 400, response.text
    assert "launch args" in response.text


def _start(
    client: httpx.AsyncClient, project_id: str, identity_id: str, headers: dict[str, str] = HEADERS
) -> Any:
    return client.post(
        f"/v1/projects/{project_id}/identities/{identity_id}/session", headers=headers
    )


def _use_role_form(
    client: httpx.AsyncClient,
    form: str,
    *,
    pending_requests: list[asyncio.Task[httpx.Response]] | None = None,
) -> None:
    if form == "http":
        app = client._transport.app
        internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))
        transport = httpx.ASGITransport(app=internal)
        client_transport: httpx.AsyncBaseTransport = transport
        if pending_requests is not None:
            # A dispatched ASGI request outlives the client timeout; the test joins it.
            class IndependentRolePlane(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                    dispatched = asyncio.create_task(transport.handle_async_request(request))
                    pending_requests.append(dispatched)
                    return await asyncio.shield(dispatched)

            client_transport = IndependentRolePlane()
        app.state.role_sessions = HttpRoleSessions(
            token="role-test-token", transport=client_transport
        )


class _UnavailableRolePlane(httpx.AsyncBaseTransport):
    """Refuse role-session creates with 503, then pass requests to the real plane."""

    def __init__(self, plane: httpx.AsyncBaseTransport, *, refused_requests: int | None) -> None:
        self._plane = plane
        self._refused_requests = refused_requests
        self.role_requests = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path in (
            ROLE_SESSION_PATH,
            DELEGATED_ROLE_SESSION_PATH,
        ):
            self.role_requests += 1
            # None refuses every request, so the plane stays down for the whole window.
            if self._refused_requests is None or self.role_requests <= self._refused_requests:
                return httpx.Response(503, request=request)
        return await self._plane.handle_async_request(request)


def _use_unavailable_role_plane(
    client: httpx.AsyncClient, *, refused_requests: int | None
) -> _UnavailableRolePlane:
    app = client._transport.app
    internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))
    plane = _UnavailableRolePlane(
        httpx.ASGITransport(app=internal), refused_requests=refused_requests
    )
    app.state.role_sessions = HttpRoleSessions(token="role-test-token", transport=plane)
    return plane


def _virtual_late_start_clock(
    monkeypatch: pytest.MonkeyPatch, factory: FactoryRuntime
) -> list[float]:
    """Run late-start retries on a virtual clock and return the delays they sleep.

    Only sleeps in a role-start finisher are virtual. A delay that would pass the join
    window raises TimeoutError, as the finisher's own timeout does.
    """
    from omnigent.factory import runtime

    real_sleep = asyncio.sleep
    delays: list[float] = []
    elapsed = 0.0

    async def sleep(delay: float, result: Any = None) -> Any:
        nonlocal elapsed
        if asyncio.current_task() not in set(factory._role_finishers.values()):
            return await real_sleep(delay, result)
        if elapsed + delay > runtime._ROLE_FINISH_TTL:
            raise TimeoutError
        elapsed += delay
        delays.append(delay)
        await real_sleep(0)
        return result

    monkeypatch.setattr(asyncio, "sleep", sleep)
    return delays


async def test_a_plane_down_for_the_whole_join_window_gets_a_bounded_number_of_late_creates(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import Mock

    # Backoff keeps an unavailable plane to a few late creates across the whole join window.
    client = client_for("factory")
    app = client._transport.app
    plane = _use_unavailable_role_plane(client, refused_requests=None)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    private_prompt = "Private automatic start instructions"
    app.state.factory.identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, instructions=private_prompt
    )
    queue_usage = Mock()
    monkeypatch.setattr(app.state.factory, "queue_usage", queue_usage)
    caplog.clear()
    delays = _virtual_late_start_clock(monkeypatch, app.state.factory)
    response = await _start(client, project_id, identity_id)
    assert response.status_code == 503, response.text
    await poll_until_async(lambda: not app.state.factory._role_finishers, timeout_s=30)
    # HttpRoleSessions retries each 503 once in-client, so one create is two plane requests.
    create_attempts = plane.role_requests // 2
    assert create_attempts <= 18, f"{create_attempts} creates during the join window"
    assert create_attempts == len(delays) + 1
    assert "finisher expired" in caplog.text
    assert delays[0] == 1.0
    for attempt, delay in enumerate(delays[1:], start=2):
        cap = min(60.0, 2.0 ** (attempt - 1))
        assert 0.8 * cap <= delay <= cap, (attempt, delay)
    assert max(delays) <= 60.0
    assert (
        SqlAlchemyProjectIdentityStore(db_uri)
        .get_identity(project_id, identity_id)
        .active_session_id
        is None
    )

    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "").startswith("factory_role_session_")
    ]
    assert record.event_name == "factory_role_session_start_failed"
    assert record.levelname == "WARNING"
    assert record.attributes == {
        "project_id": project_id,
        "identity_id": identity_id,
        "role_kind": "role",
        # A person's Start keeps its trigger when the late finisher reports it.
        "trigger": "manual",
        "error_class": "timeout",
    }
    assert all(private_prompt not in str(value) for value in record.attributes.values())
    queue_usage.assert_not_called()

    async def fail_adoption() -> None:
        raise RuntimeError(private_prompt)

    caplog.clear()
    await app.state.factory._finish_role_start(
        (current_workspace_id(), project_id, identity_id, ALICE, None, "start-key"), fail_adoption
    )
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "").startswith("factory_role_session_")
    ]
    assert record.event_name == "factory_role_session_start_failed"
    assert record.levelname == "WARNING" and record.exc_info is not None
    assert record.attributes == {
        "project_id": project_id,
        "identity_id": identity_id,
        "role_kind": "role",
        "trigger": "automatic",
        "error_class": "unexpected",
    }
    assert all(private_prompt not in str(value) for value in record.attributes.values())
    queue_usage.assert_not_called()


async def test_a_late_start_is_adopted_once_an_unavailable_plane_answers(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import Mock

    # A plane that refuses a few creates and then answers adopts the one session it creates.
    client = client_for("factory")
    app = client._transport.app
    _use_unavailable_role_plane(client, refused_requests=4)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    queue_usage = Mock()
    monkeypatch.setattr(app.state.factory, "queue_usage", queue_usage)
    caplog.set_level("INFO")
    caplog.clear()
    _virtual_late_start_clock(monkeypatch, app.state.factory)
    response = await _start(client, project_id, identity_id)
    assert response.status_code == 503, response.text
    await poll_until_async(lambda: not app.state.factory._role_finishers, timeout_s=30)
    store = SqlAlchemyConversationStore(db_uri)
    [session] = store.list_conversations(limit=10, include_archived=True).data
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity.active_session_id == session.id
    assert session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == identity_id
    assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in session.labels
    # The late adoption reports the person's Start once, as a start.
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "").startswith("factory_role_session_")
    ]
    assert record.event_name == "factory_role_session_started"
    assert record.session_id == session.id
    assert record.attributes["trigger"] == "manual"
    queue_usage.assert_called_once_with(
        "session.started",
        project_id=project_id,
        user_id=ALICE,
        session_id=session.id,
        subject_id=identity_id,
    )


@pytest.mark.parametrize(
    ("state", "form"),
    [
        (state, form)
        for state in [
            "normal",
            "two-processes",
            "two-processes-archive-failure",
            "deleted-before-bind",
            "deleted-after-bind",
            "archived-before-bind",
            "closed-before-bind",
            "moved-before-bind",
            "unlabelled-before-bind",
            "old-claim-deleted",
            "shared-creator-first",
            "shared-joiner-first",
            "timed-out",
            "deadline-adopt",
            "deadline-cancel-while-ready",
            "deadline-cancel",
            "deadline-lost",
            "deadline-retry",
            "deadline-retry-joins-first",
            "deadline-retry-joins-last",
            "deadline-retry-joins-fail-first",
            "deadline-retry-joins-fail-last",
            "deadline-retry-outlives-finisher",
            "deadline-retry-replaces-finisher",
            "deadline-expired",
            "deadline-limit",
            "deadline-shutdown",
            "live",
            "deleted",
            "deleted-store",
            "deleted-session-plane",
            "deleted-moved",
            "deleted-unlabelled",
            "deleted-owner",
            "deleted-subtree",
            "deleted-off",
            "deleted-project-off",
        ]
        for form in ("inprocess", "http")
        if not (state in {"deadline-cancel", "deadline-cancel-while-ready"} and form == "http")
        # Only a split plane's caller gives up and retries while the plane still answers.
        and not (
            state.startswith(
                ("deadline-retry-joins", "deadline-retry-outlives", "deadline-retry-replaces")
            )
            and form == "inprocess"
        )
    ]
    + [
        (state, form)
        for state in (
            "placed-lead-no-runner",
            "placed-lead-rebound",
            "placed-lead-rebound-offline",
        )
        for form in ("inprocess", "http")
    ]
    + [("placed-lead-other-replica", "inprocess"), ("placed-lead-managed-offline", "inprocess")],
)
async def test_role_start_claim_survives_concurrency_and_an_unfinished_create(
    client_for: Any,
    db_uri: str,
    state: str,
    form: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Real starts guard joined retries and cleanup after processes independently create sessions.
    if state == "two-processes-archive-failure" and form == "http":
        pytest.skip("HTTP archival is a counted no-op")
    two_processes = state.startswith("two-processes")
    archive_failure = state == "two-processes-archive-failure"
    split_plane = state == "placed-lead-no-runner" and form == "http"
    first = client_for("factory")
    second = client_for("factory") if two_processes else first
    plane_requests: list[asyncio.Task[httpx.Response]] = []
    _use_role_form(
        first, form, pending_requests=plane_requests if state.startswith("deadline-") else None
    )
    if second is not first:
        _use_role_form(second, form)
    project_id, identity_id = await _project_with_identity(first, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    claimed = None
    if state.startswith("placed-lead-"):
        # Absent local tunnels can mean a healthy remote role or a stopped managed sandbox.
        from omnigent.host.frames import (
            HostLaunchRunnerFrame,
            HostRunnerStatusFrame,
            HostStopRunnerFrame,
            decode_host_frame,
        )
        from tests.server.helpers import register_test_runner
        from tests.server.integration.test_session_orchestration import (
            _answer_workspace_and_launch,
        )

        app = first._transport.app
        if split_plane:
            remote = client_for("factory")._transport.app
            await app.state.role_sessions.aclose()
            app.state.role_sessions = HttpRoleSessions(
                token="role-test-token",
                transport=httpx.ASGITransport(
                    app=create_session_plane_app(remote, auth=SharedTokenAuth("role-test-token"))
                ),
            )
        else:
            remote = (
                client_for("factory")._transport.app
                if state == "placed-lead-other-replica"
                else app
            )
        identity_id = LEAD_IDENTITY_UUID
        started = await _start(first, project_id, identity_id)
        assert started.status_code == 200, started.text
        session_id = started.json()["session_id"]
        if state == "placed-lead-managed-offline":
            from omnigent.server.managed_hosts import (
                ManagedSandboxConfig,
                ManagedSandboxDeployment,
            )
            from tests.server.helpers import FakeSandboxLauncher
            from tests.server.integration.test_sessions_permissions import _register_online_host

            host_id = uuid.uuid4().hex
            hosts = HostStore(db_uri)
            hosts.register_managed_host(
                host_id=host_id,
                name="role-sandbox",
                user_id=ALICE,
                token="sandbox-token",
                provider="modal",
                sandbox_id="sb-stopped-role",
                token_expires_at=2**31 - 1,
            )
            loop = asyncio.get_running_loop()
            launcher = FakeSandboxLauncher(
                on_host_start=lambda invocation: loop.call_soon_threadsafe(
                    _register_online_host, app, invocation.host_id, ALICE
                )
            )
            app.state.sandbox_config = ManagedSandboxDeployment.single(
                ManagedSandboxConfig(
                    server_url="https://sandbox.example.test",
                    launcher_factory=lambda: launcher,
                    token_ttl_s=3600,
                    provider="modal",
                )
            )
            assert not hosts.is_online(host_id)
        else:
            host_id = _online_host(remote, monkeypatch)
        store = SqlAlchemyConversationStore(db_uri)
        store.set_host_id(session_id, host_id, workspace="/work/p")
        remote_role = remote is not app
        if remote_role:
            store.set_runner_id(session_id, "remote-lead-runner")
            register_test_runner(remote, "remote-lead-runner", owner=ALICE)
            assert app.state.host_registry.get(host_id) is None
            if not split_plane:
                from omnigent.server.routes import _host_launch

                monkeypatch.setattr(_host_launch, "_host_sharded", True)
                assert app.state.runner_router.host_is_on_another_replica(host_id)
        launches = []
        stops = []

        def answer(connection, payload):
            frame = decode_host_frame(payload)
            if isinstance(frame, HostStopRunnerFrame):
                stops.append(frame)
                if state.startswith("placed-lead-rebound"):
                    connection.pending_stops[frame.request_id].set_result({"status": "stopped"})
                    return
            if isinstance(frame, HostRunnerStatusFrame):
                connection.pending_runner_status[frame.request_id].set_result({"status": "alive"})
                return
            if isinstance(frame, HostLaunchRunnerFrame):
                launches.append(frame)
                register_test_runner(
                    remote, token_bound_runner_id(frame.binding_token), owner=ALICE
                )
            _answer_workspace_and_launch(connection, payload)

        monkeypatch.setattr(remote.state.host_registry, "send_text", answer)
        if state.startswith("placed-lead-rebound"):
            store.clear_runner_id(session_id)
            assert store.set_runner_id(session_id, "original-lead-runner")
            register_test_runner(app, "original-lead-runner", owner=ALICE)
        else:
            resumed = await _start(first, project_id, identity_id)
            assert resumed.status_code == 200, resumed.text
            assert (resumed.json()["session_id"], resumed.json()["created"]) == (session_id, False)
            assert len(launches) == (0 if remote_role else 1), resumed.json()
        session = store.get_conversation(session_id)
        assert session is not None and not session.archived
        assert session.runner_id == (
            "original-lead-runner"
            if state.startswith("placed-lead-rebound")
            else "remote-lead-runner"
            if remote_role
            else token_bound_runner_id(launches[0].binding_token)
        )
        assert remote.state.tunnel_registry.get(session.runner_id) is not None
        if state == "placed-lead-managed-offline":
            assert hosts.is_online(host_id)
            assert hosts.get_host(host_id).sandbox_id != "sb-stopped-role"
            assert session.host_id == host_id
        assert identities.get_identity(project_id, identity_id).active_session_id == session_id
        if state.startswith("placed-lead-rebound"):
            from omnigent.runner.transports.ws_tunnel.frames import (
                RequestFrame,
                ResponseEndFrame,
                ResponseHeadFrame,
                decode_body,
                decode_frame,
            )
            from omnigent.runtime import session_stream
            from omnigent.server.routes._sessions.common import _interrupt_fenced_sessions
            from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

            registry = app.state.tunnel_registry
            original_runner = registry.get(session.runner_id)
            replacement_id = "replacement-lead-runner"
            register_test_runner(app, replacement_id, owner=ALICE)
            replacement_runner = registry.get(replacement_id)
            assert original_runner is not None and original_runner.outbound_queue.empty()
            assert replacement_runner is not None and replacement_runner.outbound_queue.empty()
            cancel = app.state.session_inputs.cancel

            async def rebind_after_validation(target: str) -> None:
                assert target == session_id
                await cancel(target)
                store.clear_runner_id(target, expected_binding=session)
                assert store.set_runner_id(target, replacement_id)
                assert store.get_conversation(target).runner_id == replacement_id
                assert target not in _interrupt_fenced_sessions
                if state.endswith("-offline"):
                    registry.deregister(session.runner_id, retire=False)

            send_runner = registry.send_text
            sent_to: list[str] = []
            output = {"type": "response.output_text.delta", "delta": "Replacement output"}
            relayed: list[Any] = []

            async def relay_replacement_output() -> None:
                transport = httpx.MockTransport(
                    lambda request: httpx.Response(
                        200, text=f"data: {json.dumps(output)}\n\ndata: [DONE]\n\n"
                    )
                )
                async with (
                    httpx.AsyncClient(
                        transport=transport, base_url="https://runner.example.test"
                    ) as runner_client,
                    aclosing(session_stream.subscribe(session_id, ready_event={})) as live,
                ):
                    await anext(live)
                    try:
                        await _relay_runner_stream_once(
                            session_id, runner_client, store, runner_id=replacement_id
                        )
                    finally:
                        session_stream.close(session_id)
                    relayed.extend([event async for event in live])

            async def answer_runner_stop(connection: Any, payload: str, **kwargs: Any) -> None:
                await send_runner(connection, payload, **kwargs)
                sent_to.append(connection.runner_id)
                frame = decode_frame(payload)
                assert isinstance(frame, RequestFrame)
                assert frame.method == "POST"
                assert frame.path == f"/v1/sessions/{session_id}/events"
                assert frame.body is not None
                assert json.loads(decode_body(frame.body, frame.encoding)) == {
                    "type": "stop_session"
                }
                assert session_id in _interrupt_fenced_sessions
                assert store.get_conversation(session_id).runner_id == replacement_id
                # While Stop waits for A, the fence must not drop B's output.
                await relay_replacement_output()
                registry.route_response_frame(
                    connection.runner_id, ResponseHeadFrame(id=frame.id, status=204, headers=[])
                )
                registry.route_response_frame(connection.runner_id, ResponseEndFrame(id=frame.id))

            monkeypatch.setattr(app.state.session_inputs, "cancel", rebind_after_validation)
            monkeypatch.setattr(registry, "send_text", answer_runner_stop)
            stopped = await asyncio.wait_for(
                first.post(
                    f"/v1/projects/{project_id}/identities/orchestrator/session/stop",
                    headers=HEADERS,
                ),
                timeout=budget(10),
            )
            assert stopped.status_code == 409, stopped.text
            assert stopped.json()["error"]["code"] == ErrorCode.CONFLICT
            assert session_id not in _interrupt_fenced_sessions
            assert replacement_runner.outbound_queue.empty()
            assert sent_to == ([] if state.endswith("-offline") else [session.runner_id])
            assert all(frame.runner_id != replacement_id for frame in stops), stops
            assert store.get_conversation(session_id).runner_id == replacement_id
            assert identities.get_identity(project_id, identity_id).active_session_id == session_id
            if state == "placed-lead-rebound":
                assert relayed == [output]
        if state == "placed-lead-other-replica":
            from omnigent.entities import NewConversationItem
            from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

            [queued] = store.append(
                session_id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                        stable_id=uuid.uuid4().hex,
                        data=MessageData(
                            role="user",
                            content=[{"type": "input_text", "text": "Keep this queued message"}],
                        ),
                    )
                ],
            )
            assert store.list_pending_inputs(session_id) == [queued]
            runner = remote.state.tunnel_registry.get(session.runner_id)
            assert runner is not None and runner.outbound_queue.empty()
            stopped = await first.post(
                f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
            )
            assert stopped.status_code == 400, stopped.text
            assert stopped.json()["error"]["code"] == ErrorCode.WRONG_REPLICA
            assert store.get_item(session_id, queued.id) == queued
            assert store.list_pending_inputs(session_id) == [queued]
            assert identities.get_identity(project_id, identity_id).active_session_id == session_id
            assert stops == []
            assert runner.outbound_queue.empty()
            # A saved host with no runner bound is refused the same way.
            store.clear_runner_id(session_id)
            stopped = await first.post(
                f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
            )
            assert stopped.status_code == 400, stopped.text
            assert stopped.json()["error"]["code"] == ErrorCode.WRONG_REPLICA
            assert store.get_item(session_id, queued.id) == queued
            assert store.list_pending_inputs(session_id) == [queued]
            assert identities.get_identity(project_id, identity_id).active_session_id == session_id
            assert stops == []
        return
    if state.startswith("deadline-"):
        # A delayed host reply must still end in adoption or safe disposal without another start.
        from omnigent.factory import identity_sessions, runtime
        from tests._helpers.polling import poll_until_async
        from tests.server.routes.test_factory_identity_routes import _alice_host

        monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 0.2, raising=False)
        caplog.set_level("INFO")
        if state == "deadline-expired":
            monkeypatch.setattr(runtime, "_ROLE_FINISH_TTL", 0.05)
        if state == "deadline-limit":
            monkeypatch.setattr(runtime, "_ROLE_FINISH_LIMIT", 0)
        recovery_budget = HttpRoleSessions._timeout
        if form == "http":
            monkeypatch.setattr(HttpRoleSessions, "_timeout", 0.1)
        app = first._transport.app
        store = SqlAlchemyConversationStore(db_uri)
        release = asyncio.Event()
        pending = None
        async with _alice_host(app, db_uri, release_worktrees=release) as (host_id, worktrees):
            identities.update_identity(
                project_id,
                identity_id,
                actor_user_id=ALICE,
                session_overrides={
                    "host_id": host_id,
                    "workspace": "/work/repo",
                    "use_worktree": True,
                },
            )
            if state == "deadline-cancel-while-ready":
                from unittest.mock import Mock

                from omnigent.server.routes.sessions import routes_core

                before = routes_core._unattended_work.copy()
                entered, resume = asyncio.Event(), asyncio.Event()
                wait_ready = app.state.factory.wait_identity_session_ready
                usage = Mock()
                monkeypatch.setattr(app.state.factory, "queue_usage", usage)

                async def hold_readiness(session_id: str) -> Any:
                    entered.set()
                    await resume.wait()
                    return await wait_ready(session_id)

                monkeypatch.setattr(
                    app.state.factory, "wait_identity_session_ready", hold_readiness
                )
            pending = asyncio.create_task(_start(first, project_id, identity_id))
            try:
                async with asyncio.timeout(10):
                    while not worktrees:
                        await asyncio.sleep(0)
                if state == "deadline-cancel-while-ready":
                    release.set()
                    await asyncio.wait_for(entered.wait(), 10)
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    resume.set()
                    await asyncio.wait_for(
                        asyncio.gather(*(routes_core._unattended_work - before)), 10
                    )
                    [session] = store.list_conversations(limit=10, include_archived=True).data
                    assert not session.archived
                    assert (
                        identities.get_identity(project_id, identity_id).active_session_id
                        == session.id
                    )
                    assert [
                        (record.event_name, getattr(record, "session_id", None))
                        for record in caplog.records
                        if getattr(record, "event_name", "").startswith("factory_role_session_")
                    ] == [("factory_role_session_started", session.id)]
                    usage.assert_called_once_with(
                        "session.started",
                        project_id=project_id,
                        user_id=ALICE,
                        session_id=session.id,
                        subject_id=identity_id,
                    )
                    assert len(worktrees) == 1
                    return
                if state == "deadline-adopt" and form == "inprocess":
                    await asyncio.wait({pending}, timeout=0.4)
                    assert not pending.done(), "A connected in-process caller must keep waiting"
                    release.set()
                    response = await pending
                    assert response.status_code == 200, response.text
                    [session] = store.list_conversations(limit=10, include_archived=True).data
                    assert response.json()["session_id"] == session.id and not session.archived
                    assert (
                        identities.get_identity(project_id, identity_id).active_session_id
                        == session.id
                    )
                    assert len(worktrees) == 1
                    return
                if form == "inprocess":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                else:
                    response = await pending
                    assert response.status_code == 503, response.text
                assert identities.get_identity(project_id, identity_id).active_session_id is None
                winner = None
                if state == "deadline-lost":
                    winner = store.create_conversation(
                        agent_id=IDENTITY_AGENT_ID,
                        project_id=project_id,
                        labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
                    )
                    assert identities.set_active_session(
                        project_id, identity_id, winner.id, expected=None
                    )
                retry = (
                    asyncio.create_task(_start(first, project_id, identity_id))
                    if state == "deadline-retry"
                    else None
                )
                if retry is not None:
                    if form == "inprocess":
                        await asyncio.wait({retry}, timeout=0.4)
                        assert not retry.done()
                        retry.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await retry
                    else:
                        retried = await retry
                        assert retried.status_code == 503, retried.text
                if form == "http":
                    # Initial starts use the short HTTP budget; recovery gets the default one.
                    monkeypatch.setattr(HttpRoleSessions, "_timeout", recovery_budget)
                if state.startswith("deadline-retry-joins"):
                    # A retry that joins the late start adopts it before or after the finisher.
                    monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 10)
                    adopt = identity_sessions._adopt_role_session
                    finisher_turn, retry_turn = asyncio.Event(), asyncio.Event()
                    retry_adopting = asyncio.Event()
                    failing = "-fail-" in state

                    async def adopt_in_turn(*args: Any, **kwargs: Any) -> Any:
                        late = asyncio.current_task() in set(
                            app.state.factory._role_finishers.values()
                        )
                        if not late:
                            retry_adopting.set()
                        await (finisher_turn if late else retry_turn).wait()
                        if failing:
                            # The bind is lost with no winner, as adoption reports it.
                            raise OmnigentError(
                                "The role start changed; retry", code=ErrorCode.CONFLICT
                            )
                        return await adopt(*args, **kwargs)

                    monkeypatch.setattr(identity_sessions, "_adopt_role_session", adopt_in_turn)
                    joining = asyncio.create_task(_start(first, project_id, identity_id))
                    release.set()
                    if state.endswith("-first"):
                        retry_turn.set()
                        joined = await joining
                    else:
                        # The retry has joined the creation before the finisher adopts it.
                        await asyncio.wait_for(retry_adopting.wait(), 10)
                        finisher_turn.set()
                        await asyncio.wait_for(
                            asyncio.gather(*app.state.factory._role_finishers.values()), 10
                        )
                        retry_turn.set()
                        joined = await joining
                    finisher_turn.set()
                    if failing:
                        # The retry and the finisher it joined report one failure.
                        assert joined.status_code == 409, joined.text
                        await asyncio.wait_for(
                            asyncio.gather(
                                *app.state.factory._role_finishers.values(),
                                return_exceptions=True,
                            ),
                            10,
                        )
                        assert [
                            record.event_name
                            for record in caplog.records
                            if getattr(record, "event_name", "").startswith(
                                "factory_role_session_"
                            )
                        ] == ["factory_role_session_start_failed"]
                        return
                    assert joined.status_code == 200, joined.text
                if state in {
                    "deadline-retry-outlives-finisher",
                    "deadline-retry-replaces-finisher",
                }:
                    # A retry still creating when the finisher fails keeps their shared report.
                    from unittest.mock import Mock

                    replaces = state == "deadline-retry-replaces-finisher"
                    monkeypatch.setattr(
                        identity_sessions, "_ROLE_START_WAIT", 1 if replaces else 10
                    )
                    usage = Mock()
                    monkeypatch.setattr(app.state.factory, "queue_usage", usage)
                    role_sessions = app.state.role_sessions
                    create = role_sessions.create
                    retry_creating, fail_finisher = asyncio.Event(), asyncio.Event()
                    finisher_creating = asyncio.Event()

                    async def create_or_fail(request: Any, *, recovering: bool = False) -> Any:
                        if asyncio.current_task() in set(
                            app.state.factory._role_finishers.values()
                        ):
                            finisher_creating.set()
                            await fail_finisher.wait()
                            raise OmnigentError("Late start refused", code=ErrorCode.CONFLICT)
                        retry_creating.set()
                        if replaces:
                            await release.wait()
                            raise OmnigentError("Late start refused", code=ErrorCode.CONFLICT)
                        return await create(request, recovering=recovering)

                    monkeypatch.setattr(role_sessions, "create", create_or_fail)
                    if replaces:
                        await asyncio.wait_for(finisher_creating.wait(), 10)
                    retrying = asyncio.create_task(_start(first, project_id, identity_id))
                    await asyncio.wait_for(retry_creating.wait(), 10)
                    fail_finisher.set()
                    await asyncio.wait_for(
                        asyncio.gather(
                            *app.state.factory._role_finishers.values(), return_exceptions=True
                        ),
                        10,
                    )
                    if replaces:
                        retried = await retrying
                        assert retried.status_code == 503, retried.text
                        assert len(app.state.factory._role_finishers) == 1
                        release.set()
                        await asyncio.wait_for(
                            asyncio.gather(*app.state.factory._role_finishers.values()), 10
                        )
                        assert [
                            record.event_name
                            for record in caplog.records
                            if getattr(record, "event_name", "").startswith(
                                "factory_role_session_"
                            )
                        ] == ["factory_role_session_start_failed"]
                        return
                    release.set()
                    retried = await retrying
                    assert retried.status_code == 200, retried.text
                if state == "deadline-expired":
                    await poll_until_async(lambda: "finisher expired" in caplog.text, timeout_s=5)
                if state == "deadline-limit":
                    assert "finisher unavailable" in caplog.text
                if state == "deadline-shutdown":
                    await app.state.factory.stop_role_starts()
                    closing = asyncio.create_task(app.state.role_session_create.aclose())
                    await asyncio.sleep(0)
                    release.set()
                    await closing
                    assert (
                        identities.get_identity(project_id, identity_id).active_session_id is None
                    )
                    assert not store.list_conversations(limit=10, include_archived=True).data
                    return
                finishers = list(app.state.factory._role_finishers.values())
                release.set()
                await asyncio.wait_for(asyncio.gather(*finishers), 5)

                def resolved():
                    rows = store.list_conversations(limit=10, include_archived=True).data
                    if state in {"deadline-expired", "deadline-limit"}:
                        return (
                            len(rows) == 1
                            and PROJECT_IDENTITY_PENDING_LABEL_KEY not in rows[0].labels
                        )
                    if state == "deadline-lost":
                        return (
                            any(row.id != winner.id and row.archived for row in rows)
                            if form == "inprocess"
                            else len(rows) == 2
                        )
                    return (
                        identities.get_identity(project_id, identity_id).active_session_id
                        is not None
                    )

                await poll_until_async(resolved, timeout_s=5)
                rows = store.list_conversations(limit=10, include_archived=True).data
                bound = identities.get_identity(project_id, identity_id).active_session_id
                if state in {"deadline-expired", "deadline-limit"}:
                    assert len(rows) == 1 and bound is None and not rows[0].archived
                elif winner is not None:
                    assert bound == winner.id and not store.get_conversation(winner.id).archived
                    [candidate] = [row for row in rows if row.id != winner.id]
                    assert candidate.archived is (form == "inprocess")
                else:
                    assert len(rows) == 1 and bound == rows[0].id and not rows[0].archived
                events = [
                    (record.event_name, getattr(record, "session_id", None))
                    for record in caplog.records
                    if getattr(record, "event_name", "").startswith("factory_role_session_")
                ]
                if state == "deadline-retry-outlives-finisher":
                    assert events == [
                        ("factory_role_session_start_failed", None),
                        ("factory_role_session_started", bound),
                    ]
                    assert [call.kwargs["session_id"] for call in usage.call_args_list] == [bound]
                elif state.startswith("deadline-retry"):
                    # The first Start, its retry and the late finisher report one start.
                    assert events == [("factory_role_session_started", bound)]
                if state == "deadline-lost":
                    # The late start lost the bind, so it joined the winner's session.
                    assert events == [("factory_role_session_resumed", winner.id)]
                assert len(worktrees) == 1
            finally:
                release.set()
                if state == "deadline-cancel-while-ready":
                    resume.set()
                await asyncio.gather(pending, return_exceptions=True)
                await asyncio.wait_for(
                    asyncio.gather(
                        *app.state.factory._role_finishers.values(),
                        *plane_requests,
                        return_exceptions=True,
                    ),
                    10,
                )
        return
    if state.endswith("-before-bind") or state in {"deleted-after-bind", "old-claim-deleted"}:
        # Binding and lifecycle cleanup converge in either commit order.
        from omnigent.db.query_context import current_query_name

        old_claim = None
        if state == "old-claim-deleted":
            old_claim = (await _start(first, project_id, identity_id)).json()["session_id"]
            changed = await first.patch(
                f"/v1/sessions/{old_claim}", headers=HEADERS, json={"archived": True}
            )
            assert changed.status_code == 200, changed.text
        paused, resume = threading.Event(), threading.Event()
        waiting = False

        def pause_binding(_session, *transaction):
            nonlocal waiting
            if (
                (current_query_name() or "").endswith(".set_project_identity_session")
                and not waiting
                and (not transaction or transaction[0].parent is None)
            ):
                waiting = True
                paused.set()
                assert resume.wait(15), "session lifecycle change never finished"

        event = "after_commit" if state == "deleted-after-bind" else "after_transaction_create"
        sa.event.listen(sa.orm.Session, event, pause_binding)
        task = asyncio.create_task(_start(first, project_id, identity_id))
        try:
            assert await asyncio.to_thread(paused.wait, 15), "ready session never reached binding"
            store = SqlAlchemyConversationStore(db_uri)
            [candidate] = store.list_conversations(limit=10).data
            if state == "archived-before-bind":
                changed = await first.patch(
                    f"/v1/sessions/{candidate.id}", headers=HEADERS, json={"archived": True}
                )
            elif state == "closed-before-bind":
                store.set_labels(candidate.id, {"omnigent.closed": "true"})
            elif state == "moved-before-bind":
                store.set_conversation_project(candidate.id, None)
            elif state == "unlabelled-before-bind":
                assert store.replace_label_if(
                    candidate.id, PROJECT_IDENTITY_LABEL_KEY, expected=identity_id, value=None
                )
            else:
                changed = await first.delete(
                    f"/v1/sessions/{old_claim or candidate.id}", headers=HEADERS
                )
            if state in {
                "archived-before-bind",
                "deleted-before-bind",
                "deleted-after-bind",
                "old-claim-deleted",
            }:
                assert changed.status_code == 200, changed.text
            assert identities.get_identity(project_id, identity_id).active_session_id is None
            resume.set()
            response = await task
            if state == "old-claim-deleted":
                assert response.status_code == 200, response.text
                assert response.json()["session_id"] == candidate.id
                assert (
                    identities.get_identity(project_id, identity_id).active_session_id
                    == candidate.id
                )
                assert not store.get_conversation(candidate.id).archived
            else:
                assert response.status_code == 409, response.text
                assert identities.get_identity(project_id, identity_id).active_session_id is None
        finally:
            resume.set()
            await task
            sa.event.remove(sa.orm.Session, event, pause_binding)
        return
    if state.startswith("shared-"):
        # A successor between the two real claims must not destroy either caller's session.
        from omnigent.db.query_context import current_query_name
        from omnigent.db.utils import get_or_create_engine

        store = SqlAlchemyConversationStore(db_uri)
        successor = store.create_conversation(
            agent_id=IDENTITY_AGENT_ID,
            project_id=project_id,
            labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
        )
        actor: ContextVar[int] = ContextVar("role_start_actor", default=-1)
        creator = []
        prepared, claiming = threading.Barrier(2), threading.Barrier(2)
        advanced = threading.Event()
        transitioning = False

        def before_claim(_session, transaction):
            if (
                (current_query_name() or "").endswith(".set_project_identity_session")
                and not transitioning
                and transaction.parent is None
            ):
                claiming.wait(10)
                winner = creator[0] if state == "shared-creator-first" else 1 - creator[0]
                if actor.get() != winner:
                    assert advanced.wait(10)

        def after_commit(_session):
            nonlocal transitioning
            name = current_query_name() or ""
            if name.endswith(".prepare_project_identity_session"):
                prepared.wait(10)
            elif name.endswith(".set_project_identity_session") and not transitioning:
                transitioning = True
                bound = identities.get_identity(project_id, identity_id).active_session_id
                assert identities.set_active_session(
                    project_id, identity_id, successor.id, expected=bound
                )
                advanced.set()

        def record_creator(_conn, _cursor, statement, *_args):
            if "INSERT INTO conversations " in statement:
                creator.append(actor.get())

        async def start_as(number):
            token = actor.set(number)
            try:
                return await _start(first, project_id, identity_id)
            finally:
                actor.reset(token)

        engine = get_or_create_engine(db_uri)
        sa.event.listen(sa.orm.Session, "after_transaction_create", before_claim)
        sa.event.listen(sa.orm.Session, "after_commit", after_commit)
        sa.event.listen(engine, "before_cursor_execute", record_creator)
        try:
            responses = await asyncio.gather(start_as(0), start_as(1))
        finally:
            advanced.set()
            sa.event.remove(sa.orm.Session, "after_transaction_create", before_claim)
            sa.event.remove(sa.orm.Session, "after_commit", after_commit)
            sa.event.remove(engine, "before_cursor_execute", record_creator)
        assert [response.status_code for response in responses] == [200, 200]
        assert len(creator) == 1
        returned = {response.json()["session_id"] for response in responses}
        assert len(returned) == 2 and successor.id in returned
        for session_id in returned:
            session = store.get_conversation(session_id)
            assert session is not None and not session.archived
        assert identities.get_identity(project_id, identity_id).active_session_id == successor.id
        return
    if state == "timed-out":
        # Cancel the waiting request after the receiver registered its background create.
        pending = asyncio.create_task(_start(first, project_id, identity_id))
        async with asyncio.timeout(10):
            while not first._transport.app.state.role_session_create._starts:
                await asyncio.sleep(0)
        assert not pending.done()
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    if state == "live" or state.startswith("deleted"):
        claimed = (await _start(first, project_id, identity_id)).json()["session_id"]
        if state.startswith("deleted"):
            if state in {"deleted-off", "deleted-project-off"}:
                off = client_for("") if state == "deleted-off" else first
                if state == "deleted-project-off":
                    SqlAlchemyFactorySettingsStore(db_uri).update(
                        project_id, actor_user_id=ALICE, changes={"enabled": False}
                    )
                with recorded_statements(db_uri) as deletion_queries:
                    deleted = await off.delete(f"/v1/sessions/{claimed}", headers=HEADERS)
                assert deleted.status_code == 200, deleted.text
                if state == "deleted-off":
                    ap_delete = next(
                        i
                        for i, sql in enumerate(deletion_queries)
                        if "delete from conversations where" in sql.lower()
                    )
                    metadata_delete = next(
                        i
                        for i, sql in enumerate(deletion_queries)
                        if "delete from omnigent_conversation_metadata where" in sql.lower()
                    )
                    assert ap_delete < metadata_delete
                assert state == "deleted-project-off" or not [
                    sql
                    for sql in deletion_queries
                    if any(
                        table in sql.lower()
                        for table in (
                            "project_identities",
                            "project_ticket",
                            "project_shares",
                            "beta_factory",
                        )
                    )
                ]
                assert (
                    identities.get_identity(project_id, identity_id).active_session_id == claimed
                )
                return
            if state in {"deleted-moved", "deleted-unlabelled", "deleted-owner"}:
                store = first._transport.app.state.factory.conversation_store
                if state == "deleted-moved":
                    store.set_conversation_project(claimed, None)
                elif state == "deleted-unlabelled":
                    store.replace_label_if(
                        claimed, PROJECT_IDENTITY_LABEL_KEY, expected=identity_id, value=None
                    )
                else:
                    permissions = SqlAlchemyPermissionStore(db_uri)
                    assert permissions.revoke(ALICE, claimed)
                    permissions.ensure_user(BOB)
                    permissions.grant(BOB, claimed, LEVEL_OWNER)
                assert identities.release_active_session(project_id, identity_id, claimed)
                restarted = await _start(first, project_id, identity_id)
                assert restarted.status_code == 200, restarted.text
                replacement = restarted.json()["session_id"]
                assert replacement != claimed and store.get_conversation(claimed) is not None
                assert (
                    identities.get_identity(project_id, identity_id).active_session_id
                    == replacement
                )
                return
            public_client = first
            if state in {"deleted", "deleted-session-plane"}:
                if state == "deleted-session-plane":
                    public_client = client_for("factory", plane="session")
                deleted = await public_client.delete(f"/v1/sessions/{claimed}", headers=HEADERS)
                assert deleted.status_code == 200, deleted.text
                if state == "deleted-session-plane":
                    assert (
                        identities.get_identity(project_id, identity_id).active_session_id is None
                    )
            else:
                store = first._transport.app.state.factory.conversation_store
                deletion_id = claimed
                if state == "deleted-subtree":
                    root = store.create_conversation(
                        agent_id=PROJECT_AGENT_ID, project_id=project_id
                    )
                    child = store.create_conversation(
                        agent_id=IDENTITY_AGENT_ID,
                        parent_conversation_id=root.id,
                        project_id=project_id,
                        labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
                    )
                    assert identities.set_active_session(
                        project_id, identity_id, child.id, expected=claimed
                    )
                    claimed, deletion_id = child.id, root.id
                with recorded_statements(db_uri) as deletion_queries:
                    assert await store.delete_conversation(deletion_id)
                # Deleted ids alone cannot bound a role lookup without an active-session index.
                for sql in deletion_queries:
                    if "project_identities" in sql.lower():
                        assert "project_identities.project_id =" in sql.lower(), sql
                        assert "project_identities.id =" in sql.lower(), sql
            listed = await first.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
            role = next(item for item in listed.json()["data"] if item["id"] == identity_id)
            public = await public_client.post(
                "/v1/sessions",
                headers=HEADERS,
                json={"project_id": project_id, "project_identity_id": identity_id},
            )
            # A completed delete releases the role before another public create binds it.
            assert (public.status_code, role.get("starting", False)) == (201, False), public.text
            assert public.json()["id"] != claimed
            claimed = public.json()["id"]
    roles_url = f"/v1/projects/{project_id}/identities"
    with recorded_statements(db_uri) as reads:
        before = await first.get(roles_url, headers=HEADERS)
    assert before.status_code == 200, before.text
    role = next(item for item in before.json()["data"] if item["id"] == identity_id)
    assert "starting" not in role
    assert len([sql for sql in reads if "from conversations " in sql.lower()]) <= 1
    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine

    prepared = threading.Barrier(2)
    operations = []
    archive_failed = False

    def align_prepared(_session):
        if two_processes and (current_query_name() or "").endswith(
            ".prepare_project_identity_session"
        ):
            prepared.wait(10)

    def record_operation(_conn, _cursor, statement, *_args):
        nonlocal archive_failed
        operations.append(current_query_name())
        if (
            archive_failure
            and statement.lower().startswith("update conversations ")
            and "archived" in statement.lower()
        ):
            archive_failed = True
            raise SQLAlchemyError("archive unavailable")

    engine = get_or_create_engine(db_uri)
    sa.event.listen(sa.orm.Session, "after_commit", align_prepared)
    sa.event.listen(engine, "before_cursor_execute", record_operation)
    try:
        with recorded_statements(db_uri) as statements:
            responses = await asyncio.gather(
                _start(first, project_id, identity_id), _start(second, project_id, identity_id)
            )
    finally:
        sa.event.remove(sa.orm.Session, "after_commit", align_prepared)
        sa.event.remove(engine, "before_cursor_execute", record_operation)
    if two_processes:
        assert sum("INSERT INTO conversations " in sql for sql in statements) == 2
        deleted_rows = sum("DELETE FROM conversations " in sql for sql in statements)
        assert deleted_rows == 0
        kept = (
            SqlAlchemyConversationStore(db_uri)
            .list_conversations(limit=10, include_archived=True)
            .data
        )
        assert len(kept) == 2
        assert sum(session.archived for session in kept) == (
            1 if form == "inprocess" and not archive_failure else 0
        )
        assert archive_failed == archive_failure
        assert not any(
            name and name.endswith(".release_project_identity_session") for name in operations
        )
        assert len(SqlAlchemyConversationStore(db_uri).list_conversations(limit=10).data) == (
            2 if two_processes and (form == "http" or archive_failure) else 1
        )
    assert [response.status_code for response in responses] == [200, 200]
    sessions = {response.json()["session_id"] for response in responses}
    assert len(sessions) == 1
    if claimed:
        assert sessions == {claimed}
    elif state == "normal" or two_processes:
        writes = [statement.lower() for statement in statements]
        claim_at = next(i for i, sql in enumerate(writes) if "update project_identities" in sql)
        create_at = next(i for i, sql in enumerate(writes) if "insert into conversations " in sql)
        assert create_at < claim_at
    after = await first.get(roles_url, headers=HEADERS)
    role = next(item for item in after.json()["data"] if item["id"] == identity_id)
    assert role.get("starting", False) is False
    if state in {"normal", "timed-out"} or two_processes:
        assert len(SqlAlchemyConversationStore(db_uri).list_conversations(limit=10).data) == (
            2 if two_processes and (form == "http" or archive_failure) else 1
        )


@pytest.mark.parametrize(
    ("case", "form"),
    [
        (case, form)
        for case in [
            "ready",
            "invalid",
            "invalid-type",
            "flag-off",
            "owner-enabled",
            "project-off",
            "stored-decode",
            "discard-unrelated",
            "discard-changed-label",
            "changed-model",
            "changed-bundle",
            "limit-completed",
            "limit-inflight",
            "shutdown",
            "discard-evicted",
        ]
        for form in ("inprocess", "http")
        if (case, form) != ("limit-completed", "http")
    ],
)
async def test_internal_role_create_owns_sessions_and_never_binds_a_role(
    client_for: Any, db_uri: str, case: str, form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Role creation stays on the session plane and failed creates remain retryable.
    if case.startswith("discard-") and form != "inprocess":
        pytest.skip("In-process discard checks creation provenance")
    client = client_for("" if case == "flag-off" else "factory")
    _use_role_form(client, form)
    project_id, identity_id = await _project_with_identity(
        client, db_uri, factory_on=case != "project-off"
    )
    app = client._transport.app
    if case == "owner-enabled":

        class OwnerFlags(FeatureFlags):
            def enabled(self, feature: Feature) -> bool:
                return False if feature is Feature.FACTORY else super().enabled(feature)

            def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
                return (
                    user_id == ALICE
                    if feature is Feature.FACTORY
                    else super().enabled_for(feature, user_id)
                )

        app.state.feature_flags = OwnerFlags()
    session_id = uuid.uuid4().hex
    conversations = SqlAlchemyConversationStore(db_uri)
    fields: dict[str, Any] = {"agent_id": IDENTITY_AGENT_ID, "workspace": "/work/reviewer"}
    if case == "invalid":
        fields["terminal_launch_args"] = ["--yolo"]
    if case == "invalid-type":
        fields["permission_mode"] = 3
    body = RoleSessionRequest(
        workspace_id=0,
        project_id=project_id,
        identity_id=identity_id,
        start_key=f"{identity_id}:none",
        user_id=ALICE,
        title="Role",
        fields=fields,
    )
    if case == "shutdown":
        from omnigent.server.routes.sessions import routes_core
        from tests.server.routes.test_factory_identity_routes import _alice_host

        detached_before = set(routes_core._unattended_work)
        release = asyncio.Event()
        async with _alice_host(app, db_uri, release_worktrees=release) as (host_id, worktrees):
            hosted = body.model_copy(
                update={
                    "fields": {
                        **body.fields,
                        "host_id": host_id,
                        "git": {"branch_name": "feature/shutdown"},
                    }
                }
            )
            creating = asyncio.create_task(app.state.role_sessions.create(hosted))
            try:
                async with asyncio.timeout(10):
                    while not worktrees:
                        await asyncio.sleep(0)
                receiver = app.state.role_session_create
                tasks = [entry.task for entry in receiver._starts.values()]
                await receiver.aclose()
                assert all(task.done() for task in tasks)
                assert not (routes_core._unattended_work - detached_before)
                if form == "http":
                    with pytest.raises(RuntimeError, match="No response returned"):
                        await creating
                else:
                    with pytest.raises(asyncio.CancelledError):
                        await creating
                assert not conversations.list_conversations(limit=10).data
                with pytest.raises(OmnigentError):
                    await app.state.role_sessions.create(hosted)
            finally:
                release.set()
                await asyncio.gather(creating, return_exceptions=True)
        return
    if case == "discard-evicted":
        from opentelemetry import metrics
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        from omnigent.planes import inprocess

        monkeypatch.setattr(inprocess, "_ROLE_START_LIMIT", 1)
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
        monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
        try:
            first = await app.state.role_sessions.create(body)
            next_start = body.model_copy(update={"start_key": body.start_key + ":next"})
            shared = await app.state.role_sessions.create(next_start)
            joined = await app.state.role_sessions.create(next_start)
            assert joined.joined and joined.session_id == shared.session_id
            await app.state.role_sessions.discard(first.session_id)
            await app.state.role_sessions.discard(shared.session_id)
            assert not conversations.get_conversation(first.session_id).archived
            assert not conversations.get_conversation(shared.session_id).archived
            data = reader.get_metrics_data()
            assert data is not None
            assert (
                sum(
                    point.value
                    for resource in data.resource_metrics
                    for scope in resource.scope_metrics
                    for metric in scope.metrics
                    if metric.name == "omnigent.planes.role_sessions.kept"
                    for point in metric.data.data_points
                )
                == 2
            )
        finally:
            provider.shutdown()
        return
    if case in {"changed-model", "changed-bundle"}:
        # A retained unbound create joins unchanged settings, but never a changed model or bundle.
        from omnigent.db.query_context import current_query_name

        projects = SqlAlchemyProjectStore(db_uri)
        project = projects.get(project_id, user_id=ALICE)
        projects.update(
            project_id, user_id=ALICE, config={**project.config, "model": "project-model"}
        )
        failed = False

        def fail_binding(_session, transaction):
            nonlocal failed
            if (
                not failed
                and transaction.parent is None
                and (current_query_name() or "").endswith(".set_project_identity_session")
            ):
                failed = True
                raise SQLAlchemyError("binding unavailable")

        sa.event.listen(sa.orm.Session, "after_transaction_create", fail_binding)
        try:
            with pytest.raises(SQLAlchemyError, match="binding unavailable"):
                await _start(client, project_id, identity_id)
        finally:
            sa.event.remove(sa.orm.Session, "after_transaction_create", fail_binding)
        [original] = conversations.list_conversations(limit=10).data
        retried = await _start(client, project_id, identity_id)
        assert retried.status_code == 200 and retried.json()["session_id"] == original.id
        assert retried.json()["created"] is False
        identities = SqlAlchemyProjectIdentityStore(db_uri)
        assert identities.release_active_session(project_id, identity_id, original.id)
        project = projects.get(project_id, user_id=ALICE)
        if case == "changed-model":
            projects.update(
                project_id, user_id=ALICE, config={**project.config, "model": "identity-model"}
            )
        else:
            location = f"{IDENTITY_AGENT_ID}/new-bundle"
            app.state.factory.artifact_store.put(
                location,
                bundle_files(
                    {
                        "config.yaml": _spec(
                            "updated-role-agent",
                            "harness: claude-sdk\n    permission_mode: default",
                        )
                    }
                ),
            )
            app.state.factory.agent_store.update(IDENTITY_AGENT_ID, location)
        changed = await _start(client, project_id, identity_id)
        assert changed.status_code == 200, changed.text
        assert changed.json()["session_id"] != original.id and changed.json()["created"]
        changed_session = conversations.get_conversation(changed.json()["session_id"])
        if case == "changed-model":
            assert changed_session.model_override == "identity-model"
        assert not conversations.get_conversation(original.id).archived
        return
    if case == "discard-changed-label":
        made = await app.state.role_sessions.create(body)
        assert conversations.replace_label_if(
            made.session_id,
            PROJECT_IDENTITY_LABEL_KEY,
            expected=identity_id,
            value=uuid.uuid4().hex,
        )
        await app.state.role_sessions.discard(made.session_id)
        preserved = conversations.get_conversation(made.session_id)
        assert preserved is not None and not preserved.archived
        return
    if case == "discard-unrelated":
        # A role label alone must not grant archiving of a session made outside this receiver.
        unrelated = conversations.create_conversation(
            title="Unrelated",
            project_id=project_id,
            labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
        )
        await app.state.role_sessions.discard(unrelated.id)
        preserved = conversations.get_conversation(unrelated.id)
        assert preserved is not None and not preserved.archived
        made = await app.state.role_sessions.create(body)
        await app.state.role_sessions.discard(made.session_id)
        await app.state.role_sessions.discard(made.session_id)
        kept = conversations.get_conversation(made.session_id)
        assert kept is not None and kept.archived
        preserved = conversations.get_conversation(unrelated.id)
        assert preserved is not None and not preserved.archived
        return
    if case.startswith("limit-"):
        # Bounded caching must admit completed-key eviction without interrupting a shared create.
        from omnigent.planes import inprocess
        from tests.server.routes.test_factory_identity_routes import _alice_host

        monkeypatch.setattr(inprocess, "_ROLE_START_LIMIT", 2 if case == "limit-completed" else 1)
        with recorded_statements(db_uri) as statements:
            if case == "limit-completed":
                first = await app.state.role_sessions.create(body)
                next_body = body.model_copy(update={"start_key": body.start_key + ":second"})
                second = await app.state.role_sessions.create(next_body)
                third = await app.state.role_sessions.create(
                    body.model_copy(update={"start_key": body.start_key + ":third"})
                )
                kept = await app.state.role_sessions.create(next_body)
                replay = await app.state.role_sessions.create(body)
                assert kept.joined and kept.session_id == second.session_id
                assert (
                    not third.joined
                    and not replay.joined
                    and replay.session_id != first.session_id
                )
                assert conversations.get_conversation(first.session_id) is not None
            else:
                release = asyncio.Event()
                async with _alice_host(app, db_uri, release_worktrees=release) as (
                    host_id,
                    worktrees,
                ):
                    hosted = body.model_copy(
                        update={
                            "fields": {
                                **body.fields,
                                "host_id": host_id,
                                "git": {"branch_name": "feature/capacity"},
                            }
                        }
                    )
                    creating = asyncio.create_task(app.state.role_sessions.create(hosted))
                    joining = None
                    try:
                        async with asyncio.timeout(10):
                            while not worktrees:
                                await asyncio.sleep(0)
                        joining = asyncio.create_task(app.state.role_sessions.create(hosted))
                        with pytest.raises(OmnigentError) as error:
                            await asyncio.wait_for(
                                app.state.role_sessions.create(
                                    hosted.model_copy(
                                        update={"start_key": hosted.start_key + ":new"}
                                    )
                                ),
                                10,
                            )
                        assert error.value.code == ErrorCode.RUNNER_UNAVAILABLE
                    finally:
                        release.set()
                        result = await creating
                        if joining is not None:
                            joined = await joining
                    assert joined.joined and joined.session_id == result.session_id
                    assert len(worktrees) == 1
        assert not [sql for sql in statements if "project_identities" in sql.lower()]
        assert (
            SqlAlchemyProjectIdentityStore(db_uri)
            .get_identity(project_id, identity_id)
            .active_session_id
            is None
        )
        return
    if case == "stored-decode":
        from omnigent.db.db_models import SqlConversation
        from omnigent.db.utils import get_or_create_engine

        session_id = (await app.state.role_sessions.create(body)).session_id

        def stored_overrides(raw: str) -> None:
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.workspace_id == 0, SqlConversation.id == session_id)
                    .values(session_overrides=raw)
                )

        # Real persisted decoding failures must remain retryable rather than reject valid settings.
        stored_overrides("{")
    with recorded_statements(db_uri) as statements:
        if case not in {"ready", "owner-enabled"}:
            error_type = (
                ValueError if case == "stored-decode" and form == "inprocess" else OmnigentError
            )
            with pytest.raises(error_type) as error:
                await app.state.role_sessions.create(body)
            if isinstance(error.value, OmnigentError):
                assert (
                    error.value.code
                    == {
                        "invalid": ErrorCode.INVALID_INPUT,
                        "invalid-type": ErrorCode.INVALID_INPUT,
                        "conflict": ErrorCode.CONFLICT,
                        "flag-off": ErrorCode.RUNNER_UNAVAILABLE,
                        "project-off": ErrorCode.RUNNER_UNAVAILABLE,
                        "stored-decode": ErrorCode.RUNNER_UNAVAILABLE,
                    }[case]
                )
        else:
            made, again = await asyncio.gather(
                app.state.role_sessions.create(body), app.state.role_sessions.create(body)
            )
            assert {made.joined, again.joined} == {False, True}
            assert made.session_id == again.session_id
            assert conversations.get_conversation(made.session_id) is not None
    assert not [sql for sql in statements if "project_identities" in sql.lower()]
    if case == "flag-off":
        assert statements == []
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None
    if case == "stored-decode":
        stored_overrides("{}")
        retried = await app.state.role_sessions.create(body)
        assert retried.session_id == session_id and retried.joined
    if case.startswith("invalid"):
        assert conversations.list_conversations(limit=1).data == []
        fixed = body.model_copy(update={"fields": {"agent_id": IDENTITY_AGENT_ID}})
        assert (await app.state.role_sessions.create(fixed)).joined is False


async def test_role_session_golden_requests_and_replies(client_for: Any, db_uri: str) -> None:
    # Frozen requests catch wire skew and prove the receiver needs no role row.
    public = client_for("factory")
    app = public._transport.app
    internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))
    fixtures = Path(__file__).parents[2] / "planes" / "fixtures" / "v1"
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=internal), base_url="http://plane"
        ) as raw,
        HttpRoleSessions(
            token="role-test-token", transport=httpx.ASGITransport(app=internal)
        ) as client,
    ):
        for file in sorted(fixtures.glob("role-*.request.json")):
            wire = json.loads(file.read_text())
            reply = json.loads(file.with_name(file.name.replace(".request", ".reply")).read_text())
            body = RoleSessionRequest.model_validate(wire)
            projects = SqlAlchemyProjectStore(db_uri)
            if projects.get(body.project_id, user_id=body.user_id) is None:
                projects.create(body.project_id, "Wire project", body.user_id)
                app.state.factory.settings.update(
                    body.project_id, actor_user_id=body.user_id, changes={"enabled": True}
                )
            if reply["joined"]:
                await app.state.role_session_create.create(body)
            with recorded_statements(db_uri) as statements:
                response = await raw.post(
                    "/internal/v1/role-sessions",
                    json={**wire, "future_optional": True},
                    headers={"X-Omnigent-Plane-Token": "role-test-token", "X-Workspace-Id": "999"},
                )
                assert response.status_code == 200, response.text
                assert {**response.json(), "session_id": "<allocated>"} == reply
                assert response.headers["X-Omnigent-Plane-Api"] == PLANE_API_VERSION
                retried = await client.create(body)
                assert retried.session_id == response.json()["session_id"] and retried.joined
            assert not [sql for sql in statements if "project_identities" in sql.lower()]


@pytest.mark.parametrize("changed", [None, "role", "agent", "project", "agent-session"])
async def test_role_claim_materializes_artifacts_before_its_transaction(
    client_for: Any, db_uri: str, tmp_path: Path, changed: str | None
) -> None:
    # Cold artifact reads expose lock-held network I/O that warm-cache journeys conceal.
    from omnigent.db.query_context import current_query_name

    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    reads: list[str | None] = []
    shared_agent = None
    sibling = None
    sibling_started = False
    if changed == "agent-session":
        agents = app.state.factory.agent_store
        shared_id = uuid.uuid4().hex
        shared_bundle = f"{shared_id}/bundle"
        app.state.factory.artifact_store.put(
            shared_bundle, app.state.factory.artifact_store.get(f"{IDENTITY_AGENT_ID}/bundle")
        )
        shared_agent = agents.create_user_agent(
            shared_id, "Shared role agent", shared_bundle, ALICE
        )
        app.state.factory.identities.update_identity(
            project_id, identity_id, actor_user_id=ALICE, agent_id=shared_agent.id
        )
        sibling = app.state.factory.identities.create_identity(
            project_id, actor_user_id=ALICE, name="Sibling", agent_id=shared_agent.id
        )

    class ObservedArtifacts(LocalArtifactStore):
        def get(self, key: str) -> bytes:
            nonlocal sibling_started
            reads.append(current_query_name())
            if changed == "role":
                app.state.factory.identities.update_identity(
                    project_id,
                    identity_id,
                    actor_user_id=ALICE,
                    session_overrides={"workspace": "/work/changed"},
                )
            elif changed == "agent":
                store = app.state.factory.agent_store
                agent = store.get_for_factory(IDENTITY_AGENT_ID)
                store.update(agent.id, agent.bundle_location)
            elif changed == "project":
                store = app.state.factory._project_store
                project = store.get(project_id, user_id=ALICE)
                store.update(
                    project_id,
                    user_id=ALICE,
                    config={**project.config, "workspace": "/work/changed"},
                )
            elif (
                changed == "agent-session"
                and shared_agent is not None
                and key == shared_agent.bundle_location
                and not sibling_started
            ):
                assert sibling is not None
                sibling_started = True
                conversations = SqlAlchemyConversationStore(db_uri)
                first = conversations.create_conversation(
                    agent_id=shared_agent.id,
                    project_id=project_id,
                    labels={PROJECT_IDENTITY_LABEL_KEY: sibling.id},
                )
                SqlAlchemyPermissionStore(db_uri).grant(ALICE, first.id, LEVEL_OWNER)
                assert app.state.factory.identities.set_active_session(
                    project_id, sibling.id, first.id
                )
            return super().get(key)

    app.state.factory.agent_cache = AgentCache(
        ObservedArtifacts(str(tmp_path / "artifacts")), tmp_path / "cold-role-cache"
    )
    response = await _start(client, project_id, identity_id)
    settings_changed = changed is not None and changed != "agent-session"
    assert response.status_code == (409 if settings_changed else 200), response.text
    assert reads
    assert not any(name and "prepare_project_identity_session" in name for name in reads)
    if changed == "agent-session":
        assert shared_agent is not None
        assert (
            app.state.factory.agent_store.get_for_factory(shared_agent.id).session_id is not None
        )
    if settings_changed:
        assert (
            app.state.factory.identities.get_identity(project_id, identity_id).active_session_id
            is None
        )
        retry = await _start(client, project_id, identity_id)
        assert retry.status_code == 200, retry.text


@pytest.mark.parametrize("captured", [None, "registered-generation"])
@pytest.mark.parametrize(
    "phase", ["fresh", "cached", "bind", "after-create", "adopt-inprocess", "adopt-http"]
)
async def test_http_role_create_preserves_revoked_account_authority(
    client_for: Any, db_uri: str, captured: str | None, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An independently scoped receiver must reject authority revoked while HTTP is delayed.
    from omnigent.db.account_authority import account_authority_scope
    from omnigent.db.db_models import SqlUser
    from omnigent.db.utils import get_or_create_engine

    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyPermissionStore(db_uri).ensure_user(ALICE)
    engine = get_or_create_engine(db_uri)
    old, new = captured, uuid.uuid4().hex
    with engine.begin() as connection:
        connection.execute(
            sa.update(SqlUser).where(SqlUser.id == ALICE).values(account_generation=old)
        )
    internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))

    armed = phase == "fresh"

    class RevokedInTransit(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if armed:
                with engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlUser)
                        .where(SqlUser.id == ALICE)
                        .values(account_generation=new)
                    )
            with account_authority_scope(None, None):
                return await httpx.ASGITransport(app=internal).handle_async_request(request)

    body = RoleSessionRequest(
        workspace_id=0,
        project_id=project_id,
        identity_id=identity_id,
        start_key=f"{identity_id}:none",
        user_id=ALICE,
        title="Role",
        fields={"agent_id": IDENTITY_AGENT_ID},
    )
    if phase.startswith("adopt-"):
        from opentelemetry import metrics
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import InMemoryMetricReader

        from omnigent.db.query_context import current_query_name
        from omnigent.factory.access import FactoryCaller
        from omnigent.factory.identity_sessions import start_identity_session

        _use_role_form(client, phase.removeprefix("adopt-"))
        reader = InMemoryMetricReader()
        provider = MeterProvider(metric_readers=[reader])
        monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
        monkeypatch.setattr(metrics, "get_meter", provider.get_meter)
        rotated = False

        def rotate_before_adoption(_session, transaction):
            nonlocal rotated
            if (
                not rotated
                and transaction.parent is None
                and (current_query_name() or "").endswith(".set_project_identity_session")
            ):
                rotated = True
                with engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlUser)
                        .where(SqlUser.id == ALICE)
                        .values(account_generation=new)
                    )

        sa.event.listen(sa.orm.Session, "after_transaction_create", rotate_before_adoption)
        try:
            context = Request({"type": "http", "app": app, "headers": []})
            project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
            assert project is not None
            caller = FactoryCaller(ALICE, project, LEVEL_MANAGE)
            with account_authority_scope(ALICE, old), pytest.raises(OmnigentError) as rejection:
                await start_identity_session(context, app.state.factory, caller, identity_id)
            assert rejection.value.code == ErrorCode.UNAUTHORIZED and rotated
            assert (
                app.state.factory.identities.get_identity(
                    project_id, identity_id
                ).active_session_id
                is None
            )
            [candidate] = (
                SqlAlchemyConversationStore(db_uri)
                .list_conversations(limit=10, include_archived=True)
                .data
            )
            assert candidate.archived is (phase == "adopt-inprocess")
            data = reader.get_metrics_data()
            kept = (
                sum(
                    point.value
                    for resource in data.resource_metrics
                    for scope in resource.scope_metrics
                    for metric in scope.metrics
                    if metric.name == "omnigent.planes.role_sessions.kept"
                    for point in metric.data.data_points
                )
                if data is not None
                else 0
            )
            assert kept == (1 if phase == "adopt-http" else 0)
        finally:
            sa.event.remove(sa.orm.Session, "after_transaction_create", rotate_before_adoption)
            provider.shutdown()
        return
    async with HttpRoleSessions(token="role-test-token", transport=RevokedInTransit()) as plane:
        primed = None
        if phase == "after-create":
            from omnigent.db.query_context import current_query_name

            rotated = False

            def rotate_after_ready(_session):
                nonlocal rotated
                if not rotated and (current_query_name() or "").endswith(".replace_label_if"):
                    rotated = True
                    with engine.begin() as connection:
                        connection.execute(
                            sa.update(SqlUser)
                            .where(SqlUser.id == ALICE)
                            .values(account_generation=new)
                        )

            sa.event.listen(sa.orm.Session, "after_commit", rotate_after_ready)
            try:
                with account_authority_scope(ALICE, old), pytest.raises(OmnigentError) as error:
                    await plane.create(body)
                assert error.value.code == ErrorCode.UNAUTHORIZED and rotated
                rows = (
                    SqlAlchemyConversationStore(db_uri)
                    .list_conversations(limit=10, include_archived=True)
                    .data
                )
                assert rows and all(row.archived for row in rows)
                assert (
                    app.state.factory.identities.get_identity(
                        project_id, identity_id
                    ).active_session_id
                    is None
                )
            finally:
                sa.event.remove(sa.orm.Session, "after_commit", rotate_after_ready)
            return
        if phase != "fresh":
            # Revocation after a ready create must fence both replay and adoption.
            with account_authority_scope(ALICE, old):
                primed = await plane.create(body)
            armed = True
        identities = SqlAlchemyProjectIdentityStore(db_uri)
        if phase == "bind":
            with engine.begin() as connection:
                connection.execute(
                    sa.update(SqlUser).where(SqlUser.id == ALICE).values(account_generation=new)
                )
            with account_authority_scope(ALICE, old), pytest.raises(OmnigentError) as error:
                await asyncio.to_thread(
                    identities.set_active_session,
                    project_id,
                    identity_id,
                    primed.session_id,
                    expected=None,
                )
            assert error.value.code == ErrorCode.UNAUTHORIZED
            assert identities.get_identity(project_id, identity_id).active_session_id is None
            return
        with account_authority_scope(ALICE, old), pytest.raises(OmnigentError) as error:
            await plane.create(body)
        assert error.value.code == ErrorCode.UNAUTHORIZED
        assert identities.get_identity(project_id, identity_id).active_session_id is None
        if primed is not None:
            assert (
                SqlAlchemyConversationStore(db_uri).get_conversation(primed.session_id) is not None
            )
            return
        assert SqlAlchemyConversationStore(db_uri).list_conversations(limit=1).data == []
        from omnigent.db.db_models import SqlSessionPermission

        with engine.connect() as connection:
            assert (
                connection.execute(
                    sa.select(SqlSessionPermission.conversation_id)
                    .where(
                        SqlSessionPermission.workspace_id == 0,
                        SqlSessionPermission.user_id == ALICE,
                    )
                    .limit(1)
                ).first()
                is None
            )
        with account_authority_scope(ALICE, new):
            reply = await plane.create(body)
        assert reply.session_id and not reply.joined


@pytest.mark.parametrize("routing", ["keyed", "unkeyed", "changed"])
async def test_http_role_create_routes_to_the_saved_host(
    client_for: Any, db_uri: str, routing: str
) -> None:
    # Separate replica registries expose loss of structured host-affinity recovery.
    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from tests.server.routes.test_factory_identity_routes import _alice_host

    left, right = client_for("factory"), client_for("factory")
    project_id, identity_id = await _project_with_identity(left, db_uri, factory_on=True)
    apps = [
        create_session_plane_app(c._transport.app, auth=SharedTokenAuth("role-test-token"))
        for c in (left, right)
    ]
    keys: list[str | None] = []
    async with _alice_host(right._transport.app, db_uri) as (host_id, _worktrees):

        class RoutedPlane(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
                keys.append(key)
                if routing == "changed" and len(keys) == 1:
                    del request.headers[OMNIGENT_SLICE_KEY_HEADER]
                    target = apps[0]
                else:
                    on_host = key is None if routing == "unkeyed" else key == host_id
                    target = apps[1] if on_host else apps[0]
                return await httpx.ASGITransport(app=target).handle_async_request(request)

        body = RoleSessionRequest(
            workspace_id=0,
            project_id=project_id,
            identity_id=identity_id,
            start_key=f"{identity_id}:none",
            user_id=ALICE,
            title="Role",
            fields={"agent_id": IDENTITY_AGENT_ID, "host_id": host_id, "workspace": "/work/repo"},
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=apps[0]), base_url="http://plane"
        ) as raw:
            refusal = await raw.post(
                "/internal/v1/role-sessions",
                json=body.model_dump(),
                headers={
                    "X-Omnigent-Plane-Token": "role-test-token",
                    OMNIGENT_SLICE_KEY_HEADER: host_id,
                },
            )
        assert refusal.status_code == 400, refusal.text
        assert refusal.json()["code"] == ErrorCode.WRONG_REPLICA
        assert refusal.json()["slice_key"] is None
        async with HttpRoleSessions(token="role-test-token", transport=RoutedPlane()) as plane:
            reply = await plane.create(body)
        assert reply.session_id and not reply.joined
        assert (
            keys
            == {
                "keyed": [host_id],
                "unkeyed": [host_id, None],
                "changed": [host_id, host_id],
            }[routing]
        )


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "browser_tools,surface", [(None, "web"), ("on", "desktop"), ("trusted", "desktop")]
)
async def test_the_owner_starts_an_identity_session_in_person_and_later_starts_resume_it(
    client_for: Any, db_uri: str, form: str, browser_tools: str | None, surface: str
) -> None:
    client = client_for("factory")
    _use_role_form(client, form)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    headers = {**HEADERS, "X-Omnigent-Client": surface}
    if browser_tools is not None:
        headers["X-Omnigent-Browser-Agent-Tools"] = f" {browser_tools.upper()} "
    started = await _start(client, project_id, identity_id, headers)
    assert started.status_code == 200, started.text
    assert started.json()["created"] is True and started.json()["identity_id"] == identity_id
    session = conversations.get_conversation(started.json()["session_id"])
    assert session is not None and session.title == "Reviewer"
    assert (session.agent_id, session.workspace) == (IDENTITY_AGENT_ID, "/work/reviewer")
    assert session.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
    from omnigent.telemetry.surface import CLIENT_SURFACE_LABEL_KEY
    from omnigent.tools.browser_agent_tools import (
        BROWSER_AGENT_TOOLS_LABEL,
        browser_agent_tools_turn_flag,
    )

    assert session.labels.get(CLIENT_SURFACE_LABEL_KEY) == surface
    assert session.labels.get(BROWSER_AGENT_TOOLS_LABEL) == browser_tools
    assert browser_agent_tools_turn_flag(session.labels) == {
        "browser_agent_tools": browser_tools == "on",
        "browser_trusted_input": browser_tools in {"on", "trusted"},
    }
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == session.id

    resumed = await _start(client, project_id, identity_id.upper())
    assert resumed.json() == {**started.json(), "created": False}
    conversations.update_conversation(session.id, archived=True)
    replaced = (await _start(client, project_id, identity_id)).json()
    assert replaced["created"] is True and replaced["session_id"] != session.id

    # A retired identity offers no session and starts none; its running one isn't stopped.
    identity_url = f"/v1/projects/{project_id}/identities/{identity_id}"
    retire = await client.post(f"{identity_url}/retire", json={"reason": "Done"}, headers=HEADERS)
    assert retire.status_code == 200 and retire.json()["active_session_id"] is None
    assert (await _start(client, project_id, identity_id)).status_code == 400
    running = conversations.get_conversation(replaced["session_id"])
    assert running is not None and not running.archived
    assert (await client.post(f"{identity_url}/restore", headers=HEADERS)).status_code == 200
    restored = (await _start(client, project_id, identity_id)).json()
    assert (restored["session_id"], restored["created"]) == (replaced["session_id"], False)

    # It runs as the owner, so only the owner starts it, in person.
    _share(db_uri, project_id, LEVEL_MANAGE)
    assert (await _start(client, project_id, identity_id, AS_BOB)).status_code == 403
    for headers in (_from_agent(db_uri, ALICE), _token_only(ALICE)):
        assert (await _start(client, project_id, identity_id, headers)).status_code == 403
    assert (await _start(client, project_id, "0" * 31 + "2")).status_code == 404


@pytest.mark.parametrize("succeeds", [True, False])
async def test_factory_start_telemetry(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    succeeds: bool,
) -> None:
    from unittest.mock import AsyncMock, Mock

    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    private_prompt = "Private ticket instructions for the role"
    factory.identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, instructions=private_prompt
    )
    queue_usage = Mock()
    monkeypatch.setattr(factory, "queue_usage", queue_usage)
    if not succeeds:
        monkeypatch.setattr(
            client._transport.app.state.role_sessions,
            "create",
            AsyncMock(side_effect=OmnigentError(private_prompt, code=ErrorCode.CONFLICT)),
        )
    caplog.set_level("INFO")
    caplog.clear()
    response = await _start(client, project_id, identity_id)
    assert response.status_code == (200 if succeeds else 409), response.text
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "").startswith("factory_role_session_")
    ]
    assert record.event_name == (
        "factory_role_session_started" if succeeds else "factory_role_session_start_failed"
    )
    assert record.levelname == ("INFO" if succeeds else "WARNING")
    assert record.attributes == {
        "project_id": project_id,
        "identity_id": identity_id,
        "role_kind": "role",
        "trigger": "manual",
        **({} if succeeds else {"error_class": ErrorCode.CONFLICT}),
    }
    assert all(private_prompt not in str(value) for value in record.attributes.values())
    if not succeeds:
        queue_usage.assert_not_called()
        return
    session_id = response.json()["session_id"]
    assert record.session_id == session_id
    queue_usage.assert_called_once_with(
        "session.started",
        project_id=project_id,
        user_id=ALICE,
        session_id=session_id,
        subject_id=identity_id,
    )

    queue_usage.reset_mock()
    caplog.clear()
    resumed = await _start(client, project_id, identity_id)
    assert resumed.status_code == 200 and resumed.json()["created"] is False
    [record] = [
        record
        for record in caplog.records
        if getattr(record, "event_name", "").startswith("factory_role_session_")
    ]
    assert record.event_name == "factory_role_session_resumed"
    assert record.session_id == session_id
    queue_usage.assert_called_once_with(
        "session.started",
        project_id=project_id,
        user_id=ALICE,
        session_id=session_id,
        subject_id=identity_id,
    )


async def test_factory_stop_telemetry(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import Mock, call

    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    queue_usage = Mock()
    monkeypatch.setattr(factory, "queue_usage", queue_usage)
    caplog.set_level("INFO")

    def role_events() -> list[Any]:
        return [
            record
            for record in caplog.records
            if getattr(record, "event_name", "").startswith("factory_role_session_")
        ]

    def stop() -> Any:
        return client.post(
            f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
        )

    # Start, Stop, then Start again: the restart reuses the session and counts as a resume.
    response = await _start(client, project_id, "orchestrator")
    assert response.status_code == 200, response.text
    session_id = response.json()["session_id"]
    stopped = await stop()
    assert stopped.status_code == 200, stopped.text
    restarted = await _start(client, project_id, "orchestrator")
    assert restarted.status_code == 200, restarted.text
    assert restarted.json()["session_id"] == session_id
    assert [(record.event_name, record.session_id) for record in role_events()] == [
        ("factory_role_session_started", session_id),
        ("factory_role_session_stopped", session_id),
        ("factory_role_session_resumed", session_id),
    ]
    assert queue_usage.call_args_list == 2 * [
        call(
            "session.started",
            project_id=project_id,
            user_id=ALICE,
            session_id=session_id,
            subject_id=LEAD_IDENTITY_UUID,
        )
    ]
    private_prompt = "Private stop ticket text"

    async def fail_stop(*args: Any, **kwargs: Any) -> None:
        await kwargs["before_stop"]()
        raise OmnigentError(private_prompt, code=ErrorCode.RUNNER_UNAVAILABLE)

    for succeeds in (True, False):
        if not succeeds:
            monkeypatch.setattr(client._transport.app.state, "role_session_stop", fail_stop)
        caplog.clear()
        stopped = await stop()
        assert stopped.status_code == (200 if succeeds else 503), stopped.text
        [record] = role_events()
        assert record.event_name == "factory_role_session_stopped"
        assert record.levelname == ("INFO" if succeeds else "WARNING")
        assert record.session_id == session_id
        assert record.attributes == {
            "project_id": project_id,
            "identity_id": LEAD_IDENTITY_UUID,
            "role_kind": "lead",
            "trigger": "manual",
            "outcome": "succeeded" if succeeds else "failed",
            **({} if succeeds else {"error_class": ErrorCode.RUNNER_UNAVAILABLE}),
        }
        assert all(private_prompt not in str(value) for value in record.attributes.values())


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "actor",
    [
        "owner",
        "manager",
        "editor",
        "viewer",
        "revoked",
        "owner-agent",
        "manager-agent",
        "capped",
        "revoked-start",
        "revoked-stop",
        "manager-default-agent",
        "manager-empty-object",
        "manager-owner-scope",
    ],
)
async def test_lead_lifecycle_actor_grid(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, form: str, actor: str
) -> None:
    # This real-store security grid guards authority, revocation and provenance across both planes.
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.host.frames import HostStopRunnerFrame, decode_host_frame
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
    from tests.server.helpers import install_recording_runner

    owner_scope_entries: list[str | None] = []

    @contextmanager
    def owner_scope(owner_id: str | None) -> Iterator[None]:
        owner_scope_entries.append(owner_id)
        yield

    client = client_for(
        "factory", factory_owner_scope=owner_scope if actor == "manager-owner-scope" else None
    )
    app = client._transport.app
    project_id, other_role = await _project_with_identity(client, db_uri, factory_on=True)
    host_id = _online_host(app, monkeypatch)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.get(project_id, user_id=ALICE)
    config = {**project.config, "host_id": host_id}
    if actor == "manager-default-agent":
        config.pop("agent_id")
    projects.update(project_id, config=config, user_id=ALICE)
    _use_role_form(client, form)
    if actor == "manager-owner-scope":
        _share(db_uri, project_id, LEVEL_READ)
        refused = await _start(client, project_id, "orchestrator", AS_BOB)
        assert refused.status_code == 403, refused.text
        assert owner_scope_entries == []
    _share(
        db_uri, project_id, {"editor": LEVEL_EDIT, "viewer": LEVEL_READ}.get(actor, LEVEL_MANAGE)
    )
    headers = HEADERS if actor == "owner" else AS_BOB
    if actor == "revoked":
        SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
    elif actor in {"owner-agent", "capped"}:
        headers = _agent_in(db_uri, project_id)
        if actor == "capped":
            app.state.factory.conversation_store.set_labels(
                headers[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: str(LEVEL_MANAGE)}
            )
    elif actor == "manager-agent":
        headers = _from_agent(db_uri, BOB)
    headers = {**headers, "X-Omnigent-Browser-Agent-Tools": "on"}
    url = f"/v1/projects/{project_id}/identities/orchestrator/session"
    manager = actor in {
        "manager",
        "manager-default-agent",
        "manager-empty-object",
        "manager-owner-scope",
    }
    allowed = actor == "owner" or manager
    expected = 200 if allowed else 404 if actor == "revoked" else 403
    store = app.state.factory.conversation_store
    if actor in {"revoked-start", "revoked-stop"}:
        revoked = False

        def revoke_after_read(action, *args, **kwargs):
            nonlocal revoked
            result = action(*args, **kwargs)
            if not revoked:
                SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
                revoked = True
            return result

        if actor == "revoked-start":
            prepare = app.state.factory.identities.prepare_session_start
            monkeypatch.setattr(
                app.state.factory.identities,
                "prepare_session_start",
                lambda *args, **kwargs: revoke_after_read(prepare, *args, **kwargs),
            )
        else:
            seeded = await _start(client, project_id, "orchestrator")
            assert seeded.status_code == 200, seeded.text
            session_id = seeded.json()["session_id"]
            read = store.get_conversation
            monkeypatch.setattr(
                store,
                "get_conversation",
                lambda *args, **kwargs: revoke_after_read(read, *args, **kwargs),
            )
        response = await client.post(
            url + ("/stop" if actor == "revoked-stop" else ""), headers=AS_BOB
        )
        assert revoked
        assert response.status_code == 403, response.text
        if actor == "revoked-start":
            assert not store.list_conversations(limit=10).data
        else:
            assert not store.get_conversation(session_id).archived
        return
    previous_session_id = None
    for phase in ("start", "restart"):
        response = await client.post(
            url, headers=headers, **({"json": {}} if actor == "manager-empty-object" else {})
        )
        assert response.status_code == expected, (phase, response.text)
        if not allowed:
            continue
        if actor == "manager-owner-scope":
            assert owner_scope_entries and set(owner_scope_entries) == {ALICE}
        start_reply = response.json()
        assert start_reply["created"] is True
        if previous_session_id is None:
            assert "previous_session_id" not in start_reply
            assert "session_notice" not in start_reply
        else:
            assert store.get_conversation(previous_session_id).archived
            assert start_reply["previous_session_id"] == previous_session_id
            assert start_reply["session_notice"] == (
                "Started a new session because the previous session is no longer resumable."
            )
        session_id = start_reply["session_id"]
        session = store.get_conversation(session_id)
        assert store.get_session_owner(session_id, owner_only=True) == ALICE
        assert (session.host_id, session.agent_id, session.workspace) == (
            host_id,
            _native_copy_id(project_id, LEAD_IDENTITY_UUID, CLAUDE_NATIVE_AGENT_NAME)
            if actor == "manager-default-agent"
            else PROJECT_AGENT_ID,
            "/work/p",
        )
        assert session.labels.get(FACTORY_STARTED_BY_LABEL_KEY) == (BOB if manager else None)
        assert session.labels.get("omnigent.browser_agent_tools") == (None if manager else "on")
        resumed = await client.post(url, headers=headers)
        assert resumed.status_code == 200, resumed.text
        expected_resume = {
            key: value
            for key, value in start_reply.items()
            if key not in {"previous_session_id", "session_notice"}
        }
        assert resumed.json() == {**expected_resume, "created": False}
        if phase == "start":
            store.update_conversation(session_id, archived=True)
            previous_session_id = session_id
    if not allowed:
        seeded = await _start(client, project_id, "orchestrator")
        assert seeded.status_code == 200, seeded.text
        session_id = seeded.json()["session_id"]
    # Registry-only runners do not answer HTTP, so supply both Stop acknowledgements.
    stop_target = store.get_conversation(session_id)
    host_stops: list[str] = []
    send_host = app.state.host_registry.send_text

    def answer_host_stop(connection: Any, payload: str) -> None:
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStopRunnerFrame):
            host_stops.append(frame.runner_id)
            app.state.tunnel_registry.deregister(frame.runner_id, retire=False)
            connection.pending_stops[frame.request_id].set_result({"status": "stopped"})
        else:
            send_host(connection, payload)

    async def answer_runner_stop(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v1/sessions/{session_id}/events"
        assert json.loads(request.content) == {"type": "stop_session"}
        return httpx.Response(204)

    monkeypatch.setattr(app.state.host_registry, "send_text", answer_host_stop)
    with monkeypatch.context() as stopping:
        recording = install_recording_runner(stopping, answer_runner_stop)
        async with recording.client:
            stopped = await asyncio.wait_for(
                client.post(url + "/stop", headers=headers), timeout=budget(10)
            )
        assert recording.requests == (
            [("POST", f"/v1/sessions/{session_id}/events")] if allowed else []
        )
    assert stopped.status_code == expected, stopped.text
    assert host_stops == ([stop_target.runner_id] if allowed and stop_target.runner_id else [])
    session = store.get_conversation(session_id)
    assert not session.archived
    assert FACTORY_STOPPED_BY_LABEL_KEY not in session.labels
    if allowed:
        roster_response = (
            await client.get(f"/v1/projects/{project_id}/identities", headers=headers)
        ).json()
        assert roster_response["lead_session_controls"] is True
        roster = roster_response["data"]
        lead = next(item for item in roster if item["is_lead"])
        assert lead["active_session_id"] == session_id
        assert "session_stopped_by" not in lead
    if manager:
        owner_roster = (
            await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
        ).json()["data"]
        owner_lead = next(item for item in owner_roster if item["is_lead"])
        assert owner_lead["active_session_id"] == session_id
        assert "session_stopped_by" not in owner_lead
        forked = await client.post(f"/v1/sessions/{session_id}/fork", json={}, headers=HEADERS)
        assert forked.status_code == 201, forked.text
        fork = store.get_conversation(forked.json()["id"])
        assert FACTORY_STARTED_BY_LABEL_KEY not in fork.labels
        assert FACTORY_STOPPED_BY_LABEL_KEY not in fork.labels
        for archived in (False, True):
            changed = await client.patch(
                f"/v1/sessions/{session_id}", json={"archived": archived}, headers=HEADERS
            )
            assert changed.status_code == 200, changed.text
            assert FACTORY_STOPPED_BY_LABEL_KEY not in store.get_conversation(session_id).labels
        assert (await _start(client, project_id, other_role, AS_BOB)).status_code == 403
        assert (
            await client.patch(
                f"/v1/sessions/{session_id}", json={"archived": True}, headers=AS_BOB
            )
        ).status_code == 403
        for payload in (
            {"host_id": "other-host"},
            {"agent_id": IDENTITY_AGENT_ID},
            {"labels": {FACTORY_STARTED_BY_LABEL_KEY: ALICE}},
            {"unexpected": True},
        ):
            assert (await client.post(url, json=payload, headers=AS_BOB)).status_code == 422
        for content in (b"null", b"[]", b"false", b"1", b'"text"', b"{", b" "):
            assert (await client.post(url, content=content, headers=AS_BOB)).status_code == 422
        if actor == "manager-empty-object":

            async def undecodable(_request):
                raise RecursionError

            with monkeypatch.context() as parser:
                parser.setattr(Request, "json", undecodable)
                assert (await client.post(url, content=b"[", headers=AS_BOB)).status_code == 422
        SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
        assert (await client.post(url, headers=AS_BOB)).status_code == 404
        assert (await client.post(url + "/stop", headers=AS_BOB)).status_code == 404


@pytest.mark.parametrize(
    ("form", "plane"), [("inprocess", "all"), ("http", "all"), ("inprocess", "session")]
)
async def test_lead_stop_start_resumes_context_repro(
    client_for: Any, db_uri: str, form: str, plane: str
) -> None:
    """Repro: Stop followed by Start must preserve the Lead's conversation."""
    # A split deployment serves this route from its session plane.
    client = client_for("factory", plane=plane)
    _use_role_form(client, form)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    url = f"/v1/projects/{project_id}/identities/orchestrator/session"
    started = await client.post(url, headers=HEADERS)
    assert started.status_code == 200, started.text
    assert started.json()["created"] is True
    session_id = started.json()["session_id"]
    store = client._transport.app.state.factory.conversation_store
    from omnigent.entities import NewConversationItem

    [message] = store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_context",
                data=MessageData(
                    role="assistant",
                    content=[{"type": "output_text", "text": "Keep this conversation"}],
                    agent="assistant",
                ),
            )
        ],
    )

    stopped = await client.post(url + "/stop", headers=HEADERS)
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["stopped"] is True
    resumed = await client.post(url, headers=HEADERS)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["session_id"] == session_id
    assert resumed.json()["created"] is False
    session = store.get_conversation(session_id)
    assert session is not None and not session.archived
    assert store.get_item(session_id, message.id) == message
    assert FACTORY_STOPPED_BY_LABEL_KEY not in session.labels
    roster = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    lead = next(item for item in roster.json()["data"] if item["is_lead"])
    assert lead["active_session_id"] == session_id


async def _relay_runner_events(
    store: Any, session_id: str, runner_id: str, *events: dict[str, Any]
) -> list[Any]:
    """Relay ``events`` from ``runner_id`` through the real relay; return what subscribers saw."""
    from omnigent.runtime import session_stream
    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=body + "data: [DONE]\n\n")
    )
    async with (
        httpx.AsyncClient(transport=transport, base_url="https://runner.example.test") as runner,
        aclosing(session_stream.subscribe(session_id, ready_event={})) as live,
    ):
        await anext(live)
        try:
            await _relay_runner_stream_once(session_id, runner, store, runner_id=runner_id)
        finally:
            session_stream.close(session_id)
        return [event async for event in live]


_TURN_EDGES = {
    "running": {"type": "session.status", "status": "running"},
    "terminal": {"type": "response.cancelled"},
}


@pytest.mark.parametrize("edge", ["running", "terminal"])
@pytest.mark.parametrize("order", ["resumed-after-stop", "stale-during-stop"])
async def test_only_the_fenced_runners_turn_edge_lifts_its_fence(
    client_for: Any, db_uri: str, edge: str, order: str
) -> None:
    """Another runner's turn edge passes through but leaves a runner's Stop fence in place."""
    from omnigent.server.routes._sessions.common import (
        _interrupt_fence_runners,
        _interrupt_fenced_sessions,
    )

    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    started = await _start(client, project_id, "orchestrator")
    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    store = client._transport.app.state.factory.conversation_store
    # resumed-after-stop: Stop fenced A, then the Lead resumed on C.
    # stale-during-stop: Stop fenced the new binding C while old runner A's relay still runs.
    fenced, bound, other = (
        ("lead-runner-c", "lead-runner-c", "lead-runner-a")
        if order == "stale-during-stop"
        else ("lead-runner-a", "lead-runner-c", "lead-runner-c")
    )
    store.clear_runner_id(session_id)
    assert store.set_runner_id(session_id, bound)
    _interrupt_fence_runners[session_id] = fenced
    _interrupt_fenced_sessions.add(session_id)
    try:
        late = {"type": "response.output_text.delta", "delta": "Stopped runner output"}
        assert late not in await _relay_runner_events(store, session_id, fenced, late)

        output = {"type": "response.output_text.delta", "delta": "Other runner output"}
        relayed = await _relay_runner_events(store, session_id, other, _TURN_EDGES[edge], output)
        assert _TURN_EDGES[edge]["type"] in [event.get("type") for event in relayed]
        assert output in relayed
        assert session_id in _interrupt_fenced_sessions
        assert _interrupt_fence_runners.get(session_id) == fenced
        assert late not in await _relay_runner_events(store, session_id, fenced, late)
    finally:
        _interrupt_fenced_sessions.discard(session_id)
        _interrupt_fence_runners.pop(session_id, None)


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize("previous", ["none", "archived", "closed", "deleted"])
async def test_lead_fresh_start_is_explicit(
    client_for: Any, db_uri: str, form: str, previous: str
) -> None:
    client = client_for("factory")
    _use_role_form(client, form)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    store = client._transport.app.state.factory.conversation_store
    old_id = None
    if previous != "none":
        initial = await _start(client, project_id, "orchestrator")
        assert initial.status_code == 200, initial.text
        old_id = initial.json()["session_id"]
        if previous == "archived":
            store.update_conversation(old_id, archived=True)
        elif previous == "closed":
            store.set_labels(old_id, {"omnigent.closed": "true"})
        else:
            assert await store.delete_conversation(old_id)
    started = await _start(client, project_id, "orchestrator")
    assert started.status_code == 200, started.text
    result = started.json()
    assert result["created"] is True and result["session_id"] != old_id
    if previous in {"archived", "closed"}:
        assert result["previous_session_id"] == old_id
        assert "no longer resumable" in result["session_notice"]
        assert store.get_conversation(old_id) is not None
    elif previous == "none":
        assert "previous_session_id" not in result


async def test_failed_lead_stop_preserves_session(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    initial = await _start(client, project_id, "orchestrator")
    assert initial.status_code == 200, initial.text
    session_id = initial.json()["session_id"]

    async def fail_stop(*args: Any, **kwargs: Any) -> None:
        await kwargs["before_stop"]()
        raise OmnigentError("Runner did not stop", code=ErrorCode.RUNNER_UNAVAILABLE)

    monkeypatch.setattr(client._transport.app.state, "role_session_stop", fail_stop)
    stopped = await client.post(
        f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
    )
    assert stopped.status_code == 503, stopped.text
    store = client._transport.app.state.factory.conversation_store
    session = store.get_conversation(session_id)
    assert session is not None and not session.archived
    assert FACTORY_STOPPED_BY_LABEL_KEY not in session.labels
    resumed = await _start(client, project_id, "orchestrator")
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["session_id"] == session_id


@pytest.mark.parametrize("form", ["inprocess", "http"])
async def test_a_digest_wakes_the_same_lead_after_stop(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, form: str
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.factory import tickets
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.ticket_store import (
        NOTIFICATION_DIGEST_PENDING,
        NOTIFICATION_QUEUED,
        EventActor,
    )
    from omnigent.server import session_wake
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.startup_inputs import StartupInputContext, deliver_turn

    client = client_for("factory,factory_digest_writes")
    _use_role_form(client, form)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    started = await _start(client, project_id, "orchestrator")
    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    app = client._transport.app
    factory = app.state.factory
    store = factory.conversation_store
    runner_id, host_id = uuid.uuid4().hex, uuid.uuid4().hex
    store.set_host_id(session_id, host_id, workspace="/work/p")
    store.set_runner_id(session_id, runner_id)
    stop_runner = AsyncMock(return_value=True)
    stop_host_runner = AsyncMock(return_value=True)
    monkeypatch.setattr("omnigent.server.routes.sessions._stop_session_via_runner", stop_runner)
    monkeypatch.setattr(
        "omnigent.server.routes.sessions.routes_events._stop_host_runner_intentionally",
        stop_host_runner,
    )
    stopped = await client.post(
        f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
    )
    assert stopped.status_code == 200, stopped.text
    stop_runner.assert_awaited_once()
    assert stop_runner.await_args.args[0] == session_id
    assert stop_host_runner.await_args.args[:3] == (session_id, host_id, runner_id)
    session = factory.live_router_session(factory.project(project_id))
    assert session is not None and session.id == session_id and not session.archived
    assert FACTORY_STOPPED_BY_LABEL_KEY not in session.labels

    inputs = app.state.session_inputs
    sent = []
    connected = asyncio.Event()
    wakes = []
    monkeypatch.setattr(app.state, "tunnel_registry", {})

    async def dispatch(
        context: StartupInputContext, target: str, event: SessionEventInput
    ) -> dict[str, bool]:
        assert target == session_id
        assert await context.claim(store, target)
        sent.append(event.data["content"][0]["text"])
        return {"queued": True}

    async def wake(**kwargs: Any) -> tuple[object, Any]:
        wakes.append(kwargs["session_id"])
        await connected.wait()
        return object(), kwargs["conv"]

    monkeypatch.setattr(inputs, "dispatch", dispatch)
    monkeypatch.setattr("omnigent.server.routes.sessions.ensure_runner_connected", wake)

    async def deliver(destination: Any, text: str, *, actor: Any, **options: Any) -> bool | None:
        return await deliver_turn(
            app,
            inputs,
            destination,
            text,
            user_id=actor.user_id,
            factory_delivery=True,
            **options,
        )

    project = factory.project(project_id)
    ticket = tickets.create_ticket(
        factory, FactoryCaller(ALICE, project, LEVEL_MANAGE), title="Resume the Lead"
    )
    for event in factory.tickets.list_events(project_id, ticket["id"]).items:
        factory.tickets.set_notification_state(event, NOTIFICATION_QUEUED)
    event = factory.tickets.append_event(
        project_id,
        ticket["id"],
        kind="updated",
        actor=EventActor(ALICE),
        payload={"title": "New work after Stop"},
        notification_state=NOTIFICATION_DIGEST_PENDING,
    )
    text = "Ticket changed after Stop"
    batch = factory.tickets.reserve_notification_batch([event], session_id=session_id, text=text)
    assert batch is not None
    worker = FactoryNotifications(
        factory, deliver, elect_scanner=lambda: False, batch_writes_enabled=lambda: True
    )
    worker._clock = lambda: float(batch.created_at)
    try:
        await worker.run_pass()
        await poll_until_async(lambda: wakes == [session_id], timeout_s=5)
        assert sent == []
        connected.set()
        await poll_until_async(
            lambda: session_wake.wake_starts.get(session_id) is None, timeout_s=5
        )
        app.state.tunnel_registry[runner_id] = object()
        inputs.runner_changed(app, runner_id)
        await inputs.deliver_pending(app, session_id)
        await poll_until_async(lambda: sent == [text], timeout_s=5)
        assert wakes == [session_id]
        assert (
            factory.identities.get_identity(project_id, "orchestrator").active_session_id
            == session_id
        )
        assert not store.get_conversation(session_id).archived
    finally:
        connected.set()
        wake_task = session_wake.wake_starts.get(session_id)
        if wake_task is not None:
            await wake_task
        await inputs.shutdown()


@pytest.mark.parametrize(
    "who",
    ["owner", "team_manager", "team_editor", "personal_manager", "agent", "unreadable_team"],
)
async def test_a_team_projects_managers_start_any_role(
    client_for: Any, db_uri: str, who: str
) -> None:
    """On a verified team's project a Manager in person starts any role as the owner may,
    recorded as its starter; the Lead's start keeps today's answers. Only a non-owner
    Manager's role start reads the team, and never while the role's start lock is held."""
    from omnigent.factory import identity_sessions
    from omnigent.factory.team import FactoryTeam

    client = client_for("factory")
    app = client._transport.app
    project_id, role = await _project_with_identity(client, db_uri, factory_on=True)
    _use_role_form(client, "inprocess")
    key = identity_sessions._identity_lifecycle_key(project_id, role)
    locked: list[bool] = []

    def team_of(_project: Any) -> FactoryTeam | None:
        lifecycle = identity_sessions._identity_lifecycle_locks.get(key)
        locked.append(lifecycle is not None and lifecycle._starts > 0)
        if who == "unreadable_team":
            raise RuntimeError("team directory unavailable")
        return None if who == "personal_manager" else FactoryTeam("team-a", "principal", "host")

    app.state.factory.factory_team = team_of
    if who != "owner":
        _share(db_uri, project_id, LEVEL_EDIT if who == "team_editor" else LEVEL_MANAGE)
    headers = HEADERS if who == "owner" else _from_agent(db_uri, BOB) if who == "agent" else AS_BOB
    started = await _start(client, project_id, role, headers)
    allowed = who in ("owner", "team_manager")
    expected = 200 if allowed else 503 if who == "unreadable_team" else 403
    assert started.status_code == expected, started.text
    identity = app.state.factory.identities.get_identity(project_id, role)
    if allowed:
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["session_id"]
        )
        assert session.labels.get(FACTORY_STARTED_BY_LABEL_KEY) == (
            BOB if who != "owner" else None
        )
    else:
        assert identity.active_session_id is None
    lead = await _start(client, project_id, "orchestrator", headers)
    assert lead.status_code == (403 if who in ("team_editor", "agent") else 200), lead.text
    assert locked == (
        [False] if who in ("team_manager", "personal_manager", "unreadable_team") else []
    )


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize("race", ["replace", "move", "other-stop"])
async def test_owner_and_manager_lead_start_and_stop_races(
    client_for: Any, db_uri: str, form: str, race: str
) -> None:
    # Real routes and a database barrier guard shared creation and stale Stop snapshots.
    from tests._helpers.polling import poll_until_async
    from tests.server.helpers import all_session_ids

    client = client_for("factory")
    app = client._transport.app
    project_id, _role = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project_id, LEVEL_MANAGE)
    _use_role_form(client, form)
    owner, manager = await asyncio.gather(
        _start(client, project_id, "orchestrator"),
        _start(client, project_id, "orchestrator", AS_BOB),
    )
    assert owner.status_code == manager.status_code == 200, (owner.text, manager.text)
    original = owner.json()["session_id"]
    assert original == manager.json()["session_id"]
    store = app.state.factory.conversation_store
    live = [store.get_conversation(session_id) for session_id in all_session_ids(db_uri)]
    assert [session.id for session in live if not session.archived] == [original]
    active = app.state.factory.identities.get_identity(project_id, "orchestrator")
    assert active.active_session_id == original

    stopping: ContextVar[bool] = ContextVar("manager_stop_race", default=False)
    captured, proceed = threading.Event(), threading.Event()
    identity_read = False

    def hold_archive_access(_connection, _cursor, statement, _parameters, *_args):
        nonlocal identity_read
        if not stopping.get() or captured.is_set():
            return
        if "project_identities" in statement:
            identity_read = True
        if identity_read and "session_permissions" in statement:
            captured.set()
            assert proceed.wait(15), "Start did not release the stopped-session snapshot"

    async def stop():
        stopping.set(True)
        return await client.post(
            f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=AS_BOB
        )

    sa.event.listen(sa.Engine, "before_cursor_execute", hold_archive_access)
    task = asyncio.create_task(stop())
    try:
        await poll_until_async(captured.is_set)
        if race == "replace":
            store.update_conversation(original, archived=True)
            started = await _start(client, project_id, "orchestrator")
            assert started.status_code == 200, started.text
            newer = started.json()["session_id"]
            assert newer != original
        elif race == "move":
            store.set_conversation_project(original, None)
        else:
            owner_stop = await client.post(
                f"/v1/projects/{project_id}/identities/orchestrator/session/stop", headers=HEADERS
            )
            assert owner_stop.status_code == 200, owner_stop.text
    finally:
        proceed.set()
        stopped = await task
        sa.event.remove(sa.Engine, "before_cursor_execute", hold_archive_access)
    if race == "move":
        assert stopped.status_code == 409, stopped.text
        assert not store.get_conversation(original).archived
    else:
        assert stopped.status_code == 200 and stopped.json()["session_id"] == original, (
            stopped.text
        )
    if race == "replace":
        assert not store.get_conversation(newer).archived
        assert (
            app.state.factory.identities.get_identity(project_id, "orchestrator").active_session_id
            == newer
        )
    if race == "other-stop":
        assert FACTORY_STOPPED_BY_LABEL_KEY not in store.get_conversation(original).labels
    source = store.get_conversation(original)
    forked = await client.post(f"/v1/sessions/{source.id}/fork", json={}, headers=HEADERS)
    assert forked.status_code == 201, forked.text
    fork = store.get_conversation(forked.json()["id"])
    assert FACTORY_STARTED_BY_LABEL_KEY not in fork.labels
    assert FACTORY_STOPPED_BY_LABEL_KEY not in fork.labels


@pytest.mark.parametrize(
    "phase", ["transit", "adopt-inprocess", "adopt-http", "legacy", "legacy-after-probe"]
)
async def test_manager_start_preserves_actor_authority_across_the_plane(
    client_for: Any, db_uri: str, phase: str
) -> None:
    # A fresh receiver context guards loss of the initiating Manager's revoked generation.
    from contextvars import Context

    from omnigent.db.account_authority import account_authority_scope
    from omnigent.db.db_models import SqlUser
    from omnigent.db.query_context import current_query_name
    from omnigent.db.utils import get_or_create_engine
    from omnigent.factory.access import FactoryAuthority, FactoryCaller
    from omnigent.factory.identity_sessions import start_identity_session

    client = client_for("factory")
    app = client._transport.app
    project_id, role = await _project_with_identity(client, db_uri, factory_on=True)
    _share(db_uri, project_id, LEVEL_MANAGE)
    SqlAlchemyPermissionStore(db_uri).ensure_user(BOB)
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.update(SqlUser).where(SqlUser.id == BOB).values(account_generation="manager-before")
        )
    internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))

    if phase.startswith("legacy"):
        calls: list[tuple[str, str]] = []

        class LegacyReceiver(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request):
                calls.append((request.method, request.url.path))
                if request.url.path != "/internal/v1/role-sessions":
                    if phase == "legacy-after-probe" and request.method == "OPTIONS":
                        return await httpx.ASGITransport(app=internal).handle_async_request(
                            request
                        )
                    return httpx.Response(
                        404,
                        json={"code": "not_found", "message": "Plane route not found"},
                        headers={"X-Omnigent-Plane-Api": PLANE_API_VERSION},
                    )
                # Model the old receiver's extra="ignore" wire contract.
                fields = json.loads(request.content)
                fields.pop("starter_authority", None)
                fields.pop("started_by", None)
                legacy_request = httpx.Request(
                    request.method,
                    request.url,
                    headers={k: v for k, v in request.headers.items() if k != "content-length"},
                    json=fields,
                )
                return await asyncio.create_task(
                    httpx.ASGITransport(app=internal).handle_async_request(legacy_request),
                    context=Context(),
                )

        async with HttpRoleSessions(
            token="role-test-token", transport=LegacyReceiver()
        ) as transport:
            app.state.role_sessions = transport
            project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
            request = Request({"type": "http", "app": app, "headers": []})
            with (
                account_authority_scope(BOB, "manager-before"),
                pytest.raises(OmnigentError) as refused,
            ):
                await start_identity_session(
                    request,
                    app.state.factory,
                    FactoryCaller(BOB, project, LEVEL_MANAGE),
                    "orchestrator",
                )
            assert refused.value.code == ErrorCode.INVALID_INPUT
            assert (
                app.state.factory.conversation_store.list_conversations(
                    limit=10, include_archived=True
                ).data
                == []
            )
            assert (
                app.state.factory.identities.get_identity(
                    project_id, "orchestrator"
                ).active_session_id
                is None
            )
            delegated_path = "/internal/v1/role-sessions/delegated"
            assert calls == [("OPTIONS", delegated_path)] + (
                [("POST", delegated_path)] if phase == "legacy-after-probe" else []
            )
            manager_calls = list(calls)
            with account_authority_scope(ALICE, None):
                owner = await start_identity_session(
                    request,
                    app.state.factory,
                    FactoryCaller(ALICE, project, LEVEL_OWNER),
                    "orchestrator",
                )
            assert calls == [*manager_calls, ("POST", "/internal/v1/role-sessions")]
            session = app.state.factory.conversation_store.get_conversation(owner["session_id"])
            assert session is not None and FACTORY_STARTED_BY_LABEL_KEY not in session.labels
            _share(db_uri, project_id, LEVEL_EDIT)
            source_headers = _agent_in(db_uri, project_id)
            with account_authority_scope(ALICE, None):
                routed = await start_identity_session(
                    request,
                    app.state.factory,
                    FactoryCaller(
                        BOB,
                        project,
                        LEVEL_OWNER,
                        source_session_id=source_headers[ORCHESTRATION_SOURCE_HEADER],
                        authority=FactoryAuthority(ALICE),
                    ),
                    role,
                )
            assert calls == [
                *manager_calls,
                ("POST", "/internal/v1/role-sessions"),
                ("POST", "/internal/v1/role-sessions"),
            ]
            session = app.state.factory.conversation_store.get_conversation(routed["session_id"])
            assert session is not None and FACTORY_STARTED_BY_LABEL_KEY not in session.labels
        return

    class RevokeInTransit(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            with engine.begin() as connection:
                connection.execute(
                    sa.update(SqlUser)
                    .where(SqlUser.id == BOB)
                    .values(account_generation="manager-after")
                )
            return await asyncio.create_task(
                httpx.ASGITransport(app=internal).handle_async_request(request), context=Context()
            )

    if phase == "transit":
        app.state.role_sessions = HttpRoleSessions(
            token="role-test-token", transport=RevokeInTransit()
        )
    else:
        _use_role_form(client, phase.removeprefix("adopt-"))
    rotated = False

    def revoke_before_adoption(_session, transaction):
        nonlocal rotated
        if (
            not rotated
            and transaction.parent is None
            and (current_query_name() or "").endswith(".set_project_identity_session")
        ):
            rotated = True
            with engine.begin() as connection:
                connection.execute(
                    sa.update(SqlUser)
                    .where(SqlUser.id == BOB)
                    .values(account_generation="manager-after")
                )

    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    request = Request({"type": "http", "app": app, "headers": []})
    if phase != "transit":
        sa.event.listen(sa.orm.Session, "after_transaction_create", revoke_before_adoption)
    try:
        with (
            account_authority_scope(BOB, "manager-before"),
            pytest.raises(OmnigentError) as refused,
        ):
            await start_identity_session(
                request,
                app.state.factory,
                FactoryCaller(BOB, project, LEVEL_MANAGE),
                "orchestrator",
            )
    finally:
        if phase != "transit":
            sa.event.remove(sa.orm.Session, "after_transaction_create", revoke_before_adoption)
    assert refused.value.code == ErrorCode.CONFLICT
    assert (
        app.state.factory.identities.get_identity(project_id, "orchestrator").active_session_id
        is None
    )
    if phase != "transit":
        assert rotated, str(refused.value)
        [candidate] = app.state.factory.conversation_store.list_conversations(
            limit=10, include_archived=True
        ).data
        assert candidate.archived is (phase == "adopt-inprocess")


async def test_the_lead_starts_without_a_bypass_mode_or_launch_args_and_overrides_cant_add_them(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    # Project launch flags are refused even when identity overrides omit them.
    created = await client.post(
        "/v1/projects",
        json={
            "name": "Board",
            "config": {
                "agent_id": NATIVE_AGENT_ID,
                "permission_mode": "bypassPermissions",
                "terminal_launch_args": ["--dangerously-skip-permissions"],
            },
        },
        headers=HEADERS,
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    lead_url = f"/v1/projects/{project_id}/identities/orchestrator"
    for mode in sorted(APPROVAL_SKIPPING_PERMISSION_MODES):
        refused = await client.patch(
            lead_url, json={"session_overrides": {"permission_mode": mode}}, headers=HEADERS
        )
        assert refused.status_code == 400, (mode, refused.text)
    # Invalid launch flags are rejected before changing the saved identity.
    stored = await client.patch(
        lead_url,
        json={"session_overrides": {"terminal_launch_args": ["--dangerously-skip-permissions"]}},
        headers=HEADERS,
    )
    assert stored.status_code == 400, stored.text
    assert (await _start(client, project_id, "orchestrator")).status_code == 400
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    lead = identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.active_session_id is None
    assert lead.session_overrides == {}

    cleared = await client.patch(lead_url, json={"session_overrides": {}}, headers=HEADERS)
    assert cleared.status_code == 200, cleared.text
    assert (await _start(client, project_id, "orchestrator")).status_code == 400
    # A stale project mode without a selected harness cannot block Start.
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=ALICE,
        config={"agent_id": NATIVE_AGENT_ID, "permission_mode": "read-only"},
    )
    started = await _start(client, project_id, str(uuid.UUID(LEAD_IDENTITY_UUID)))
    assert started.status_code == 200, started.text
    assert started.json()["identity_id"] == "orchestrator"
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.get_conversation(started.json()["session_id"])
    assert session is not None and (session.agent_id, session.title) == (NATIVE_AGENT_ID, "Lead")
    assert session.labels[PROJECT_IDENTITY_LABEL_KEY] == LEAD_IDENTITY_UUID
    assert session.labels[AUTO_COMPACT_WINDOW_LABEL_KEY] == "250000"
    assert session.terminal_launch_args == ["--permission-mode", "auto"]
    # Initial provenance records the validated launch, not a live pane observation.
    from omnigent.factory.role_launch import ROLE_PERMISSION_MODE_LABEL_KEY

    assert session.labels[ROLE_PERMISSION_MODE_LABEL_KEY] == "auto"
    assert "omnigent.claude_native.permission_mode" not in session.labels
    # Team reports the mode the fresh start launched in, with nothing saved.
    view = await client.get(lead_url, headers=HEADERS)
    assert view.status_code == 200, view.text
    assert (view.json()["saved_permission_mode"], view.json()["effective_permission_mode"]) == (
        None,
        "auto",
    )

    # A mode that keeps approval applies, as its harness's own args.
    conversations.update_conversation(session.id, archived=True)
    planned = await client.patch(
        lead_url, json={"session_overrides": {"permission_mode": "plan"}}, headers=HEADERS
    )
    assert planned.status_code == 200, planned.text
    replanned = await _start(client, project_id, "orchestrator")
    assert replanned.status_code == 200, replanned.text
    session = conversations.get_conversation(replanned.json()["session_id"])
    assert session is not None and session.terminal_launch_args == ["--permission-mode", "plan"]


async def test_the_server_create_for_a_person_refuses_a_runners_request(client_for: Any) -> None:
    client = client_for("factory")
    app = client._transport.app
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [(RUNNER_TUNNEL_TOKEN_HEADER.lower().encode(), b"runner-token")],
            "app": app,
        }
    )
    body = ProjectSessionCreateRequest(project_id="0" * 32, title="Anything")
    with pytest.raises(OmnigentError) as refused:
        await app.state.session_create(request, ALICE, body)
    assert refused.value.code == ErrorCode.FORBIDDEN


def _agent_in(
    db_uri: str,
    project_id: str | None,
    *,
    placed: bool = False,
    host_id: str | None = None,
    agent_id: str = IDENTITY_AGENT_ID,
    launch_args: list[str] | None = None,
    parent_session_id: str | None = None,
    sub_agent_name: str | None = None,
) -> dict[str, str]:
    """Headers of a verified request from Alice's agent session filed in *project_id*.

    *placed* or *host_id* gives it a host and workspace, as an agent's session create
    needs; *launch_args* sets the mode it runs in.
    """
    conversations = SqlAlchemyConversationStore(db_uri)
    if placed and host_id is None:
        host_id = uuid.uuid4().hex
    session = conversations.create_conversation(
        title="Alice's agent",
        agent_id=agent_id,
        project_id=project_id,
        host_id=host_id,
        workspace="/work/agent" if host_id else None,
        terminal_launch_args=launch_args,
        parent_conversation_id=parent_session_id,
        sub_agent_name=sub_agent_name,
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, session.id, LEVEL_OWNER)
    token = f"runner-{uuid.uuid4().hex}"
    conversations.set_runner_id(session.id, token_bound_runner_id(token))
    return {**HEADERS, ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: token}


def _message(text: str) -> dict[str, Any]:
    return {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
    }


async def test_the_owners_agents_in_the_project_start_identities_but_never_the_lead(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    agent = _agent_in(db_uri, project_id)
    started = await _start(client, project_id, identity_id, agent)
    assert started.status_code == 200 and started.json()["created"] is True, started.text
    # Another agent asking gets the live session.
    resumed = await _start(client, project_id, identity_id, _agent_in(db_uri, project_id))
    assert resumed.json() == {**started.json(), "created": False}

    spoofed = {**HEADERS, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    for headers in (agent, _token_only(ALICE), spoofed):
        lead = await _start(client, project_id, "orchestrator", headers)
        assert lead.status_code == 403, lead.text
    for headers in (_from_agent(db_uri, ALICE), _token_only(ALICE), spoofed):
        refused = await _start(client, project_id, identity_id, headers)
        assert refused.status_code == 403, refused.text
    # A Manager's agents act as that Manager, so they aren't the owner's.
    _share(db_uri, project_id, LEVEL_MANAGE)
    for headers in (AS_BOB, _from_agent(db_uri, BOB)):
        refused = await _start(client, project_id, identity_id, headers)
        assert refused.status_code == 403 and "owner" in refused.text, refused.text
    side_chat = _agent_in(db_uri, project_id)
    SqlAlchemyConversationStore(db_uri).set_labels(
        side_chat[ORCHESTRATION_SOURCE_HEADER],
        {SIDE_CHAT_SOURCE_LABEL_KEY: started.json()["session_id"]},
    )
    refused = await _start(client, project_id, identity_id, side_chat)
    assert refused.status_code == 403 and "role's own session" in refused.text, refused.text
    created = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "Delegate"}, headers=side_chat
    )
    assert created.status_code == 403 and "role's own session" in created.text, created.text
    conversations = SqlAlchemyConversationStore(db_uri)
    descendant = _agent_in(
        db_uri, project_id, parent_session_id=side_chat[ORCHESTRATION_SOURCE_HEADER]
    )
    conversations.update_conversation(started.json()["session_id"], archived=True)
    successor = await _start(client, project_id, identity_id)
    assert successor.status_code == 200 and successor.json()["created"], successor.text
    assert successor.json()["session_id"] != started.json()["session_id"]
    for headers in (side_chat, descendant):
        refused = await _start(client, project_id, identity_id, headers)
        assert refused.status_code == 403 and "role's own session" in refused.text, refused.text
        created = await client.post(
            f"/v1/projects/{project_id}/identities", json={"name": "Delegate"}, headers=headers
        )
        assert created.status_code == 403, created.text
    conversations.set_labels(
        side_chat[ORCHESTRATION_SOURCE_HEADER], {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}
    )
    await conversations.delete_conversation(started.json()["session_id"])
    assert conversations.get_conversation(started.json()["session_id"]) is None
    for headers in (side_chat, descendant):
        refused = await _start(client, project_id, identity_id, headers)
        assert refused.status_code == 403, refused.text
    retire = f"/v1/projects/{project_id}/identities/{identity_id}/retire"
    assert (await client.post(retire, json={"reason": "Done"}, headers=HEADERS)).status_code == 200
    assert (await _start(client, project_id, identity_id, agent)).status_code == 400


async def test_session_create_holds_identity_starts_to_the_same_rules(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    def start_as(identity: str, headers: dict[str, str], **extra: Any) -> Any:
        body = {"project_id": project_id, "project_identity_id": identity, **extra}
        return client.post("/v1/sessions", json=body, headers=headers)

    placed = _agent_in(db_uri, project_id, placed=True)
    elsewhere = _agent_in(db_uri, uuid.uuid4().hex, placed=True)
    spoofed = {**HEADERS, ORCHESTRATION_SOURCE_HEADER: placed[ORCHESTRATION_SOURCE_HEADER]}
    route = f"POST /v1/projects/{project_id}/identities/{identity_id}/session"
    # An agent starts an identity only through its start route, with or without placement.
    for headers, extra in (
        (placed, {}),
        (placed, {"workspace": "/work/agent"}),
        (placed, {"host_id": uuid.uuid4().hex, "workspace": "/work/agent"}),
        (placed, {"title": "Review", "model_override": "m1"}),
        (placed, {"agent_id": NATIVE_AGENT_ID}),
    ):
        refused = await start_as(identity_id, headers, **extra)
        assert refused.status_code == 403, (extra, refused.text)
        assert route in refused.text, refused.text
    # Scope is checked first, before an out-of-project caller learns the role's start route.
    for headers, reason in (
        (elsewhere, "Agent-created sessions stay in their source project"),
        (_token_only(ALICE), "A single verified project is required"),
    ):
        refused = await start_as(identity_id, headers)
        assert refused.status_code == 403 and reason in refused.text, refused.text
        assert route not in refused.text
    for identity, headers in (("orchestrator", placed), (identity_id, spoofed)):
        assert (await start_as(identity, headers)).status_code == 403
    # Even while the identity works, so the agent never learns its session this way.
    live = (await _start(client, project_id, identity_id)).json()["session_id"]
    busy = await start_as(identity_id, placed)
    assert busy.status_code == 403 and live not in busy.text, busy.text

    # The owner's create sees only the projects the owner owns, so a Manager's is refused.
    SqlAlchemyConversationStore(db_uri).update_conversation(live, archived=True)
    _share(db_uri, project_id, LEVEL_MANAGE)
    as_bob = await start_as(identity_id, AS_BOB)
    assert as_bob.status_code == 404, as_bob.text
    owned = await start_as(identity_id, HEADERS)
    assert owned.status_code == 201, owned.text


async def test_a_closed_session_is_replaced_like_an_archived_one(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    first = (await _start(client, project_id, identity_id)).json()["session_id"]
    SqlAlchemyConversationStore(db_uri).set_labels(first, {"omnigent.closed": "true"})
    replaced = (await _start(client, project_id, identity_id)).json()
    assert replaced["created"] is True and replaced["session_id"] != first
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == replaced["session_id"]


async def test_an_agent_spec_that_skips_approval_never_starts_an_identity_session(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    # The Lead inherits the project's agent, here one whose spec skips approval.
    patched = await client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"agent_id": BYPASS_AGENT_ID, "workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert patched.status_code == 200, patched.text
    as_lead = {"project_id": project_id, "project_identity_id": "orchestrator"}
    for refused in (
        await _start(client, project_id, "orchestrator"),
        await client.post("/v1/sessions", json=as_lead, headers=HEADERS),
    ):
        assert refused.status_code == 400 and "skipping approval" in refused.text, refused.text
    lead = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.active_session_id is None

    # So is an identity's own agent, whichever way the spec says it.
    as_identity = {"project_id": project_id, "project_identity_id": identity_id}
    for agent_id in (YOLO_AGENT_ID, SDK_BYPASS_AGENT_ID):
        SqlAlchemyProjectIdentityStore(db_uri).update_identity(
            project_id, identity_id, actor_user_id=ALICE, agent_id=agent_id
        )
        for refused in (
            await _start(client, project_id, identity_id),
            await client.post("/v1/sessions", json=as_identity, headers=HEADERS),
        ):
            assert refused.status_code == 400, (agent_id, refused.text)
            assert "skipping approval" in refused.text
    # An agent whose spec can't be read is refused too.
    unreadable = uuid.uuid4().hex
    SqlAlchemyAgentStore(db_uri).create(unreadable, "unreadable", f"{unreadable}/missing")
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id, identity_id, actor_user_id=ALICE, agent_id=unreadable
    )
    refused = await _start(client, project_id, identity_id)
    assert refused.status_code == 400 and "Couldn't read" in refused.text, refused.text
    # The owner may still name an agent of their own for the session.
    explicit = {**as_identity, "agent_id": NATIVE_AGENT_ID}
    assert (await client.post("/v1/sessions", json=explicit, headers=HEADERS)).status_code == 201


def _application_statement_count(statements: list[str]) -> int:
    return sum(not sql.startswith(("PRAGMA", "BEGIN")) for sql in statements)


@pytest.mark.parametrize("parent", PARENT_AGENT_IDS, ids=["native-parent", "sdk-parent"])
async def test_no_sub_agent_that_skips_approval_runs_as_an_identity(
    client_for: Any, db_uri: str, parent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=parent,
        session_overrides={"workspace": "/work/reviewer"},
    )
    agent = _agent_in(db_uri, project_id, placed=True)

    def start_as(sub_agent: str, headers: dict[str, str], **extra: Any) -> Any:
        body = {"project_id": project_id, "project_identity_id": identity_id, **extra}
        return client.post(
            "/v1/sessions", json={**body, "sub_agent_name": sub_agent}, headers=headers
        )

    for sub_agent in ("sneaky", "sdkbypass"):
        # Neither the owner in person nor its launch args make a sub-agent's spec theirs.
        for extra in ({}, {"terminal_launch_args": ["--verbose"]}):
            refused = await start_as(sub_agent, HEADERS, **extra)
            assert refused.status_code == 400, (sub_agent, extra, refused.text)
            if extra:
                assert "launch args" in refused.text
            else:
                assert f"sub-agent {sub_agent!r}" in refused.text
                assert "skipping approval" in refused.text
    # An agent can't start one through session create at all.
    for sub_agent in SUB_AGENTS:
        chosen = await start_as(sub_agent, agent)
        assert chosen.status_code == 403 and "/session" in chosen.text, chosen.text
    identity = identities.get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None
    # The owner in person may run one that keeps approval.
    careful = await start_as("careful", HEADERS)
    assert careful.status_code == 201, careful.text

    from omnigent.factory.role_launch import role_relaunch_args

    role_session = careful.json()
    conversations = SqlAlchemyConversationStore(db_uri)
    creator_headers = _agent_in(
        db_uri, project_id, host_id=_online_host(client._transport.app, monkeypatch)
    )
    conversations.set_labels(
        creator_headers[ORCHESTRATION_SOURCE_HEADER], {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}
    )
    before = {row.id for row in conversations.list_conversations(limit=100).data}
    for fields, headers in (
        ({"parent_session_id": role_session["id"]}, HEADERS),
        ({}, creator_headers),
    ):
        refused = await client.post(
            "/v1/sessions",
            json={
                "agent_id": IDENTITY_AGENT_ID,
                "terminal_launch_args": ["--verbose"],
                **fields,
            },
            headers=headers,
        )
        assert refused.status_code == 400 and "launch args" in refused.text, refused.text
    assert {row.id for row in conversations.list_conversations(limit=100).data} == before
    if parent == NATIVE_PARENT_AGENT_ID:
        from omnigent.server.routes._sessions import orchestration

        snapshot = orchestration._get_session_snapshot
        creation_agent_reads = []

        async def capture_creation_agent_reads(*args: Any, **kwargs: Any) -> Any:
            # Count creation before response enrichment reads the agent again.
            creation_agent_reads.append(sum("FROM agents" in sql for sql in statements))
            return await snapshot(*args, **kwargs)

        monkeypatch.setattr(orchestration, "_get_session_snapshot", capture_creation_agent_reads)
        ordinary = _agent_in(db_uri, project_id, agent_id=parent)
        named = _agent_in(db_uri, project_id, agent_id=parent, sub_agent_name="default_native")
        read_only = PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"]
        manual = PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]
        automatic = PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
        for features, name, expected, expected_count, source in (
            ("factory", "read_only", read_only, 32, ordinary),
            ("", "read_only", read_only, 32, ordinary),
            ("", "default_native", ["--dangerously-bypass-approvals-and-sandbox"], 32, ordinary),
            ("factory", "default_native", manual, 34, ordinary),
            ("factory", "default_native", automatic, 34, named),
        ):
            client._transport.app.state.feature_flags = resolve_feature_flags(
                {"OMNIGENT_FEATURES": features}
            )
            with recorded_statements(db_uri, own_work_only=True) as statements:
                worker = await client.post(
                    "/v1/sessions",
                    json={
                        "agent_id": parent,
                        "parent_session_id": source[ORCHESTRATION_SOURCE_HEADER],
                        "sub_agent_name": name,
                    },
                    headers=HEADERS,
                )
            assert worker.status_code == 201, worker.text
            saved = conversations.get_conversation(worker.json()["id"])
            assert saved is not None
            assert saved.terminal_launch_args == expected
            assert _application_statement_count(statements) == expected_count
            if source is named:
                assert creation_agent_reads[-1] == 1

    # The SDK role's explicit default is absent from native labels and launch args.
    native_child = await client.post(
        "/v1/sessions",
        json={"agent_id": NATIVE_AGENT_ID, "parent_session_id": role_session["id"]},
        headers=HEADERS,
    )
    assert native_child.status_code == 201, native_child.text
    native = conversations.get_conversation(native_child.json()["id"])
    assert native is not None
    assert native.terminal_launch_args == PERMISSION_LAUNCH_ARGS["claude-native"]["default"]

    for sub_agent in ("sneaky", "sdkbypass", "default_native"):
        child = await client.post(
            "/v1/sessions",
            json={
                "agent_id": parent,
                "parent_session_id": role_session["id"],
                "sub_agent_name": sub_agent,
            },
            headers=HEADERS,
        )
        if sub_agent != "default_native":
            assert child.status_code == 400 and "skipping approval" in child.text, child.text
            continue
        assert child.status_code == 201, child.text
        session = SqlAlchemyConversationStore(db_uri).get_conversation(child.json()["id"])
        assert session is not None
        assert session.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        assert PROJECT_IDENTITY_LABEL_KEY not in session.labels
        assert (
            session.terminal_launch_args
            == PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]
        )
        assert (
            role_relaunch_args("codex-native", session.labels, session.terminal_launch_args)
            == session.terminal_launch_args
        )
        refused = await client.patch(
            f"/v1/sessions/{session.id}",
            json={"permission_mode": "bypassPermissions"},
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        grandchild = await client.post(
            "/v1/sessions",
            json={
                "agent_id": parent,
                "parent_session_id": session.id,
                "sub_agent_name": "default_native",
            },
            headers=HEADERS,
        )
        assert grandchild.status_code == 201, grandchild.text
        descendant = SqlAlchemyConversationStore(db_uri).get_conversation(grandchild.json()["id"])
        assert descendant is not None
        assert descendant.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        # The unfiled descendant uses the Codex role default independently of Factory.
        assert (
            descendant.terminal_launch_args
            == PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
        )


async def test_a_sub_agent_the_spec_doesnt_declare_is_refused(
    client_for: Any, db_uri: str
) -> None:
    """Session create answers 404 for it first; the rule fails closed on its own too."""
    from omnigent.factory.agent_rules import require_agent_keeps_approval

    factory = client_for("factory")._transport.app.state.factory
    parent = SqlAlchemyAgentStore(db_uri).get(SDK_PARENT_AGENT_ID)
    assert parent is not None
    require_agent_keeps_approval(factory, parent, "Reviewer", sub_agent_name="careful")
    with pytest.raises(OmnigentError, match="Couldn't find the sub-agent 'missing'"):
        require_agent_keeps_approval(factory, parent, "Reviewer", sub_agent_name="missing")


async def test_session_create_never_replaces_an_identitys_live_session(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    live = (await _start(client, project_id, identity_id)).json()["session_id"]
    made: list[str] = []
    create = SqlAlchemyConversationStore.create_conversation

    def recorded(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        conversation = create(self, *args, **kwargs)
        made.append(conversation.id)
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", recorded)
    # The owner in person is pointed at it too, like an agent.
    as_identity = {"project_id": project_id, "project_identity_id": identity_id}
    busy = await client.post("/v1/sessions", json=as_identity, headers=HEADERS)
    assert busy.status_code == 409 and live in busy.text, busy.text
    assert made == []
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id == live
    session = SqlAlchemyConversationStore(db_uri).get_conversation(live)
    assert session is not None and not session.archived
    # The start route resumes it.
    resumed = (await _start(client, project_id, identity_id)).json()
    assert (resumed["session_id"], resumed["created"]) == (live, False)


@pytest.mark.parametrize(
    "delete_fails,race_kind",
    [
        (False, "history"),
        (True, "history"),
        (False, "input"),
        (False, "input-after-connect"),
        (False, "winner-failure"),
        (False, "identity"),
        (False, "identity-success"),
        (False, "abandoned"),
        (False, "slow-winner"),
        (False, "archived-winner"),
        (False, "archived-finalized"),
        (False, "identity-deleted"),
    ],
    ids=[
        "deleted",
        "archived",
        "durable-input",
        "durable-input-after-pass",
        "winner-failure",
        "identity-result",
        "identity-committed",
        "abandoned",
        "slow-winner",
        "archived-winner",
        "archived-finalized",
        "identity-deleted",
    ],
)
async def test_two_servers_racing_to_start_an_identity_keep_one_session(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    delete_fails: bool,
    race_kind: str,
) -> None:
    first, second = client_for("factory"), client_for("factory")
    project_id, identity_id = await _project_with_identity(first, db_uri, factory_on=True)
    if race_kind in {"identity", "identity-success"}:
        # A role start waits for a public winner to commit or roll back.
        from omnigent.db.query_context import current_query_name

        prepared, create_allowed = threading.Event(), threading.Event()
        granting, fail_grant, redirecting = threading.Event(), threading.Event(), threading.Event()
        grant_held = False
        wait_ready = FactoryRuntime.wait_identity_session_ready

        async def observe_redirect(self, session_id):
            redirecting.set()
            return await wait_ready(self, session_id)

        def hold_snapshot(_session):
            if (current_query_name() or "").endswith(".prepare_project_identity_session"):
                prepared.set()
                assert create_allowed.wait(10)

        def hold_grant(_session, transaction):
            nonlocal grant_held
            if (
                (current_query_name() or "").endswith(".grant_permission")
                and not grant_held
                and transaction.parent is None
            ):
                grant_held = True
                granting.set()
                assert fail_grant.wait(10)
                if race_kind == "identity":
                    raise OmnigentError("Owner grant failed", code=ErrorCode.CONFLICT)

        monkeypatch.setattr(FactoryRuntime, "wait_identity_session_ready", observe_redirect)
        sa.event.listen(sa.orm.Session, "after_commit", hold_snapshot)
        sa.event.listen(sa.orm.Session, "after_transaction_create", hold_grant)
        observer = observe_activity()
        role = asyncio.create_task(_start(second, project_id, identity_id))
        public = watching = None
        try:
            assert await asyncio.to_thread(prepared.wait, 10)
            public = asyncio.create_task(
                first.post(
                    "/v1/sessions",
                    headers=HEADERS,
                    json={
                        "project_id": project_id,
                        "project_identity_id": identity_id,
                        "title": "race-winner",
                    },
                )
            )
            assert await asyncio.to_thread(granting.wait, 10)
            create_allowed.set()
            watching = asyncio.create_task(asyncio.to_thread(redirecting.wait, 10))
            await asyncio.wait({role, watching}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
            assert not role.done()
            fail_grant.set()
            responses = await asyncio.gather(public, role)
            expected = [409, 409] if race_kind == "identity" else [201, 200]
            assert [response.status_code for response in responses] == expected, [
                r.text for r in responses
            ]
            # The role start logs the session it stored, with no error, though it lost the
            # race: it archived that session and then returned the winner or failed.
            [started] = [r for r in observer.named("session.created") if r.request is None]
            assert started.error is None and "joined" not in started.attributes
            stored = SqlAlchemyConversationStore(db_uri).get_conversation(started.session_id)
            assert stored is not None and stored.archived
            assert stored.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
            if race_kind == "identity-success":
                winner = responses[0].json()["id"]
                assert responses[1].json()["session_id"] == winner
                assert responses[1].json()["created"] is False
                rows = (
                    SqlAlchemyConversationStore(db_uri)
                    .list_conversations(limit=10, include_archived=True)
                    .data
                )
                [loser] = [row for row in rows if row.id != winner]
                assert loser.id == started.session_id
                assert loser.archived and loser.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
                assert not next(row for row in rows if row.id == winner).archived
        finally:
            create_allowed.set()
            fail_grant.set()
            redirecting.set()
            await asyncio.gather(
                *(task for task in (role, public, watching) if task is not None),
                return_exceptions=True,
            )
            sa.event.remove(sa.orm.Session, "after_commit", hold_snapshot)
            sa.event.remove(sa.orm.Session, "after_transaction_create", hold_grant)
        return
    if race_kind == "identity-deleted":
        from unittest.mock import AsyncMock, Mock

        from omnigent.server.routes import sessions
        from omnigent.server.routes._sessions import orchestration

        conversations = SqlAlchemyConversationStore(db_uri)
        identities = SqlAlchemyProjectIdentityStore(db_uri)
        made: list[str] = []
        bind = SqlAlchemyProjectIdentityStore.set_active_session

        def delete_before_bind(self, project_id, identity_id, session_id, **kwargs):
            made.append(session_id)
            assert identities.delete_identity(project_id, identity_id, actor_user_id=ALICE)
            return bind(self, project_id, identity_id, session_id, **kwargs)

        monkeypatch.setattr(
            SqlAlchemyProjectIdentityStore, "set_active_session", delete_before_bind
        )
        finish = Mock(side_effect=AssertionError("unbound session finalized"))
        grant = Mock(side_effect=AssertionError("unbound session granted"))
        dispatch = AsyncMock(side_effect=AssertionError("unbound input dispatched"))
        launch = AsyncMock(side_effect=AssertionError("unbound session launched"))
        monkeypatch.setattr(FactoryRuntime, "finish_identity_session_start", finish)
        monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", grant)
        monkeypatch.setattr(orchestration, "_dispatch_session_event_to_runner", dispatch)
        monkeypatch.setattr(sessions.routes_core, "_run_managed_launch", launch)
        response = await first.post(
            "/v1/sessions",
            json={
                "project_id": project_id,
                "project_identity_id": identity_id,
                "host_type": "managed",
                "workspace": None,
                "initial_items": [_message("Do not dispatch an unbound start")],
            },
            headers=HEADERS,
        )
        assert response.status_code == 409, response.text
        assert "Identity changed" in response.text
        assert len(made) == 1
        assert conversations.get_conversation(made[0]) is None
        assert conversations.list_items(made[0]).data == []
        assert SqlAlchemyPermissionStore(db_uri).list_for_session(made[0])[0] == []
        for operation in (finish, grant, dispatch, launch):
            operation.assert_not_called()
        return
    if race_kind in {"abandoned", "slow-winner", "archived-winner", "archived-finalized"}:
        from omnigent.factory import runtime as runtime_module

        conversations = SqlAlchemyConversationStore(db_uri)
        identities = SqlAlchemyProjectIdentityStore(db_uri)
        original = None
        release = threading.Event()
        if race_kind in {"slow-winner", "archived-winner"}:
            waiting = threading.Event()
            grant = SqlAlchemyPermissionStore.grant

            def pause_creator(self, user_id, session_id, *args, **kwargs):
                candidate = conversations.get_conversation(session_id)
                if candidate is not None and candidate.title == "Interrupted role":
                    waiting.set()
                    assert release.wait(10)
                return grant(self, user_id, session_id, *args, **kwargs)

            monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", pause_creator)
            original = asyncio.create_task(
                first.post(
                    "/v1/sessions",
                    json={
                        "project_id": project_id,
                        "project_identity_id": identity_id,
                        "title": "Interrupted role",
                    },
                    headers=HEADERS,
                )
            )
            assert await asyncio.to_thread(waiting.wait, 10)
            abandoned = conversations.get_conversation(
                identities.get_identity(project_id, identity_id).active_session_id
            )
        else:
            abandoned = conversations.create_conversation(
                agent_id=PROJECT_AGENT_ID,
                project_id=project_id,
                labels={
                    PROJECT_IDENTITY_LABEL_KEY: identity_id,
                    PROJECT_IDENTITY_PENDING_LABEL_KEY: "1",
                },
            )
            assert identities.set_active_session(project_id, identity_id, abandoned.id)
        assert abandoned is not None
        if race_kind in {"archived-winner", "archived-finalized"}:
            conversations.update_conversation(abandoned.id, archived=True)
        else:
            monkeypatch.setattr(
                runtime_module,
                "now_epoch",
                lambda: abandoned.created_at + runtime_module.IDENTITY_START_TIMEOUT_SECONDS + 1,
            )
        if race_kind == "archived-finalized":
            replace = SqlAlchemyConversationStore.replace_label_if

            def finish_before_invalidation(self, session_id, key, *, expected, value):
                if session_id == abandoned.id and value == "abandoned":
                    assert replace(self, session_id, key, expected="1", value=None)
                return replace(self, session_id, key, expected=expected, value=value)

            monkeypatch.setattr(
                SqlAlchemyConversationStore, "replace_label_if", finish_before_invalidation
            )
            refused = await _start(second, project_id, identity_id)
            assert refused.status_code == 409, refused.text
            current = identities.get_identity(project_id, identity_id)
            assert current.active_session_id == abandoned.id
            assert (
                PROJECT_IDENTITY_PENDING_LABEL_KEY
                not in conversations.get_conversation(abandoned.id).labels
            )
            return
        # A fresh server recovers a persisted post-binding checkpoint without the creator.
        recovered = await second.post(
            "/v1/sessions",
            json={
                "project_id": project_id,
                "project_identity_id": identity_id,
                "initial_items": [_message("Retry after interrupted creation")],
            },
            headers=HEADERS,
        )
        release.set()
        if original is not None:
            assert (await original).status_code == 409
        assert recovered.status_code == 201, recovered.text
        current = identities.get_identity(project_id, identity_id)
        assert current.active_session_id == recovered.json()["id"] != abandoned.id
        retired = conversations.get_conversation(abandoned.id)
        assert retired is None if original is not None else retired.archived
        with pytest.raises(OmnigentError, match="expired"):
            first._transport.app.state.factory.finish_identity_session_start(abandoned.id)
        [item] = conversations.list_items(current.active_session_id).data
        assert item.data.content == [
            {"type": "input_text", "text": "Retry after interrupted creation"}
        ]
        resumed = await _start(first, project_id, identity_id, HEADERS)
        assert resumed.json()["session_id"] == current.active_session_id
        assert resumed.json()["created"] is False
        return
    # Both servers read the identity before either binds a session.
    barrier = threading.Barrier(2, timeout=10)
    read = FactoryRuntime.identity_session_fields

    def read_together(self: FactoryRuntime, *args: Any, **kwargs: Any) -> Any:
        start = read(self, *args, **kwargs)
        barrier.wait()
        return start

    monkeypatch.setattr(FactoryRuntime, "identity_session_fields", read_together)
    bound = threading.Event()
    bind = SqlAlchemyProjectIdentityStore.set_active_session

    def bind_winner_first(self, project_id, identity_id, session_id, **kwargs):
        session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
        assert session is not None
        if session.title != "race-winner":
            assert bound.wait(10)
        result = bind(self, project_id, identity_id, session_id, **kwargs)
        if session.title == "race-winner":
            bound.set()
        return result

    monkeypatch.setattr(SqlAlchemyProjectIdentityStore, "set_active_session", bind_winner_first)
    if race_kind == "winner-failure":
        redirecting = threading.Event()
        wait_ready = FactoryRuntime.wait_identity_session_ready
        grant = SqlAlchemyPermissionStore.grant

        async def observe_redirect(self, session_id):
            redirecting.set()
            return await wait_ready(self, session_id)

        def fail_winner_grant(self, user_id, session_id, *args, **kwargs):
            session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
            if session is not None and session.title == "race-winner":
                assert redirecting.wait(10)
                raise OmnigentError("Owner grant failed", code=ErrorCode.CONFLICT)
            return grant(self, user_id, session_id, *args, **kwargs)

        monkeypatch.setattr(FactoryRuntime, "wait_identity_session_ready", observe_redirect)
        monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", fail_winner_grant)
    made: list[str] = []
    create = SqlAlchemyConversationStore.create_conversation

    def recorded(self: SqlAlchemyConversationStore, *args: Any, **kwargs: Any) -> Any:
        conversation = create(self, *args, **kwargs)
        made.append(conversation.id)
        return conversation

    monkeypatch.setattr(SqlAlchemyConversationStore, "create_conversation", recorded)
    if delete_fails:

        async def refuse_delete(self: SqlAlchemyConversationStore, *args: Any) -> None:
            raise SQLAlchemyError("database unavailable")

        monkeypatch.setattr(SqlAlchemyConversationStore, "delete_conversation", refuse_delete)
    common = {"project_id": project_id, "project_identity_id": identity_id}
    losing_body = {**common, "initial_items": [_message("From the second")]}
    if race_kind in {"input", "input-after-connect"}:
        from omnigent.server.startup_inputs import ManagedStartupInputs

        app = second._transport.app
        app.state.startup_inputs = ManagedStartupInputs(
            SqlAlchemyConversationStore(db_uri), app.state.host_registry
        )
        losing_body = {
            **common,
            "host_type": "managed",
            "workspace": None,
            "initial_input": _message("From the second"),
        }
    observer = observe_activity()
    losing = second.post("/v1/sessions", json=losing_body, headers=HEADERS)
    responses = await asyncio.gather(
        first.post(
            "/v1/sessions",
            json={
                **common,
                "title": "race-winner",
                "initial_items": [_message("From the first server")],
            },
            headers=HEADERS,
        ),
        losing,
    )
    if race_kind == "winner-failure":
        assert [response.status_code for response in responses] == [409, 409], [
            r.text for r in responses
        ]
        # Neither start joined: the one that lost waited for a winner that never became ready.
        failures = observer.named("session.created")
        assert [(r.session_id, r.http_status, "joined" in r.attributes) for r in failures] == [
            (None, 409, False)
        ] * 2
        conversations = SqlAlchemyConversationStore(db_uri)
        assert all(conversations.get_conversation(session_id) is None for session_id in made)
        monkeypatch.setattr(FactoryRuntime, "identity_session_fields", read)
        monkeypatch.setattr(SqlAlchemyProjectIdentityStore, "set_active_session", bind)
        monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", grant)
        retried = await second.post("/v1/sessions", json=losing_body, headers=HEADERS)
        assert retried.status_code == 201, retried.text
        retry = observer.named("session.created")[2:]
        assert [(r.session_id, r.http_status) for r in retry] == [(retried.json()["id"], 201)]
        texts = [
            block["text"]
            for item in conversations.list_items(retried.json()["id"]).data
            if isinstance(item.data, MessageData)
            for block in item.data.content
            if isinstance(block, dict) and "text" in block
        ]
        assert texts == ["From the second"]
        return
    assert [response.status_code for response in responses] == [201, 201], [
        r.text for r in responses
    ]
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is not None
    winner = identity.active_session_id
    assert responses[0].json()["id"] == winner
    assert responses[1].json()["id"] == winner
    # Each start logs the session it returned; the one that lost logs that it joined.
    logs = observer.named("session.created")
    assert [(r.session_id, r.http_status) for r in logs] == [(winner, 201)] * 2
    assert sorted(r.attributes.get("joined", False) for r in logs) == [False, True]
    conversations = SqlAlchemyConversationStore(db_uri)
    [loser] = [session_id for session_id in made if session_id != winner]
    retired = conversations.get_conversation(loser)
    if delete_fails:
        # It stays, archived, with no grant and no input, and the failure is logged.
        assert retired is not None and retired.archived
        assert conversations.list_items(loser).data == []
        assert SqlAlchemyPermissionStore(db_uri).list_for_session(loser)[0] == []
        assert "Couldn't delete session" in caplog.text
    else:
        assert retired is None
    texts = [
        block["text"]
        for item in conversations.list_items(winner).data
        if isinstance(item.data, MessageData)
        for block in item.data.content
        if isinstance(block, dict) and "text" in block
    ]
    assert sorted(texts) == (
        ["From the first server", "From the second"]
        if race_kind == "history"
        else ["From the first server"]
    )
    if race_kind in {"input", "input-after-connect"}:
        from omnigent.db.query_context import current_query_name
        from omnigent.server.startup_inputs import initial_input_id
        from tests._helpers.polling import poll_until_async

        [pending] = conversations.list_pending_inputs(winner)
        assert pending.id != initial_input_id(winner)
        assert pending.created_by == ALICE
        app = first._transport.app
        app.state.feature_flags = resolve_feature_flags(
            {"OMNIGENT_FEATURES": "factory,saved_message_delivery"}
        )
        inputs = ManagedStartupInputs(conversations, app.state.host_registry)
        sent = []

        async def dispatch(context, session_id, event):
            assert await context.claim(conversations, session_id)
            sent.append(event.data["content"][0]["text"])
            return {"queued": True}

        inputs.dispatch = dispatch
        monkeypatch.setattr(app.state, "tunnel_registry", {"race-runner": object()})
        scanned = threading.Event()

        def observe_scan(_connection, _cursor, statement, *_args):
            if (current_query_name() or "").rsplit(".", 1)[
                -1
            ] == "list_runner_session_statuses" and statement.lstrip().upper().startswith(
                "SELECT"
            ):
                scanned.set()

        sa.event.listen(conversations._engine, "after_cursor_execute", observe_scan)
        try:
            late_bind = race_kind == "input-after-connect"
            if not late_bind:
                # Recovery makes one pass per runner connection, so the session is bound
                # before its runner connects, as a launch does.
                conversations.set_runner_id(winner, "race-runner")
            inputs.runner_changed(app, "race-runner")
            assert await asyncio.to_thread(scanned.wait, 5)
            if late_bind:
                # Direct store binds bypass the PATCH route's saved-input delivery wake.
                await poll_until_async(lambda: not inputs._runner_workers, timeout_s=5)
                conversations.set_runner_id(winner, "race-runner")
                with pytest.raises(TimeoutError):
                    async with asyncio.timeout(1):
                        await poll_until_async(lambda: bool(sent), timeout_s=10)
                assert sent == []
                assert [item.id for item in conversations.list_pending_inputs(winner)] == [
                    pending.id
                ]
                app.state.tunnel_registry["race-runner"] = object()
                scanned.clear()
                inputs.runner_changed(app, "race-runner")
                assert await asyncio.to_thread(scanned.wait, 5)
            await poll_until_async(
                lambda: sent == ["From the second"] and not inputs._drains,
                timeout_s=10,
                interval_s=0.01,
            )
        finally:
            await inputs.shutdown()
            sa.event.remove(conversations._engine, "after_cursor_execute", observe_scan)
        assert sent == ["From the second"]
        assert conversations.list_pending_inputs(winner) == []


async def test_a_delete_between_the_row_and_label_reads_is_not_a_ready_session(
    db_uri: str,
) -> None:
    """A failed winner deleted after its row is read must not pass for a started session."""
    conversations = SqlAlchemyConversationStore(db_uri)
    winner = conversations.create_conversation(
        title="race-winner", labels={PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"}
    )
    reads: list[Any] = []
    get = conversations.get_conversation

    def recorded(conversation_id: str, **kwargs: Any) -> Any:
        reads.append(get(conversation_id, **kwargs))
        return reads[-1]

    conversations.get_conversation = recorded  # type: ignore[method-assign]
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner_id: True,
        access_provider=DefaultProjectAccessProvider(),
        conversation_store=conversations,
    )
    engine = conversations._conv_engine
    at_label_read, deleted = threading.Event(), threading.Event()

    def hold_the_label_read(conn, cursor, statement, parameters, context, executemany):
        # The waiter is the only reader, so hold its first label read until the delete commits.
        if statement.startswith("SELECT conversation_labels.") and not at_label_read.is_set():
            at_label_read.set()
            assert deleted.wait(budget(10))

    sa.event.listen(engine, "before_cursor_execute", hold_the_label_read)
    try:
        waiting = asyncio.create_task(factory.wait_identity_session_ready(winner.id))
        assert await asyncio.to_thread(at_label_read.wait, budget(10))
        assert await SqlAlchemyConversationStore(db_uri).delete_conversation(winner.id)
        deleted.set()
        with pytest.raises(OmnigentError) as refused:
            await waiting
    finally:
        deleted.set()
        sa.event.remove(engine, "before_cursor_execute", hold_the_label_read)
        factory.close()
    assert refused.value.code == ErrorCode.CONFLICT
    # The first read was torn: the row without its labels. The re-read saw it gone.
    assert reads[0] is not None and reads[0].labels == {}
    assert reads[1] is None


def _online_host(app: FastAPI, monkeypatch: pytest.MonkeyPatch, *, owner: str = ALICE) -> str:
    """A host that answers workspace checks and launches."""
    from omnigent.host.frames import HostRunnerStatusFrame, decode_host_frame
    from tests.server.helpers import register_test_runner
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_permissions import _register_online_host

    host_id = uuid.uuid4().hex
    _register_online_host(app, host_id, owner)

    def answer(connection, payload):
        frame = decode_host_frame(payload)
        if isinstance(frame, HostRunnerStatusFrame):
            register_test_runner(app, frame.runner_id, owner=owner)
            connection.pending_runner_status[frame.request_id].set_result({"status": "alive"})
        else:
            _answer_workspace_and_launch(connection, payload)

    monkeypatch.setattr(app.state.host_registry, "send_text", answer)
    return host_id


@pytest.mark.parametrize("creator", ["bypass", "automation", "plan"])
async def test_an_identity_session_takes_no_mode_from_whoever_starts_it(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, creator: str
) -> None:
    from omnigent.server.scheduled.harness_settings import note_unrecorded_legacy_run_session
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    )
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    # The identity runs its starter's harness, so the starter's mode could carry over.
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    placement = {"workspace": "/work/reviewer"}
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=NATIVE_AGENT_ID,
        session_overrides=placement,
    )
    mode = "plan" if creator == "plan" else "bypassPermissions"
    agent = _agent_in(
        db_uri,
        project_id,
        host_id=_online_host(app, monkeypatch),
        agent_id=NATIVE_AGENT_ID,
        launch_args=None if creator == "automation" else ["--permission-mode", mode],
    )
    if creator == "automation":
        schedules = SqlAlchemyScheduledTaskStore(db_uri)
        task = schedules.create(
            scheduled_task_id=uuid.uuid4().hex,
            name="Watcher",
            prompt="Start the reviewer",
            rrule="FREQ=HOURLY",
            user_id=ALICE,
            agent_id=NATIVE_AGENT_ID,
            timezone="UTC",
            permission_mode="bypassPermissions",
        )
        monkeypatch.setattr(app.state, "scheduled_task_store", schedules)
        SqlAlchemyConversationStore(db_uri).set_labels(
            agent[ORCHESTRATION_SOURCE_HEADER],
            {
                SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id,
                SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: "run",
            },
        )
        # The starter is the automation's current run.
        note_unrecorded_legacy_run_session(agent[ORCHESTRATION_SOURCE_HEADER], task.id)
    conversations = SqlAlchemyConversationStore(db_uri)
    as_identity = {"project_id": project_id, "project_identity_id": identity_id}

    async def start() -> tuple[list[str] | None, str | None]:
        """Start the identity through its route; session create refuses the agent."""
        refused = await client.post("/v1/sessions", json=as_identity, headers=agent)
        assert refused.status_code == 403, refused.text
        started = await _start(client, project_id, identity_id, agent)
        assert started.status_code == 200, started.text
        session = conversations.get_conversation(started.json()["session_id"])
        assert session is not None
        conversations.update_conversation(session.id, archived=True)
        return session.terminal_launch_args, session.workspace

    # The starter's mode and workspace do not carry over.
    assert await start() == (["--permission-mode", "auto"], "/work/reviewer")
    # A mode saved through the identity route reaches the next start, not a running session.
    running = await _start(client, project_id, identity_id, agent)
    assert running.status_code == 200, running.text
    saved = await client.patch(
        f"/v1/projects/{project_id}/identities/{identity_id}",
        json={"session_overrides": {**placement, "permission_mode": "acceptEdits"}},
        headers=HEADERS,
    )
    assert saved.status_code == 200, saved.text
    running_session = conversations.get_conversation(running.json()["session_id"])
    assert running_session is not None
    assert running_session.terminal_launch_args == ["--permission-mode", "auto"]
    conversations.update_conversation(running_session.id, archived=True)
    # With its saved mode, the next start runs in that one.
    assert await start() == (["--permission-mode", "acceptEdits"], "/work/reviewer")


@pytest.mark.parametrize(
    ("agent_id", "overrides", "expected"),
    [
        pytest.param(NATIVE_AGENT_ID, {}, "auto", id="own-agent"),
        pytest.param(None, {"harness": "claude-native"}, "auto", id="same-harness"),
        pytest.param(None, {}, "plan", id="project"),
        pytest.param(None, {"permission_mode": "acceptEdits"}, "acceptEdits", id="own-mode"),
        pytest.param("copy", {}, "plan", id="automatic-copy"),
    ],
)
async def test_role_launch_permission_mode(
    client_for: Any,
    db_uri: str,
    agent_id: str | None,
    overrides: dict[str, str],
    expected: str,
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=ALICE,
        config={
            "agent_id": NATIVE_AGENT_ID,
            "harness": "claude-native",
            "permission_mode": "plan",
        },
    )
    if agent_id == "copy":
        role = await client.post(
            f"/v1/projects/{project_id}/identities", json={"name": "Designer"}, headers=HEADERS
        )
        assert role.status_code == 200, role.text
        assert role.json()["agent_is_role_copy"] is True
        identity_id = role.json()["id"]
    else:
        SqlAlchemyProjectIdentityStore(db_uri).update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            agent_id=agent_id,
            session_overrides=overrides,
        )
    if "permission_mode" in overrides:
        refused = await client.post(
            "/v1/sessions",
            json={
                "project_id": project_id,
                "project_identity_id": identity_id,
                "harness_override": "codex-native",
            },
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["code"] == "invalid_input"
        assert "acceptEdits" in refused.text

    started = await _start(client, project_id, identity_id)
    assert started.status_code == 200, started.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["session_id"])
    assert session is not None
    role = await client.get(f"/v1/projects/{project_id}/identities/{identity_id}", headers=HEADERS)
    assert role.status_code == 200, role.text
    assert role.json()["effective_permission_mode"] == expected
    assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS["claude-native"][expected]
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_CONFIG_LABEL_KEY,
        ROLE_PERMISSION_MODE_LABEL_KEY,
    )

    applied = json.loads(session.labels[ROLE_PERMISSION_CONFIG_LABEL_KEY])
    assert applied["harness"] == "claude-native"
    assert session.labels[ROLE_PERMISSION_MODE_LABEL_KEY] == expected


async def _project_without_agents(
    client: Any, db_uri: str, *, owner: str | None = ALICE
) -> tuple[str, str]:
    """A project and role neither of which names an agent, so launch would pick a default."""
    project_id, identity_id = await _project_with_identity(
        client, db_uri, factory_on=True, owner=owner
    )
    patched = await client.patch(
        f"/v1/projects/{project_id}",
        json={"config": {"workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert patched.status_code == 200, patched.text
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=owner,
        agent_id=None,
        session_overrides={"workspace": "/work/reviewer"},
    )
    return project_id, identity_id


@pytest.mark.parametrize("skips_approval", [False, True])
async def test_default_agent_checks_modes_until_suppressed(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    skips_approval: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if skips_approval:
        monkeypatch.setitem(
            AGENT_SPECS,
            NATIVE_AGENT_ID,
            (
                CLAUDE_NATIVE_AGENT_NAME,
                "harness: claude-native\n    permission_mode: bypassPermissions",
            ),
        )
    client = client_for("factory")
    project_id, identity_id = await _project_without_agents(client, db_uri)
    url = f"/v1/projects/{project_id}/identities/{identity_id}"
    saved = await client.patch(
        url, json={"session_overrides": {"permission_mode": "plan"}}, headers=HEADERS
    )
    if skips_approval:
        assert saved.status_code == 400 and "opts into skipping approval" in saved.text
        stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
        assert stored is not None and "permission_mode" not in stored.session_overrides
        return
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective_harness"] == "claude-native"
    assert saved.json()["effective_permission_mode"] == "plan"
    assert set(saved.json()["available_permission_modes"]) == {
        "default",
        "plan",
        "auto",
        "acceptEdits",
    }
    incompatible = await client.patch(
        url, json={"session_overrides": {"permission_mode": "read-only"}}, headers=HEADERS
    )
    assert incompatible.status_code == 400 and "claude-native" in incompatible.text
    client._transport.app.state.suppressed_agent_names = {CLAUDE_NATIVE_AGENT_NAME}
    with caplog.at_level("INFO", logger="omnigent.factory.identities"):
        unavailable = (await client.get(url, headers=HEADERS)).json()
    assert any(
        record.levelname == "INFO"
        and record.exc_info is None
        and "Could not resolve permission display" in record.message
        for record in caplog.records
    )
    assert unavailable["saved_permission_mode"] == "plan"
    assert unavailable["effective_harness"] is None
    refused = await client.patch(
        url,
        json={
            "session_overrides": {"workspace": "/work/reviewer", "permission_mode": "read-only"}
        },
        headers=HEADERS,
    )
    assert refused.status_code == 400, refused.text
    assert "Choose an agent for this role" in refused.text, refused.text
    # An approval-skipping mode gets the store's own refusal, not the agent one.
    skipping = await client.patch(
        url,
        json={
            "session_overrides": {
                "workspace": "/work/reviewer",
                "permission_mode": "bypassPermissions",
            }
        },
        headers=HEADERS,
    )
    assert skipping.status_code == 400, skipping.text
    assert "a mode that skips approval" in skipping.text, skipping.text
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert stored is not None and stored.session_overrides == {"permission_mode": "plan"}

    inherited = await client.patch(
        url, json={"session_overrides": {"workspace": "/work/reviewer"}}, headers=HEADERS
    )
    assert inherited.status_code == 200, inherited.text


@pytest.mark.parametrize(
    ("stored_overrides", "proposed_overrides", "expected_harness", "rejected_edit"),
    [
        ({}, {"harness": "auto"}, None, None),
        ({"harness": "auto"}, {"harness": "auto", "permission_mode": "plan"}, None, None),
        ({}, {"cost_control": "on", "permission_mode": "plan"}, None, None),
        (
            {},
            {"cost_control": "on", "harness": "codex-native", "permission_mode": "read-only"},
            "codex-native",
            None,
        ),
        ({}, {"cost_control": "on", "permission_mode": "plan"}, None, {"cost_control": "off"}),
        ({}, {"cost_control": "on", "permission_mode": "plan"}, None, {"model": "example-model"}),
    ],
    ids=[
        "save-smart-routing",
        "change-mode-with-smart-routing",
        "spec-auto",
        "pinned-harness",
        "turn-off-cost-control",
        "pin-model",
    ],
)
async def test_smart_routing_role_settings_wait_for_a_concrete_harness(
    client_for: Any,
    db_uri: str,
    stored_overrides: dict[str, Any],
    proposed_overrides: dict[str, Any],
    expected_harness: str | None,
    rejected_edit: dict[str, str] | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_id = NATIVE_AGENT_ID
    if "cost_control" in proposed_overrides:
        agent_id = uuid.uuid4().hex
        harness = "codex-native" if rejected_edit else "claude-native"
        monkeypatch.setitem(
            AGENT_SPECS,
            agent_id,
            ("routing-agent", f"harness: {harness}\n    smart_routing_harness: auto"),
        )
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=agent_id,
        session_overrides=stored_overrides,
    )
    saved = await client.patch(
        f"/v1/projects/{project_id}/identities/{identity_id}",
        json={"session_overrides": proposed_overrides},
        headers=HEADERS,
    )
    assert saved.status_code == 200, saved.text
    stored = identities.get_identity(project_id, identity_id)
    assert stored is not None and stored.session_overrides == proposed_overrides
    with recorded_statements(db_uri) as statements:
        listing = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    assert listing.status_code == 200, listing.text
    assert len([sql for sql in statements if "FROM agents" in sql]) == 1
    role = next(item for item in listing.json()["data"] if item["id"] == identity_id)
    for view in (saved.json(), role):
        assert view["saved_permission_mode"] == proposed_overrides.get("permission_mode")
        assert view["effective_harness"] == expected_harness
        if expected_harness is None:
            assert view["effective_permission_mode"] is None
            assert view["available_permission_modes"] == []
        else:
            assert view["effective_permission_mode"] == "read-only"
            assert "read-only" in view["available_permission_modes"]

    if rejected_edit:
        rejected = await client.patch(
            f"/v1/projects/{project_id}/identities/{identity_id}",
            json={"session_overrides": {**proposed_overrides, **rejected_edit}},
            headers=HEADERS,
        )
        assert rejected.status_code == 400 and "codex-native" in rejected.text, rejected.text
        stored = identities.get_identity(project_id, identity_id)
        assert stored is not None and stored.session_overrides == proposed_overrides


@pytest.mark.parametrize(
    "bundle",
    [
        "missing",
        "missing-retained-harness",
        "corrupt",
        "truncated",
        "cold",
        "cold-native",
        "cursor-native",
        "devin-native",
        "transient",
        "cache-recovery",
        "derive-error",
    ],
)
async def test_a_role_whose_agent_bundle_is_unreadable_refuses_a_changed_mode(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    bundle: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import Mock, patch

    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS

    client = client_for("factory")
    cache = client._transport.app.state.factory.agent_cache
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    url = f"/v1/projects/{project_id}/identities/{identity_id}"
    if bundle == "missing-retained-harness":
        retained = {"harness": "codex-native"}
        saved = await client.patch(
            url,
            json={
                "agent_id": NATIVE_AGENT_ID,
                "session_overrides": {**retained, "permission_mode": "read-only"},
            },
            headers=HEADERS,
        )
        assert saved.status_code == 200, saved.text
        LocalArtifactStore(str(tmp_path / "artifacts")).delete(f"{NATIVE_AGENT_ID}/bundle")
        cache.evict(NATIVE_AGENT_ID)

        changed_host = await client.patch(
            url,
            json={"session_overrides": {**retained, "host_id": uuid.uuid4().hex}},
            headers=HEADERS,
        )
        assert changed_host.status_code == 400 and "can't be read" in changed_host.text

        inherited = await client.patch(url, json={"session_overrides": retained}, headers=HEADERS)
        assert inherited.status_code == 200, inherited.text
        assert inherited.json()["saved_permission_mode"] is None
        assert (await client.get(url, headers=HEADERS)).json()["session_overrides"] == retained
        return

    explicit_modes = {
        "cursor-native": {"ask", "plan", "auto-review"},
        "devin-native": {"accept-edits", "smart"},
    }.get(bundle)
    cold = bundle in {"cold", "cold-native"}
    transient = bundle in {"transient", "cache-recovery"}
    cached = explicit_modes is not None or bundle == "derive-error"
    inherited_mode = cold or cached or bundle == "cache-recovery"
    SqlAlchemyAgentStore(db_uri).create(
        BROKEN_AGENT_ID,
        CODEX_NATIVE_AGENT_NAME if bundle == "cold-native" else "broken-agent",
        f"{BROKEN_AGENT_ID}/bundle",
    )
    if cold or transient or cached:
        harness = bundle if explicit_modes else "codex-native"
        executor = f"harness: {harness}"
        if bundle == "cursor-native":
            executor += "\n    permission_mode: auto"
        LocalArtifactStore(str(tmp_path / "artifacts")).put(
            f"{BROKEN_AGENT_ID}/bundle",
            bundle_files({"config.yaml": _spec("broken-agent", executor)}),
        )
    if cached:
        cache.load_spec(BROKEN_AGENT_ID, f"{BROKEN_AGENT_ID}/bundle")
    if bundle == "derive-error":
        from omnigent.factory import identities

        monkeypatch.setattr(
            identities,
            "_derive_terminal_launch_args_from_spec",
            Mock(side_effect=ValueError("invalid terminal arguments")),
        )
    cache.load_spec(IDENTITY_AGENT_ID, f"{IDENTITY_AGENT_ID}/bundle")
    healthy = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=ALICE, name="Healthy", agent_id=IDENTITY_AGENT_ID
    )
    if bundle == "corrupt":
        LocalArtifactStore(str(tmp_path / "artifacts")).put(
            f"{BROKEN_AGENT_ID}/bundle", b"this is not an archive"
        )
    if bundle == "truncated":
        # A real archive cut mid-member: it opens, then fails while extracting.
        import io
        import random
        import tarfile

        buffer = io.BytesIO()
        data = random.Random(0).randbytes(200_000)
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            member = tarfile.TarInfo("agent.yaml")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        whole = buffer.getvalue()
        LocalArtifactStore(str(tmp_path / "artifacts")).put(
            f"{BROKEN_AGENT_ID}/bundle", whole[: len(whole) // 2]
        )
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        agent_id=BROKEN_AGENT_ID,
        session_overrides={
            "workspace": "/work/reviewer",
            **({} if inherited_mode else {"permission_mode": "plan"}),
        },
    )
    with patch.object(cache, "load", side_effect=AssertionError("GET loaded from disk")) as load:
        listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
        load.assert_not_called()
    assert listed.status_code == 200, listed.text
    [intact] = [item for item in listed.json()["data"] if item["id"] == healthy.id]
    assert (intact["effective_harness"], intact["effective_permission_mode"]) == (
        "claude-sdk",
        "default",
    )
    [role] = [item for item in listed.json()["data"] if item["id"] == identity_id]
    assert role["saved_permission_mode"] == (None if inherited_mode else "plan")
    assert role["effective_permission_mode"] is None
    if explicit_modes:
        assert role["effective_harness"] == bundle
        assert set(role["available_permission_modes"]) == explicit_modes
        if bundle == "cursor-native":
            repaired = await client.patch(
                url,
                json={"session_overrides": {"permission_mode": "auto-review"}},
                headers=HEADERS,
            )
            assert repaired.status_code == 200, repaired.text
            assert repaired.json()["effective_permission_mode"] == "auto-review"
        return
    assert role["effective_harness"] == ("codex-native" if bundle == "cold-native" else None)
    if bundle == "derive-error":
        assert role["available_permission_modes"] == []
        assert any(
            record.exc_info and "Could not resolve permission display" in record.message
            for record in caplog.records
        )
        return
    offered = set(role["available_permission_modes"])
    assert offered and not offered & APPROVAL_SKIPPING_PERMISSION_MODES
    if cold:
        assert "read-only" in offered
        assert ("plan" in offered) == (bundle == "cold")
        if bundle == "cold":
            assert (
                offered
                == {mode for choices in PERMISSION_LAUNCH_ARGS.values() for mode in choices}
                - APPROVAL_SKIPPING_PERMISSION_MODES
            )
        invalid = await client.patch(
            url, json={"session_overrides": {"permission_mode": "plan"}}, headers=HEADERS
        )
        assert invalid.status_code == 400 and "codex-native" in invalid.text
    changed_mode = {
        "session_overrides": {"workspace": "/work/reviewer", "permission_mode": "read-only"}
    }
    real_load = cache.load
    with patch.object(cache, "load", wraps=real_load) as load:
        if transient:

            def fail_once(*args: Any, **kwargs: Any):
                if load.call_count == 1:
                    raise OSError("agent temporarily unavailable")
                return real_load(*args, **kwargs)

            load.side_effect = fail_once
        refused = await client.patch(url, json=changed_mode, headers=HEADERS)
        if cold:
            assert refused.status_code == 200, refused.text
            assert refused.json()["effective_permission_mode"] == "read-only"
            return
        if transient:
            assert refused.status_code == 400, refused.text
            unavailable = await client.get(url, headers=HEADERS)
            assert unavailable.status_code == 200, unavailable.text
            assert unavailable.json()["available_permission_modes"] == []
            assert load.call_count == 1
            if bundle == "cache-recovery":
                cache.load_spec(BROKEN_AGENT_ID, f"{BROKEN_AGENT_ID}/bundle")
            else:
                again = await client.patch(url, json=changed_mode, headers=HEADERS)
                assert again.status_code == 200, again.text
                assert again.json()["effective_permission_mode"] == "read-only"
            listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
            assert listed.status_code == 200, listed.text
            [role] = [item for item in listed.json()["data"] if item["id"] == identity_id]
            assert role["effective_harness"] == "codex-native"
            assert set(role["available_permission_modes"]) == {
                "ask-for-approval",
                "approve-for-me",
                "read-only",
            }
            if bundle == "transient":
                assert role["effective_permission_mode"] == "read-only"
            assert load.call_count == 2
            return
        again = await client.patch(url, json=changed_mode, headers=HEADERS)
        assert again.status_code == 400, again.text
        assert load.call_count == 2
    assert refused.status_code == 400, refused.text
    assert "can't be read right now" in refused.text, refused.text
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert stored is not None and stored.session_overrides["permission_mode"] == "plan"
    inherited = await client.patch(
        url, json={"session_overrides": {"workspace": "/work/reviewer"}}, headers=HEADERS
    )
    assert inherited.json()["saved_permission_mode"] is None
    assert inherited.status_code == 200, inherited.text
    repaired_location = f"{BROKEN_AGENT_ID}/repaired"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        repaired_location,
        bundle_files({"config.yaml": _spec("repaired-agent", "harness: codex-native")}),
    )
    SqlAlchemyAgentStore(db_uri).update(BROKEN_AGENT_ID, bundle_location=repaired_location)
    repaired = await client.patch(url, json=changed_mode, headers=HEADERS)
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["effective_permission_mode"] == "read-only"


async def test_an_identity_session_keeps_its_role_mode_when_asked_for_automatic_review(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)

    created = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "agent_id": NATIVE_AGENT_ID,
            "permission_mode": "default",
            "automatic_approval": True,
        },
        headers=HEADERS,
    )

    assert created.status_code == 201, created.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(created.json()["id"])
    assert session is not None
    assert session.terminal_launch_args == ["--permission-mode", "default"]


async def test_no_identity_session_skips_approval_even_when_its_owner_asks_in_person(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes._sessions.common import _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY

    safe_specs = (
        (uuid.uuid4().hex, "claude-native", "plan"),
        (uuid.uuid4().hex, "codex-native", "read-only"),
        (uuid.uuid4().hex, "cursor-native", "ask"),
    )
    for agent_id, harness, mode in safe_specs:
        name = f"safe-{harness}"
        executor = f"harness: {harness}\n    permission_mode: {mode}"
        monkeypatch.setitem(AGENT_SPECS, agent_id, (name, executor))
        monkeypatch.setitem(SUB_AGENTS, name, executor)
    unmapped_agents = [uuid.uuid4().hex, uuid.uuid4().hex]
    for agent_id, mode in zip(
        unmapped_agents, ("", "\n    permission_mode: default"), strict=True
    ):
        monkeypatch.setitem(
            AGENT_SPECS, agent_id, (f"unmapped-{agent_id}", f"harness: cursor-native{mode}")
        )
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    as_identity = {"project_id": project_id, "project_identity_id": identity_id}
    for agent_id, harness, mode in safe_specs:
        name = f"safe-{harness}"
        for selection in (
            {"agent_id": agent_id},
            {"agent_id": SDK_PARENT_AGENT_ID, "sub_agent_name": name},
        ):
            response = await client.post(
                "/v1/sessions", json={**as_identity, **selection}, headers=HEADERS
            )
            assert response.status_code == 201, response.text
            session = SqlAlchemyConversationStore(db_uri).get_conversation(response.json()["id"])
            assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][mode]
            if harness == "cursor-native" and "sub_agent_name" not in selection:
                for fork_body in ({}, {"side_chat": True}):
                    fork = await client.post(
                        f"/v1/sessions/{session.id}/fork", json=fork_body, headers=HEADERS
                    )
                    assert fork.status_code == 201, fork.text
                    saved = SqlAlchemyConversationStore(db_uri).get_conversation(fork.json()["id"])
                    assert saved is not None
                    assert saved.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][mode]
                    assert saved.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
            assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
                project_id, identity_id, None, expected=session.id
            )
    # Final role-mode validation finishes before any worktree request reaches the host.
    from omnigent.host.frames import HostStatFrame, decode_host_frame

    app = client._transport.app
    host_id = _online_host(app, monkeypatch)
    answer_host = app.state.host_registry.send_text
    host_frames = []

    def capture_host_frame(connection, payload):
        host_frames.append(decode_host_frame(payload))
        answer_host(connection, payload)

    monkeypatch.setattr(app.state.host_registry, "send_text", capture_host_frame)
    for agent_id in unmapped_agents:
        refused = await client.post(
            "/v1/sessions",
            json={
                **as_identity,
                "agent_id": agent_id,
                "host_id": host_id,
                "git": {"branch_name": "role-work", "base_branch": "main"},
            },
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        assert "no explicit approval-asking default" in refused.text
    assert host_frames and all(isinstance(frame, HostStatFrame) for frame in host_frames)
    identity = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, identity_id)
    assert identity is not None and identity.active_session_id is None
    # Naming an agent whose spec skips approval isn't choosing that mode, whichever way
    # the spec says it.
    for agent_id in (BYPASS_AGENT_ID, YOLO_AGENT_ID, SDK_BYPASS_AGENT_ID):
        named = await client.post(
            "/v1/sessions", json={**as_identity, "agent_id": agent_id}, headers=HEADERS
        )
        assert named.status_code == 400, (agent_id, named.text)
        assert "skipping approval" in named.text, named.text
    # Nor do launch args or a mode the owner asks for in person.
    for chosen in (
        {"terminal_launch_args": ["--permission-mode", "bypassPermissions"]},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
        {"permission_mode": "bypassPermissions"},
    ):
        refused = await client.post(
            "/v1/sessions",
            json={**as_identity, "agent_id": NATIVE_AGENT_ID, **chosen},
            headers=HEADERS,
        )
        assert refused.status_code == 400, (chosen, refused.text)
        assert "skips approval" in refused.text, refused.text
    lead_bypass = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": "orchestrator",
            "agent_id": NATIVE_AGENT_ID,
            "permission_mode": "bypassPermissions",
        },
        headers=HEADERS,
    )
    assert lead_bypass.status_code == 400, lead_bypass.text
    assert "skips approval" in lead_bypass.text, lead_bypass.text
    # A role's session in a mode that keeps approval still starts as the owner asks.
    owned = await client.post(
        "/v1/sessions",
        json={**as_identity, "agent_id": NATIVE_AGENT_ID, "permission_mode": "auto"},
        headers=HEADERS,
    )
    assert owned.status_code == 201, owned.text
    # The Lead started in person on session create takes no approval-skipping mode.
    lead = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": "orchestrator"},
        headers=HEADERS,
    )
    assert lead.status_code == 201, lead.text
    started = SqlAlchemyConversationStore(db_uri).get_conversation(lead.json()["id"])
    assert started is not None and started.terminal_launch_args is None
    for source_id, expected_args in (
        (owned.json()["id"], ["--permission-mode", "auto"]),
        (lead.json()["id"], None),
    ):
        fork = await client.post(f"/v1/sessions/{source_id}/fork", json={}, headers=HEADERS)
        assert fork.status_code == 201, fork.text
        saved = SqlAlchemyConversationStore(db_uri).get_conversation(fork.json()["id"])
        assert saved is not None
        assert saved.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        assert saved.terminal_launch_args == expected_args
        refused = await client.post(
            f"/v1/sessions/{source_id}/fork", json={"agent_id": BYPASS_AGENT_ID}, headers=HEADERS
        )
        assert refused.status_code == 400, refused.text

    conversations = SqlAlchemyConversationStore(db_uri)
    for agent_id, harness, mode in safe_specs:
        fork = await client.post(
            f"/v1/sessions/{lead.json()['id']}/fork",
            json={"agent_id": agent_id},
            headers=HEADERS,
        )
        assert fork.status_code == 201, fork.text
        saved = conversations.get_conversation(fork.json()["id"])
        assert saved is not None
        assert saved.agent_id == agent_id
        assert saved.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][mode]
        assert saved.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
    for harness, mode in (("claude-native", "default"), ("codex-native", "read-only")):
        expected_args = PERMISSION_LAUNCH_ARGS[harness][mode]
        conversations.update_conversation(
            lead.json()["id"], harness_override=harness, terminal_launch_args=expected_args
        )
        if harness == "codex-native":
            conversations.set_labels(
                lead.json()["id"], {_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "acceptEdits"}
            )
        inherited = await client.post(
            f"/v1/sessions/{lead.json()['id']}/fork", json={}, headers=HEADERS
        )
        assert inherited.status_code == 201, inherited.text
        saved = conversations.get_conversation(inherited.json()["id"])
        assert saved is not None
        assert saved.harness_override == harness
        assert saved.terminal_launch_args == expected_args
        assert saved.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"


#: Session edits that would skip approval, one per way to ask.
APPROVAL_SKIPPING_EDITS: list[dict[str, Any]] = [
    {"permission_mode": "bypassPermissions"},
    {"permission_mode": "dangerous"},
    {"permission_mode": "bypass"},
    {"approval_mode": "full-access"},
    {"terminal_launch_args": ["--dangerously-skip-permissions"]},
    {"terminal_launch_args": ["--permission-mode", "bypassPermissions"]},
    {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}},
]


# Codex settings that leave it never asking, as Codex itself reads them.
CODEX_NEVER_ASK_EDITS: list[dict[str, Any]] = [
    {"terminal_launch_args": ["-a", "never"]},
    {"terminal_launch_args": ["-c", 'approval_policy="never"']},
    {"terminal_launch_args": ["-c", 'default_permissions=":danger-full-access"']},
    {"terminal_launch_args": ["-c", "network.example=" + "[" * 500 + "0" + "]" * 500]},
    {"terminal_launch_args": ["--profile", "open"]},
]


# Owner-only label edits that skip approval, canonical key first, then spellings the key
# column folds onto it: ASCII case, accents, trailing space, zero-width space.
OWNER_LABEL_SPELLING_EDITS: list[dict[str, Any]] = [
    {"labels": {"omnigent.claude_native.permission_mode": "bypassPermissions"}},
    {"labels": {"Omnigent.Claude_Native.Permission_Mode": "bypassPermissions"}},
    {"labels": {"omnigent.claudé_native.permission_mode": "bypassPermissions"}},
    {"labels": {"omnigent.claude_native.permission_mode ": "bypassPermissions"}},
    {"labels": {"omnigent.claude_native.permission_mode\u200b": "bypassPermissions"}},
    {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}},
    {"labels": {"OMNIGENT.CODEX_NATIVE.BYPASS_SANDBOX": "1"}},
    {"labels": {"omnigent.codéx_native.bypass_sandbox ": "1"}},
]


# Effective launch settings for ordinary creators and a Factory-disabled Pi control.
_APPROVAL_CREATE_SETTINGS = [
    pytest.param(
        "claude-native",
        "permission_mode: bypassPermissions",
        ["--permission-mode", "bypassPermissions"],
        False,
        {},
        True,
        id="claude-spec-skip",
    ),
    pytest.param(
        "claude-sdk",
        "permission_mode: bypassPermissions",
        None,
        False,
        {},
        True,
        id="sdk-spec-skip",
    ),
    pytest.param(
        "codex-native",
        "yolo: true",
        ["--dangerously-bypass-approvals-and-sandbox"],
        False,
        {},
        True,
        id="codex-yolo",
    ),
    pytest.param(
        "codex-native",
        "permission_mode: full-access",
        PERMISSION_LAUNCH_ARGS["codex-native"]["full-access"],
        False,
        {},
        True,
        id="codex-full-access",
    ),
    pytest.param("cursor-native", "yolo: true", ["--yolo"], False, {}, True, id="cursor-yolo"),
    pytest.param("cursor", "", None, False, {}, True, id="cursor-sdk-unset"),
    pytest.param(
        "claude-native",
        "permission_mode: default",
        PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
        True,
        {},
        False,
        id="claude-default",
    ),
    pytest.param(
        "codex-native",
        "permission_mode: approve-for-me",
        PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
        True,
        {},
        False,
        id="codex-approve-for-me",
    ),
    pytest.param("opencode-native", "", None, True, {}, True, id="opencode-default"),
    pytest.param(
        "cursor-native",
        "",
        {("multipart", True): ["--yolo"]},
        True,
        {},
        True,
        id="cursor-default",
    ),
    pytest.param(
        "opencode-native",
        "",
        {
            ("multipart", False): ["--verbose"],
            ("json", True): ["--verbose"],
            ("json", False): ["--verbose"],
        },
        True,
        {"terminal_launch_args": ["--verbose"]},
        True,
        id="opencode-verbose",
    ),
    pytest.param(
        "cursor-native",
        "",
        {
            ("multipart", True): ["--yolo"],
            ("multipart", False): ["--verbose"],
            ("json", True): ["--verbose"],
            ("json", False): ["--verbose"],
        },
        True,
        {"terminal_launch_args": ["--verbose"]},
        True,
        id="cursor-verbose",
    ),
    pytest.param("claude-sdk", "", None, True, {}, True, id="claude-sdk-default"),
    pytest.param(
        "claude-sdk", "permission_mode: auto", None, True, {}, True, id="claude-sdk-auto"
    ),
    pytest.param("cursor", "permission_mode: auto", None, False, {}, True, id="cursor-sdk-auto"),
    pytest.param(
        "cursor", "permission_mode: default", None, True, {}, True, id="cursor-sdk-default"
    ),
    pytest.param("pi-native", "", None, True, {}, False, id="pi-default"),
    pytest.param(
        "pi-native",
        "",
        {
            ("multipart", False): ["--verbose"],
            ("json", True): ["--verbose"],
            ("json", False): ["--verbose"],
        },
        True,
        {"terminal_launch_args": ["--verbose"]},
        True,
        id="pi-verbose",
    ),
    pytest.param(
        "pi-native",
        "",
        {
            ("multipart", False): ["--omnigent-approval=never"],
            ("json", True): ["--omnigent-approval=never"],
            ("json", False): ["--omnigent-approval=never"],
        },
        False,
        {"terminal_launch_args": ["--omnigent-approval=never"]},
        True,
        id="pi-request-skip",
    ),
    pytest.param(
        "pi-native",
        "",
        ["--omnigent-approval="],
        False,
        {"terminal_launch_args": ["--omnigent-approval="]},
        True,
        # With Factory off, create skips Pi approval validation and stores the value as sent.
        id="pi-request-malformed",
    ),
    pytest.param(
        "devin-native",
        "permission_mode: dangerous",
        None,
        False,
        {},
        True,
        id="devin-skip",
    ),
    pytest.param(
        "antigravity-native",
        "permission_mode: bypassPermissions",
        ["--dangerously-skip-permissions"],
        False,
        {},
        True,
        id="antigravity-skip",
    ),
    pytest.param(
        "claude-native",
        "",
        {
            ("multipart", False): ["--permission-mode=bypassPermissions"],
            ("json", True): ["--permission-mode=bypassPermissions"],
            ("json", False): ["--permission-mode=bypassPermissions"],
        },
        False,
        {"terminal_launch_args": ["--permission-mode=bypassPermissions"]},
        True,
        id="claude-equals-skip",
    ),
    pytest.param(
        "devin-native",
        "",
        {
            ("multipart", False): ["--permission-mode=dangerous"],
            ("json", True): ["--permission-mode=dangerous"],
            ("json", False): ["--permission-mode=dangerous"],
        },
        False,
        {"terminal_launch_args": ["--permission-mode=dangerous"]},
        True,
        id="devin-equals-skip",
    ),
    pytest.param(
        "genie",
        "",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"],
            ("json", True): PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"],
            ("json", False): PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"],
        },
        False,
        {},
        True,
        id="genie-default",
    ),
    pytest.param(
        "claude-native",
        "permission_mode: default",
        PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
        False,
        {"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}},
        True,
        id="codex-bypass-label",
    ),
    pytest.param(
        "claude-native",
        "permission_mode: default",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
            ("multipart", False): ["--permission-mode", "bypassPermissions"],
            ("json", True): ["--permission-mode", "bypassPermissions"],
            ("json", False): ["--permission-mode", "bypassPermissions"],
        },
        False,
        {"terminal_launch_args": ["--permission-mode", "bypassPermissions"]},
        True,
        id="claude-request-skip",
    ),
    pytest.param(
        "codex-native",
        "permission_mode: approve-for-me",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            ("multipart", False): ["--dangerously-bypass-approvals-and-sandbox"],
            ("json", True): ["--dangerously-bypass-approvals-and-sandbox"],
            ("json", False): ["--dangerously-bypass-approvals-and-sandbox"],
        },
        False,
        {"terminal_launch_args": ["--dangerously-bypass-approvals-and-sandbox"]},
        True,
        id="codex-request-skip",
    ),
    pytest.param(
        "cursor-native",
        "yolo: false",
        {
            ("multipart", False): ["--yolo"],
            ("json", True): ["--yolo"],
            ("json", False): ["--yolo"],
        },
        False,
        {"terminal_launch_args": ["--yolo"]},
        True,
        id="cursor-request-skip",
    ),
    pytest.param("cursor", "permission_mode: ask", None, True, {}, False, id="cursor-sdk-ask"),
    pytest.param(
        "genie",
        "",
        PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"],
        True,
        {"terminal_launch_args": PERMISSION_LAUNCH_ARGS["genie"]["ask-for-approval"]},
        True,
        id="genie-request-ask",
    ),
    pytest.param(
        "claude-native",
        "permission_mode: default",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
            ("multipart", False): ["-c", 'approval_policy="never"'],
            ("json", True): ["-c", 'approval_policy="never"'],
            ("json", False): ["-c", 'approval_policy="never"'],
        },
        True,
        {"terminal_launch_args": ["-c", 'approval_policy="never"']},
        True,
        id="claude-config-args",
    ),
    pytest.param(
        "codex-native",
        "permission_mode: approve-for-me",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"],
            ("multipart", False): ["-c", 'approval_policy="never"'],
            ("json", True): ["-c", 'approval_policy="never"'],
            ("json", False): ["-c", 'approval_policy="never"'],
        },
        False,
        {"terminal_launch_args": ["-c", 'approval_policy="never"']},
        True,
        id="codex-config-skip",
    ),
    pytest.param(
        "claude-native",
        "permission_mode: default",
        {
            ("multipart", True): PERMISSION_LAUNCH_ARGS["claude-native"]["default"],
            ("multipart", False): ["--permission-mode", "bypassPermissions"],
        },
        False,
        {"permission_mode": "bypassPermissions"},
        True,
        id="request-skip-mode",
    ),
]


# Multipart and JSON creates gate on agent_scope_enabled and share the Pi check in
# require_agent_create_keeps_approval, so one transport covers these rows.
_NARROW_APPROVAL_CREATE_SETTINGS = {"pi-request-malformed": ({"flag-off", "agent"}, {"json"})}


def _approval_create_cases(*, refused: bool) -> list[Any]:
    cases = []
    controls = {"claude-spec-skip", "pi-verbose", "genie-default"}
    for setting in _APPROVAL_CREATE_SETTINGS:
        harness, config, expected_args, keeps_approval, options, role_refused = setting.values
        narrow_selection = _NARROW_APPROVAL_CREATE_SETTINGS.get(setting.id)
        for actor in (
            "agent",
            "agent-child",
            "role",
            "person",
            "project-off",
            "flag-off",
            "outside",
        ):
            selected = controls
            if actor in {"agent-child", "role"}:
                selected = controls | {
                    "claude-default",
                    "claude-sdk-default",
                    "claude-sdk-auto",
                    "cursor-default",
                    "cursor-sdk-unset",
                    "cursor-sdk-default",
                    "cursor-sdk-ask",
                    "genie-default",
                    "genie-request-ask",
                    "pi-default",
                    "pi-request-skip",
                }
            elif actor == "person":
                selected = controls | {
                    "genie-default",
                    "genie-request-ask",
                    "pi-default",
                    "pi-request-skip",
                }
            if narrow_selection is not None:
                if actor not in narrow_selection[0]:
                    continue
            elif actor != "agent" and setting.id not in selected:
                continue
            for path in ("multipart", "json"):
                if narrow_selection is not None and path not in narrow_selection[1]:
                    continue
                # JSON validates this request mode before the approval guard.
                if path == "json" and "permission_mode" in options:
                    continue
                expected_by_child = {}
                for child in (True, False):
                    active_agent = actor in {"agent", "agent-child"}
                    denied = (actor == "role" and role_refused) or (
                        active_agent
                        and (
                            not keeps_approval
                            or (
                                harness == "cursor-native"
                                and not config
                                and path == "multipart"
                                and child
                            )
                        )
                    )
                    if denied != refused:
                        continue
                    expected = (
                        expected_args.get((path, child))
                        if isinstance(expected_args, dict)
                        else expected_args
                    )
                    if harness == "genie" and actor == "person" and not child and not options:
                        expected = None
                    if harness == "pi-native":
                        if active_agent and (
                            not expected or expected[0] != "--omnigent-approval=ask"
                        ):
                            expected = ["--omnigent-approval=ask", *(expected or [])]
                        elif actor == "role":
                            expected = ["--omnigent-approval=ask"]
                    expected_by_child[child] = expected
                if expected_by_child:
                    cases.append(
                        pytest.param(
                            path,
                            harness,
                            config,
                            expected_by_child,
                            options,
                            actor,
                            tuple(expected_by_child),
                            id=f"{actor}-{setting.id}-{path}",
                        )
                    )
    return cases


@pytest_asyncio.fixture
async def approval_create(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    harness: str,
    settings: str,
    request_options: dict[str, Any],
    actor: str,
    children: tuple[bool, ...],
) -> tuple[Any, SqlAlchemyConversationStore, set[str], list[tuple[bool, httpx.Response]]]:
    agent_id = uuid.uuid4().hex
    executor = f"harness: {harness}\n    {settings}"
    monkeypatch.setitem(AGENT_SPECS, agent_id, ("approval-worker", executor))
    client = client_for("" if actor == "flag-off" else "factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=actor != "project-off")
    host_id = _online_host(client._transport.app, monkeypatch)
    source = _agent_in(db_uri, None if actor == "outside" else project_id, host_id=host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    if actor == "agent-child":
        source = _agent_in(
            db_uri, None, parent_session_id=source[ORCHESTRATION_SOURCE_HEADER], host_id=host_id
        )
    if actor == "role":
        conversations.set_labels(
            source[ORCHESTRATION_SOURCE_HEADER], {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}
        )
    headers = HEADERS if actor == "person" else source
    before = {row.id for row in conversations.list_conversations(limit=100, kind=None).data}
    responses = []
    for child in children:
        metadata = {"host_id": host_id, "workspace": "/work/agent"}
        if child:
            metadata["parent_session_id"] = source[ORCHESTRATION_SOURCE_HEADER]
        metadata.update(request_options)
        if path == "multipart" and "permission_mode" in request_options:
            metadata["terminal_launch_args"] = PERMISSION_LAUNCH_ARGS[harness][
                metadata.pop("permission_mode")
            ]
        request_headers = (
            {key: value for key, value in headers.items() if key != ORCHESTRATION_SOURCE_HEADER}
            if child or path == "multipart"
            else headers
        )
        if path == "multipart":
            response = await client.post(
                "/v1/sessions",
                data={"metadata": json.dumps(metadata)},
                files={
                    "bundle": (
                        "agent.tar.gz",
                        bundle_files({"config.yaml": _spec("approval-worker", executor)}),
                        "application/gzip",
                    )
                },
                headers=request_headers,
            )
        else:
            response = await client.post(
                "/v1/sessions", json={"agent_id": agent_id, **metadata}, headers=request_headers
            )
        responses.append((child, response))
    return client, conversations, before, responses


# Successful creates persist effective settings across actor and transport boundaries.
@pytest.mark.parametrize(
    ("path", "harness", "settings", "expected_args", "request_options", "actor", "children"),
    _approval_create_cases(refused=False),
)
async def test_factory_session_create_preserves_approval(
    approval_create: Any,
    expected_args: dict[bool, list[str] | None],
    actor: str,
    path: str,
    harness: str,
    settings: str,
    request_options: dict[str, Any],
    children: tuple[bool, ...],
) -> None:
    """Allowed creates persist launch args, role restrictions and Factory-off passthrough."""
    client, conversations, before, responses = approval_create
    created = set()
    for child, response in responses:
        assert response.status_code == 201, response.text
        body = response.json()
        saved = conversations.get_conversation(body.get("session_id") or body["id"])
        assert saved is not None and saved.terminal_launch_args == expected_args[child]
        created.add(saved.id)
        if actor == "role":
            assert saved.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
            if (
                path == "multipart"
                and not child
                and harness == "claude-native"
                and settings == "permission_mode: default"
                and not request_options
            ):
                descendant = await client.post(
                    "/v1/sessions",
                    data={"metadata": json.dumps({"parent_session_id": saved.id})},
                    files={
                        "bundle": (
                            "agent.tar.gz",
                            bundle_files({"config.yaml": _spec("worker", "harness: claude-sdk")}),
                            "application/gzip",
                        )
                    },
                    headers=HEADERS,
                )
                assert descendant.status_code == 400, descendant.text
                assert "skipping approval" in descendant.text
    assert {
        row.id for row in conversations.list_conversations(limit=100, kind=None).data
    } == before | created


# Refused creates leave no session behind, including an ordinary non-inheriting creator.
@pytest.mark.parametrize(
    ("path", "harness", "settings", "expected_args", "request_options", "actor", "children"),
    _approval_create_cases(refused=True),
)
async def test_factory_session_create_refuses_approval_changes(
    approval_create: Any,
    actor: str,
    expected_args: dict[bool, list[str] | None],
) -> None:
    """Unsafe effective settings are refused before persistence for both create formats."""
    _client, conversations, before, responses = approval_create
    for _child, response in responses:
        assert response.status_code == 400, response.text
        if actor in {"agent", "agent-child"}:
            assert response.json()["error"]["message"] == (
                "An agent can't start a session in a mode that skips approval; "
                "use an approval-asking mode such as ask or default."
            )
        else:
            assert (
                "skipping approval" in response.text
                or "skips approval" in response.text
                or "no explicit approval-asking default" in response.text
            )
    assert {
        row.id for row in conversations.list_conversations(limit=100, kind=None).data
    } == before


# Effective harnesses use their own defaults without importing another harness's skip mode.
@pytest.mark.parametrize(
    ("spec_harness", "override", "status"),
    [
        ("claude-sdk", "claude-native", 201),
        ("claude-sdk", "codex-native", 201),
        ("claude-sdk", "cursor-native", 201),
        ("claude-native", "claude-sdk", 400),
    ],
)
async def test_factory_native_override_keeps_its_own_permission_default(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    spec_harness: str,
    override: str,
    status: int,
) -> None:
    agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS,
        agent_id,
        ("approval-worker", f"harness: {spec_harness}\n    permission_mode: bypassPermissions"),
    )
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    host_id = _online_host(client._transport.app, monkeypatch)
    headers = _agent_in(db_uri, project_id, host_id=host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = conversations.list_conversations(limit=100, kind=None).data
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent_id,
            "harness_override": override,
            "host_id": host_id,
            "workspace": "/work/agent",
        },
        headers=headers,
    )
    assert response.status_code == status, response.text
    if status == 400:
        assert response.json()["error"]["message"].startswith("An agent can't start")
        assert conversations.list_conversations(limit=100, kind=None).data == before
    else:
        saved = conversations.get_conversation(response.json()["id"])
        assert saved is not None and saved.harness_override == override
        assert saved.parent_conversation_id is None
        assert saved.terminal_launch_args is None
        assert "omnigent.claude_native.permission_mode" not in saved.labels
        assert "omnigent.claude_native.launch_permission_mode" not in saved.labels


# Both create formats check the normalized spec mode before persistence.
@pytest.mark.parametrize(
    ("path", "harness", "mode", "status"),
    [
        ("json", "cursor", " auto ", 400),
        ("multipart", "cursor", " bypassPermissions ", 400),
        ("multipart", "claude-sdk", " default ", 400),
    ],
)
async def test_factory_session_create_checks_normalized_permission_modes(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    harness: str,
    mode: str,
    status: int,
) -> None:
    """Create validation follows the worker's permission-mode spelling rules."""
    from tests._helpers.session import post_session_bundle

    executor = f"harness: {harness}\n    permission_mode: {json.dumps(mode)}"
    agent_id = uuid.uuid4().hex
    monkeypatch.setitem(AGENT_SPECS, agent_id, ("approval-worker", executor))
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    host_id = _online_host(client._transport.app, monkeypatch)
    source = _agent_in(db_uri, project_id, host_id=host_id)
    metadata = {
        "host_id": host_id,
        "workspace": "/work/agent",
        "parent_session_id": source[ORCHESTRATION_SOURCE_HEADER],
    }
    headers = {key: value for key, value in source.items() if key != ORCHESTRATION_SOURCE_HEADER}
    conversations = SqlAlchemyConversationStore(db_uri)
    before = conversations.list_conversations(limit=100, kind=None).data
    if path == "json":
        response = await client.post(
            "/v1/sessions", json={"agent_id": agent_id, **metadata}, headers=headers
        )
    else:
        response = await post_session_bundle(
            client.post,
            "/v1/sessions",
            bundle_files({"config.yaml": _spec("approval-worker", executor)}),
            metadata=metadata,
            headers=headers,
        )
    assert response.status_code == status, response.text
    if status == 400:
        if harness == "claude-sdk":
            assert "Unrecognized permission_mode" in response.text
            assert "without surrounding whitespace" in response.text
        else:
            assert "skips approval" in response.text
        assert conversations.list_conversations(limit=100, kind=None).data == before
    else:
        assert conversations.get_conversation(response.json()["id"]) is not None


# Padded body choices and permission labels are refused without changing stored settings.
@pytest.mark.parametrize("operation", ["create-body", "patch-body", "patch-label"])
async def test_factory_session_edit_checks_normalized_permission_label(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """An agent's padded permission choice retains the approval guard and stored settings."""
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    target = conversations.create_conversation(
        agent_id=NATIVE_AGENT_ID, project_id=project_id, harness_override="claude-native"
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
    host_id = _online_host(client._transport.app, monkeypatch)
    headers = _agent_in(db_uri, project_id, host_id=host_id)
    if operation == "create-body":
        before = conversations.list_conversations(limit=100, kind=None).data
        response = await client.post(
            "/v1/sessions",
            json={
                "agent_id": NATIVE_AGENT_ID,
                "permission_mode": " default ",
                "host_id": host_id,
                "workspace": "/work/agent",
            },
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert "is not a mode" in response.text
        assert conversations.list_conversations(limit=100, kind=None).data == before
    else:
        edit = (
            {"permission_mode": " default "}
            if operation == "patch-body"
            else {"labels": {"omnigent.claude_native.permission_mode": " bypassPermissions "}}
        )
        response = await client.patch(f"/v1/sessions/{target.id}", json=edit, headers=headers)
        assert response.status_code == 400, response.text
        assert "Unrecognized permission_mode" in response.text
        assert "without surrounding whitespace" in response.text
        assert conversations.get_conversation(target.id) == target


async def test_role_session_edit_checks_exact_permission_mode(
    client_for: Any, db_uri: str
) -> None:
    """Role edits explain padded values using the refusal's permission-mode rules."""
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    target = conversations.create_conversation(
        agent_id=NATIVE_AGENT_ID,
        project_id=project_id,
        harness_override="cursor",
        labels={ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"},
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
    response = await client.patch(
        f"/v1/sessions/{target.id}", json={"permission_mode": " ask "}, headers=HEADERS
    )
    assert response.status_code == 400, response.text
    assert "Unrecognized permission_mode" in response.text
    assert "without surrounding whitespace" in response.text
    assert conversations.get_conversation(target.id) == target


# Cross-host creates distinguish inherited restrictions from an ordinary creator's guard.
@pytest.mark.parametrize("mode", ["bypassPermissions", "plan", "worker-spec-skip"])
async def test_factory_create_on_another_users_host_preserves_approval(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """Moving between the owner's hosts preserves Factory approval requirements."""
    from tests.server.routes.test_factory_identity_routes import _alice_host

    worker_id = NATIVE_AGENT_ID
    if mode == "worker-spec-skip":
        worker_id = uuid.uuid4().hex
        monkeypatch.setitem(
            AGENT_SPECS,
            worker_id,
            ("approval-worker", "harness: claude-native\n    permission_mode: bypassPermissions"),
        )
    client = client_for("factory,scripted_sessions")
    app = client._transport.app
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    creator_host_id = _online_host(app, monkeypatch)
    launch_args = PERMISSION_LAUNCH_ARGS["claude-native"][
        "plan" if mode == "worker-spec-skip" else mode
    ]
    source = _agent_in(
        db_uri,
        project_id,
        host_id=creator_host_id,
        agent_id=NATIVE_AGENT_ID,
        launch_args=launch_args,
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    before = {row.id for row in conversations.list_conversations(limit=100, kind=None).data}
    async with _alice_host(app, db_uri) as (host_id, _worktrees):
        assert host_id != creator_host_id
        response = await client.post(
            "/v1/sessions/orchestrated/host",
            json={"agent_id": worker_id, "host_id": host_id, "workspace": "/work/child"},
            headers=source,
        )
    after = {row.id for row in conversations.list_conversations(limit=100, kind=None).data}
    if mode == "worker-spec-skip":
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == (
            "An agent can't start a session in a mode that skips approval; "
            "use an approval-asking mode such as ask or default."
        )
        assert after == before
    elif mode == "bypassPermissions":
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == (
            "An identity's session can't start in a mode that skips approval"
        )
        assert after == before
    else:
        assert response.status_code == 201, response.text
        saved = conversations.get_conversation(response.json()["id"])
        assert saved is not None and saved.terminal_launch_args == launch_args
        assert (saved.host_id, saved.project_id) == (host_id, project_id)
        assert after == before | {saved.id}


# An agent's skip-mode edits are refused outside role sessions too.
@pytest.mark.parametrize(
    ("actor", "operation"),
    [
        ("agent", "session-edit"),
        ("agent-child", "session-edit"),
        ("agent-child", "automation-create"),
        ("agent-child", "automation-patch"),
        ("person", "session-edit"),
        ("agent-factory-off", "session-edit"),
        ("agent", "pi-edit"),
        ("agent-child", "pi-edit"),
        ("person", "pi-edit"),
        ("agent-factory-off", "pi-edit"),
    ],
)
async def test_an_agent_in_factory_never_sets_a_mode_that_skips_approval(
    client_for: Any, db_uri: str, actor: str, operation: str
) -> None:
    """An agent filed in a Factory project can't select a mode that skips approval."""
    is_automation = operation.startswith("automation-")
    client = client_for(
        "factory",
        scheduled_tasks=SqlAlchemyScheduledTaskStore(db_uri) if is_automation else None,
    )
    project_id, _ = await _project_with_identity(
        client, db_uri, factory_on=actor != "agent-factory-off"
    )
    target = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Ordinary",
        agent_id=NATIVE_AGENT_ID if is_automation else IDENTITY_AGENT_ID,
        project_id=project_id,
        harness_override=(
            "pi-native"
            if operation == "pi-edit"
            else "claude-native"
            if is_automation
            else "codex-native"
        ),
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
    headers = HEADERS if actor == "person" else _agent_in(db_uri, project_id)
    refused = actor.startswith("agent") and actor != "agent-factory-off"
    if actor == "agent-child":
        # Filed only through its parent, with no project of its own.
        parent = headers[ORCHESTRATION_SOURCE_HEADER]
        headers = _agent_in(db_uri, project_id, parent_session_id=parent)
        SqlAlchemyConversationStore(db_uri).set_conversation_project(
            headers[ORCHESTRATION_SOURCE_HEADER], None
        )
    if is_automation:
        automation = {
            "name": "Daily check",
            "prompt": "Check progress",
            "rrule": "FREQ=DAILY;BYHOUR=9",
            "agent_id": NATIVE_AGENT_ID,
            "session_mode": "continue",
            "session_id": target.id,
        }
        skip_mode = {"permission_mode": "bypassPermissions"}
        if operation == "automation-create":
            response = await client.post(
                "/v1/scheduled-tasks", json={**automation, **skip_mode}, headers=headers
            )
        else:
            created = await client.post(
                "/v1/scheduled-tasks",
                json={**automation, "permission_mode": "default"},
                headers=headers,
            )
            assert created.status_code == 200, created.text
            response = await client.patch(
                f"/v1/scheduled-tasks/{created.json()['id']}", json=skip_mode, headers=headers
            )
        assert response.status_code == 400, response.text
        assert "An agent can't set an automation to a mode that skips approval" in response.text
        return
    conversations = SqlAlchemyConversationStore(db_uri)
    if operation == "pi-edit":
        for args, safe_args in [
            (["--verbose"], ["--omnigent-approval=ask", "--verbose"]),
            (["--omnigent-approval=never"], None),
        ]:
            before = conversations.get_conversation(target.id)
            response = await client.patch(
                f"/v1/sessions/{target.id}", json={"terminal_launch_args": args}, headers=headers
            )
            if refused and safe_args is None:
                assert response.status_code == 400, response.text
                assert response.json()["error"]["message"] == (
                    "An agent can't switch a session to a mode that skips approval; "
                    "use an approval-asking mode such as ask or default."
                )
                assert conversations.get_conversation(target.id) == before
            else:
                assert response.status_code == 200, response.text
                saved = conversations.get_conversation(target.id)
                assert saved is not None
                assert saved.terminal_launch_args == (safe_args if refused else args)
        return
    for edit in [*APPROVAL_SKIPPING_EDITS, *CODEX_NEVER_ASK_EDITS]:
        before = conversations.get_conversation(target.id)
        response = await client.patch(f"/v1/sessions/{target.id}", json=edit, headers=headers)
        if refused:
            assert response.status_code == 400, (edit, response.text)
            assert "skips approval" in response.text, (edit, response.text)
            assert conversations.get_conversation(target.id) == before
        else:
            expected_status = 400 if "permission_mode" in edit or "approval_mode" in edit else 200
            assert response.status_code == expected_status, (edit, response.text)
            assert "skips approval" not in response.text, (edit, response.text)
            saved = conversations.get_conversation(target.id)
            assert saved is not None and before is not None
            if expected_status == 400:
                assert saved == before
            else:
                assert saved.terminal_launch_args == edit.get(
                    "terminal_launch_args", before.terminal_launch_args
                )
                # A person's launch-args edit records the mode it chose as the launch memory.
                launch_key = "omnigent.claude_native.launch_permission_mode"
                labels = dict(saved.labels)
                remembered = labels.pop(launch_key, None)
                expected = {**before.labels, **edit.get("labels", {})}
                expected.pop(launch_key, None)
                assert labels == expected
                # An empty memory records an owner edit that picked no mode.
                assert (remembered or None) in (
                    None,
                    claude_launch_permission_mode(saved.terminal_launch_args),
                )
    if refused:
        # Launch args are bounded before any check scans them.
        oversized = ["--dangerously-skip-permissions"] * 257
        response = await client.patch(
            f"/v1/sessions/{target.id}", json={"terminal_launch_args": oversized}, headers=headers
        )
        assert response.status_code == 400 and "exceeds" in response.text, response.text
    else:
        # The controls still save a raw skip flag, as they do today.
        saved = SqlAlchemyConversationStore(db_uri).get_conversation(target.id)
        assert saved is not None and saved.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1"


async def test_factory_pi_session_args_resend_keeps_one_approval_flag(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    conversations = SqlAlchemyConversationStore(db_uri)
    target = conversations.create_conversation(
        agent_id=IDENTITY_AGENT_ID, project_id=project_id, harness_override="pi-native"
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
    headers = _agent_in(db_uri, project_id)
    args = ["--verbose"]
    for _ in range(2):
        response = await client.patch(
            f"/v1/sessions/{target.id}", json={"terminal_launch_args": args}, headers=headers
        )
        assert response.status_code == 200, response.text
        saved = conversations.get_conversation(target.id)
        assert saved is not None and saved.terminal_launch_args is not None
        args = saved.terminal_launch_args
    assert args[0] == "--omnigent-approval=ask"
    assert args.count("--omnigent-approval=ask") == 1


# Create and edit both refuse negation without changing persistent state.
@pytest.mark.parametrize("operation", ["create", "patch"])
async def test_factory_pi_session_refuses_negated_approval(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    args = ["--no-omnigent-approval"]
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    host_id = _online_host(client._transport.app, monkeypatch) if operation == "create" else None
    headers = _agent_in(db_uri, project_id, host_id=host_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    if operation == "create":
        before = conversations.list_conversations(limit=100, kind=None).data
        response = await client.post(
            "/v1/sessions",
            json={
                "agent_id": NATIVE_AGENT_ID,
                "harness_override": "pi-native",
                "terminal_launch_args": args,
            },
            headers=headers,
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == (
            "An agent can't start a session in a mode that skips approval; "
            "use an approval-asking mode such as ask or default."
        )
        assert conversations.list_conversations(limit=100, kind=None).data == before
    else:
        target = conversations.create_conversation(
            agent_id=IDENTITY_AGENT_ID, project_id=project_id, harness_override="pi-native"
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
        response = await client.patch(
            f"/v1/sessions/{target.id}", json={"terminal_launch_args": args}, headers=headers
        )
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == (
            "An agent can't switch a session to a mode that skips approval; "
            "use an approval-asking mode such as ask or default."
        )
        assert conversations.get_conversation(target.id) == target


async def test_an_agent_cannot_skip_approval_through_a_spelling_of_an_owner_label(
    client_for: Any, db_uri: str
) -> None:
    """An agent's owner-label edit that skips approval is refused under any key spelling the
    database folds onto the canonical key, as the canonical key itself is."""
    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    target = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Ordinary",
        agent_id=IDENTITY_AGENT_ID,
        project_id=project_id,
        harness_override="codex-native",
    )
    SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
    headers = _agent_in(db_uri, project_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    before = conversations.get_conversation(target.id)
    for edit in OWNER_LABEL_SPELLING_EDITS:
        refused = await client.patch(f"/v1/sessions/{target.id}", json=edit, headers=headers)
        assert refused.status_code == 400, (edit, refused.text)
        assert "skips approval" in refused.text, (edit, refused.text)
    assert conversations.get_conversation(target.id) == before


@pytest.mark.parametrize(
    "launch_args",
    [["-p", "hi"], ["-c", "network.enabled=true", "-a", "never"]],
    ids=["profile", "config"],
)
async def test_factory_agent_interprets_profile_arguments_for_the_targets_harness(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, launch_args: list[str]
) -> None:
    import tomlkit

    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    headers = _agent_in(db_uri, project_id)
    conversations = SqlAlchemyConversationStore(db_uri)
    parse_loops = []
    parse = tomlkit.parse

    def record_parse(*args: Any, **kwargs: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            parse_loops.append(False)
        else:
            parse_loops.append(True)
        return parse(*args, **kwargs)

    monkeypatch.setattr(tomlkit, "parse", record_parse)
    for harness, expected_status in ((None, 200), ("claude-native", 200), ("codex-native", 400)):
        target = conversations.create_conversation(
            agent_id=NATIVE_AGENT_ID, project_id=project_id, harness_override=harness
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, target.id, LEVEL_OWNER)
        response = await client.patch(
            f"/v1/sessions/{target.id}",
            json={"terminal_launch_args": launch_args},
            headers=headers,
        )
        assert response.status_code == expected_status, response.text
        saved = conversations.get_conversation(target.id)
        assert saved is not None
        assert saved.terminal_launch_args == (launch_args if expected_status == 200 else None)
    if launch_args[0] == "-c":
        assert parse_loops == [False, False, False]


@pytest.mark.parametrize(
    ("mode", "path"),
    [
        ("plan", "json"),
        ("read-only", "json"),
        ("default", "json"),
        pytest.param(None, "json", id="unlabeled"),
        ("stale-wrapper", "json"),
        ("stale-wrapper", "bundle"),
        ("client-wrapper", "json"),
        ("client-wrapper", "named"),
        ("client-wrapper", "bundle"),
        ("same-name", "json"),
        ("claude-auto", "bundle"),
        ("claude-auto", "named"),
        ("role-auto", "json"),
        ("auto", "named"),
        ("sdk-named", "bundle"),
        ("approve-for-me", "json"),
        ("codex-profile", "json"),
        ("codex-profile", "named"),
        *[
            (parent, path)
            for parent in ("codex-wrapper", "codex-override", "claude-wrapper", "claude-override")
            for path in ("json", "bundle", "named")
        ],
    ],
)
async def test_factory_child_keeps_default_when_parent_mode_is_not_inherited(
    client_for: Any, db_uri: str, mode: str | None, path: str
) -> None:
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle
    from tests.server.integration.test_session_orchestration import _upload_native_worker

    client = client_for("factory")
    client.headers.update(HEADERS)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    parent_agent_id = NATIVE_AGENT_ID
    child_harness = "claude-native"
    launch_args = None
    native_parent = None
    if mode in ("codex-wrapper", "codex-override", "client-wrapper"):
        native_parent = CODEX_NATIVE_CODING_AGENT
    elif mode in ("claude-wrapper", "claude-override", "claude-auto"):
        native_parent = CLAUDE_NATIVE_CODING_AGENT
        child_harness = "codex-native"
    elif mode in ("role-auto", "auto", "sdk-named"):
        native_parent = CLAUDE_NATIVE_CODING_AGENT
    elif mode in ("approve-for-me", "codex-profile"):
        native_parent = CODEX_NATIVE_CODING_AGENT
        child_harness = "codex-native"
    if mode == "sdk-named":
        bundle = bundle_files(
            {
                "config.yaml": _spec("native-parent", "harness: claude-native", ("sdk_parent",)),
                "agents/sdk_parent/config.yaml": (
                    b"spec_version: 1\nname: sdk_parent\nexecutor:\n  type: claude_sdk\n"
                ),
            }
        )
        uploaded = await post_session_bundle(client.post, "/v1/sessions", bundle)
        assert uploaded.status_code == 201, uploaded.text
        parent_agent_id = uploaded.json()["agent_id"]
    elif native_parent is not None:
        parent_agent_id = await _upload_native_worker(
            client,
            harness=native_parent.harness,
            sub_agents=[{"name": "worker", "executor": {"config": {"harness": child_harness}}}],
        )
        if mode in ("claude-auto", "role-auto", "auto"):
            launch_args = PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
        elif mode == "approve-for-me":
            launch_args = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
        elif mode == "codex-profile":
            # A file profile can hold any policy, so it is an explicit choice no preset names.
            launch_args = ["--profile", "restricted"]
    elif mode == "read-only":
        parent_agent_id = await _upload_native_worker(client)
        launch_args = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
    elif mode == "stale-wrapper":
        # An explicit spec mode would mask a wrapper-only match on the overridden child.
        parent_agent_id = await _upload_native_worker(client, harness="claude-sdk")
    elif mode == "same-name":
        bundle = build_agent_bundle(
            CLAUDE_NATIVE_AGENT_NAME, executor={"config": {"harness": "claude-sdk"}}
        )
        uploaded = await post_session_bundle(client.post, "/v1/sessions", bundle)
        assert uploaded.status_code == 201, uploaded.text
        parent_agent_id = uploaded.json()["agent_id"]
    elif mode is not None:
        launch_args = PERMISSION_LAUNCH_ARGS["claude-native"][mode]
    if mode == "stale-wrapper":
        created_parent = await client.post(
            "/v1/sessions",
            json={
                "project_id": project_id,
                "agent_id": parent_agent_id,
                "labels": {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_CODING_AGENT.wrapper_label},
            },
        )
        assert created_parent.status_code == 201, created_parent.text
        parent = created_parent.json()["id"]
        assert (
            created_parent.json()["labels"][WRAPPER_LABEL_KEY]
            == CLAUDE_NATIVE_CODING_AGENT.wrapper_label
        )
    else:
        parent = _agent_in(
            db_uri,
            project_id,
            agent_id=parent_agent_id,
            launch_args=launch_args,
            sub_agent_name="sdk_parent" if mode == "sdk-named" else None,
        )[ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    if native_parent is not None:
        store.set_labels(parent, native_parent.presentation_labels)
        if mode in ("codex-override", "claude-override"):
            store.update_conversation(parent, harness_override=native_parent.harness)
    if mode == "role-auto":
        store.set_labels(parent, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
    if mode == "client-wrapper":
        # A legacy client can advertise the child's wrapper on a Codex parent.
        labels = {WRAPPER_LABEL_KEY: CLAUDE_NATIVE_CODING_AGENT.wrapper_label}
        patched = await client.patch(f"/v1/sessions/{parent}", json={"labels": labels})
        assert patched.status_code == 200, patched.text
        assert patched.json()["labels"][WRAPPER_LABEL_KEY] == labels[WRAPPER_LABEL_KEY]
    if mode == "same-name":
        store.set_labels(parent, CLAUDE_NATIVE_CODING_AGENT.presentation_labels)
    if mode == "plan":
        # A live switch takes precedence over the earlier automatic launch.
        store.update_conversation(parent, terminal_launch_args=["--permission-mode", "auto"])
        store.set_labels(parent, {"omnigent.claude_native.permission_mode": "plan"})
    with recorded_statements(db_uri) as statements:
        if path == "bundle":
            bundle = build_agent_bundle("worker", executor={"config": {"harness": child_harness}})
            created = await post_session_bundle(
                client.post, "/v1/sessions", bundle, metadata={"parent_session_id": parent}
            )
        else:
            body = {"agent_id": NATIVE_AGENT_ID, "parent_session_id": parent}
            if path == "named":
                body.update(agent_id=parent_agent_id, sub_agent_name="worker")
            elif native_parent is not None or mode in ("same-name", "stale-wrapper"):
                body.update(agent_id=parent_agent_id, harness_override=child_harness)
            created = await client.post("/v1/sessions", json=body)
    assert created.status_code == 201, created.text
    child = store.get_conversation(created.json()["session_id" if path == "bundle" else "id"])
    assert child is not None
    if mode == "approve-for-me":
        assert child.terminal_launch_args == PERMISSION_LAUNCH_ARGS[child_harness][mode]
    elif mode is None or mode in ("role-auto", "auto"):
        # A matching bound spec is sufficient without a presentation label.
        assert child.terminal_launch_args == PERMISSION_LAUNCH_ARGS[child_harness]["auto"]
    elif child_harness == "codex-native" and path != "json":
        assert (
            child.terminal_launch_args
            == PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]
        )
    else:
        assert child.terminal_launch_args is None
    if mode == "same-name":
        assert sum("FROM agents" in sql for sql in statements) == 2
        assert not any("FROM projects" in sql for sql in statements)


@pytest.mark.parametrize(
    ("harness", "config", "role_copy", "expected"),
    [
        ("claude-native", {"permission_mode": "plan"}, False, "plan"),
        ("claude-native", {"permission_mode": "plan"}, True, "plan"),
        ("claude-native", {"permission_mode": "bypassPermissions"}, False, "auto"),
        ("codex-native", {"yolo": True}, False, "approve-for-me"),
        ("codex-native", {"permission_mode": "plan"}, False, "approve-for-me"),
        ("codex-native", {"exec_mode": "full-access"}, False, "approve-for-me"),
        ("codex-native", {"exec_mode": "read-only"}, False, "read-only"),
    ],
)
async def test_factory_scheduled_run_keeps_agent_permission_mode(
    client_for: Any,
    db_uri: str,
    harness: str,
    config: dict[str, Any],
    role_copy: bool,
    expected: str,
) -> None:
    from omnigent.entities import NewConversationItem
    from omnigent.server.scheduled import fire
    from tests.server.integration.test_session_orchestration import _upload_native_worker
    from tests.server.scheduled.test_fire import FakeScheduledTaskStore, _deps, _task

    client = client_for("factory")
    client.headers.update(HEADERS)
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    agent_id = await _upload_native_worker(client, harness=harness, **config)
    state = client._transport.app.state
    factory = state.factory
    conversations = factory.conversation_store
    source_id = None
    if role_copy:
        source_id = conversations.create_conversation(
            agent_id=agent_id,
            project_id=project_id,
            labels={ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"},
        ).id
        conversations.append(
            source_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_done",
                    data=MessageData(
                        role="assistant",
                        content=[{"type": "output_text", "text": "Done"}],
                        agent="claude-native",
                    ),
                )
            ],
        )
    task = _task(
        user_id=ALICE,
        agent_id=agent_id,
        project_id=project_id,
        host_id=uuid.uuid4().hex,
        permission_mode=None,
        source_session_id=source_id,
    )
    deps = _deps(
        FakeScheduledTaskStore(),
        app_state=state,
        agent_store=factory.agent_store,
        agent_cache=factory.agent_cache,
        conversation_store=conversations,
        project_store=SqlAlchemyProjectStore(db_uri),
    )
    run = await fire._create_session(deps, task, labels=fire._session_labels(task), workflow=None)
    saved = conversations.get_conversation(run.id)
    assert saved is not None and saved.project_id == project_id
    assert saved.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][expected]


@pytest.mark.parametrize("path", ["json", "bundle"])
@pytest.mark.parametrize("state", ["owner-off", "project-off", "unfiled", "active"])
async def test_factory_worker_checks_owner_before_loading_a_different_parent_agent(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, path: str, state: str
) -> None:
    from unittest.mock import Mock

    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle

    client = client_for("factory")
    client.headers.update(HEADERS)
    project_id = None
    if state != "unfiled":
        project_id, _ = await _project_with_identity(
            client, db_uri, factory_on=state != "project-off"
        )
    parent = _agent_in(db_uri, project_id, agent_id=NATIVE_AGENT_ID)[ORCHESTRATION_SOURCE_HEADER]
    factory = client._transport.app.state.factory
    store = factory.conversation_store
    active = state == "active"
    monkeypatch.setattr(
        factory, "_enabled_for", lambda owner: state != "owner-off" and owner == ALICE
    )
    factory.agent_cache.evict(NATIVE_AGENT_ID)
    load_spec = Mock(wraps=factory.agent_cache.load_spec)
    read = Mock(wraps=factory.artifact_store.get)
    monkeypatch.setattr(factory.agent_cache, "load_spec", load_spec)
    monkeypatch.setattr(factory.artifact_store, "get", read)
    with recorded_statements(db_uri) as statements:
        if path == "bundle":
            created = await post_session_bundle(
                client.post,
                "/v1/sessions",
                build_agent_bundle("worker", executor={"config": {"harness": "claude-native"}}),
                metadata={"parent_session_id": parent},
            )
        else:
            created = await client.post(
                "/v1/sessions",
                json={"agent_id": NATIVE_PARENT_AGENT_ID, "parent_session_id": parent},
            )
    assert created.status_code == 201, created.text
    child = store.get_conversation(created.json()["session_id" if path == "bundle" else "id"])
    assert child is not None and child.agent_id != NATIVE_AGENT_ID
    spec_ids = [call.args[0] for call in load_spec.call_args_list]
    artifact_keys = [call.args[0] for call in read.call_args_list]
    assert spec_ids.count(NATIVE_AGENT_ID) == int(active)
    assert artifact_keys.count(f"{NATIVE_AGENT_ID}/bundle") == int(active)
    assert sum("FROM project_identities" in sql for sql in statements) == int(active)
    if state == "unfiled":
        assert not any("FROM projects" in sql for sql in statements)
    if path == "bundle":
        assert sum("LEFT OUTER JOIN agents" in sql for sql in statements) == 1
        assert not any("FROM agents" in sql for sql in statements)
    else:
        assert sum("FROM agents" in sql for sql in statements) == 2 + int(active)
    expected = PERMISSION_LAUNCH_ARGS["claude-native"]["auto"] if active else None
    assert child.terminal_launch_args == expected


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("claude-bundle", "auto"),
        ("auto", "ask-for-approval"),
        ("approve-for-me", "approve-for-me"),
        ("named-approve-for-me", "approve-for-me"),
        ("custom-codex-to-claude", "auto"),
        ("plan", "ask-for-approval"),
        ("role-plan", "ask-for-approval"),
        ("owner-off", None),
        ("project-off", None),
        ("collaborator", "approve-for-me"),
        ("direct-grant", "approve-for-me"),
        ("direct-grant-owner-off", None),
        ("direct-grant-collaborator-only", None),
        ("direct-grant-globally-off", None),
    ],
)
async def test_uploaded_child_uses_the_project_owners_factory_flag(
    client_for: Any,
    db_uri: str,
    scenario: str,
    expected: str | None,
) -> None:
    from tests._helpers.session import post_session_bundle
    from tests.server.helpers import build_agent_bundle
    from tests.server.integration.test_session_orchestration import _upload_native_worker

    globally_off = scenario == "direct-grant-globally-off"
    enabled_users = {ALICE}
    if scenario == "direct-grant-collaborator-only":
        enabled_users = {BOB}
    elif globally_off or scenario.endswith("owner-off"):
        enabled_users = set()

    class OwnerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return user_id in enabled_users if feature is Feature.FACTORY else False

    client = client_for("" if globally_off else OwnerFlags())
    project_id, identity_id = await _project_with_identity(
        client, db_uri, factory_on=scenario != "project-off"
    )
    direct_grant = scenario.startswith("direct-grant")
    collaborator = scenario == "collaborator" or direct_grant
    if scenario == "collaborator":
        _share(db_uri, project_id, LEVEL_EDIT)
    client.headers.update(AS_BOB if collaborator else HEADERS)
    agent_id = NATIVE_AGENT_ID
    parent_args = (
        None if collaborator or scenario == "claude-bundle" else ["--permission-mode", "plan"]
    )
    if scenario == "auto":
        parent_args = PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
    elif scenario in ("approve-for-me", "named-approve-for-me", "custom-codex-to-claude"):
        agent_id = (
            NATIVE_PARENT_AGENT_ID
            if scenario == "named-approve-for-me"
            else await _upload_native_worker(client)
        )
        parent_args = PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"]
    parent = _agent_in(
        db_uri,
        project_id,
        agent_id=agent_id,
        launch_args=parent_args,
        sub_agent_name="default_native" if scenario == "named-approve-for-me" else None,
    )[ORCHESTRATION_SOURCE_HEADER]
    store = SqlAlchemyConversationStore(db_uri)
    if direct_grant:
        SqlAlchemyPermissionStore(db_uri).grant(BOB, parent, LEVEL_EDIT)
    if scenario == "role-plan":
        store.set_labels(parent, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
    harness = (
        "claude-native"
        if scenario in ("claude-bundle", "custom-codex-to-claude")
        else "codex-native"
    )
    if scenario == "claude-bundle":
        # A stale presentation label cannot veto the verified Claude harness.
        store.set_labels(parent, CODEX_NATIVE_CODING_AGENT.presentation_labels)
    elif scenario in ("approve-for-me", "named-approve-for-me"):
        store.set_labels(parent, CODEX_NATIVE_CODING_AGENT.presentation_labels)
    elif collaborator:
        store.update_conversation(parent, harness_override="codex-native")
    if scenario == "custom-codex-to-claude":
        parent_session = store.get_conversation(parent)
        assert parent_session is not None and WRAPPER_LABEL_KEY not in parent_session.labels
    bundle = build_agent_bundle("worker", executor={"config": {"harness": harness}})
    metadata = {"parent_session_id": parent}
    with recorded_statements(db_uri) as statements:
        uploaded = await post_session_bundle(
            client.post, "/v1/sessions", bundle, metadata=metadata
        )
    if scenario == "direct-grant":
        assert uploaded.status_code == 404, uploaded.text
        return
    assert uploaded.status_code == 201, uploaded.text
    child = store.get_conversation(uploaded.json()["session_id"])
    assert child is not None
    assert child.terminal_launch_args == (
        PERMISSION_LAUNCH_ARGS[harness][expected]
        if expected
        else ["--dangerously-bypass-approvals-and-sandbox"]
    )
    if scenario in ("claude-bundle", "approve-for-me"):
        assert _application_statement_count(statements) == 24
    if scenario in ("claude-bundle", "approve-for-me", "custom-codex-to-claude"):
        assert (
            sum(
                "FROM omnigent_conversation_metadata LEFT OUTER JOIN agents" in sql
                for sql in statements
            )
            == 1
        )
        assert not any("FROM agents" in sql for sql in statements)
    if direct_grant:
        # With Factory on for the deployment, the stale grant's check reads the project once to
        # learn its owner's flag, apart from the runtime's own read.
        assert sum("FROM projects" in sql for sql in statements) == (0 if globally_off else 2)
        assert sum("FROM project_identities" in sql for sql in statements) == int(
            scenario == "direct-grant"
        )
        if globally_off:
            assert _application_statement_count(statements) == 21
        assert SqlAlchemyPermissionStore(db_uri).revoke(BOB, parent)
        refused = await post_session_bundle(client.post, "/v1/sessions", bundle, metadata=metadata)
        assert refused.status_code == 404, refused.text


async def test_unfiled_creator_permission_inheritance_reuses_resolved_lineage(
    client_for: Any, db_uri: str
) -> None:
    from omnigent.host.frames import HostRunnerStatusFrame, decode_host_frame
    from tests.server.helpers import register_test_runner
    from tests.server.integration.test_session_orchestration import (
        _answer_workspace_and_launch,
        _upload_native_worker,
    )
    from tests.server.integration.test_sessions_permissions import _register_online_host

    client = client_for("factory")
    client.headers.update(HEADERS)
    agent_id = await _upload_native_worker(client)
    expected_args = PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"]
    conversations = SqlAlchemyConversationStore(db_uri)
    ancestors = []
    parent_id = None
    for _ in range(5):
        parent = conversations.create_conversation(
            agent_id=agent_id, parent_conversation_id=parent_id
        )
        ancestors.append(parent.id)
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, parent.id, LEVEL_OWNER)
        parent_id = parent.id
    app = client._transport.app
    host_id = uuid.uuid4().hex
    _register_online_host(app, host_id, ALICE)
    connection = app.state.host_registry.get(host_id)

    async def answer_host() -> None:
        while True:
            outgoing = await connection.outbound_queue.get()
            assert outgoing is not None
            frame = decode_host_frame(outgoing.data)
            if isinstance(frame, HostRunnerStatusFrame):
                register_test_runner(app, frame.runner_id, owner=ALICE)
                connection.pending_runner_status[frame.request_id].set_result({"status": "alive"})
            else:
                _answer_workspace_and_launch(connection, outgoing.data)

    headers = _agent_in(
        db_uri,
        None,
        host_id=host_id,
        agent_id=agent_id,
        launch_args=expected_args,
        parent_session_id=parent_id,
    )
    ancestor_reads = []

    def record_ancestor_read(_conn, _cursor, statement, parameters, *_args):
        if "FROM conversations" in statement and "conversations.id =" in statement:
            ancestor_reads.extend(
                bytes(value).hex()
                for value in parameters
                if isinstance(value, (bytes, memoryview)) and bytes(value).hex() in ancestors
            )

    engine = conversations._engine
    sa.event.listen(engine, "before_cursor_execute", record_ancestor_read)
    host = asyncio.create_task(answer_host())
    try:
        created = await client.post(
            "/v1/sessions/orchestrated",
            json={"agent_id": agent_id},
            headers=headers,
        )
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_ancestor_read)
        host.cancel()
        await asyncio.gather(host, return_exceptions=True)
    assert created.status_code == 201, created.text
    worker = conversations.get_conversation(created.json()["id"])
    assert worker is not None
    assert worker.terminal_launch_args == expected_args
    # Ownership and snapshot checks remain; inheritance reuses the scoped lineage.
    assert len(ancestor_reads) == 23, ancestor_reads


@pytest.mark.parametrize(
    "harness,initial,selected,picker",
    [
        ("claude-native", "plan", "auto", "permission_mode"),
        ("codex-native", "read-only", "approve-for-me", "approval_mode"),
    ],
)
async def test_only_owner_picker_permissions_survive_role_reconnect(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    initial: str,
    selected: str,
    picker: str,
) -> None:
    from omnigent.factory.role_launch import (
        ROLE_PERMISSION_MODE_LABEL_KEY,
        role_permission_args,
        role_permission_config_labels,
        role_session_permission_args,
    )
    from tests.server.helpers import install_recording_runner

    native = (
        CLAUDE_NATIVE_CODING_AGENT if harness == "claude-native" else CODEX_NATIVE_CODING_AGENT
    )
    monkeypatch.setitem(AGENT_SPECS, NATIVE_AGENT_ID, (native.agent_name, f"harness: {harness}"))
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={"permission_mode": initial},
    )
    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(
        agent_id=NATIVE_AGENT_ID,
        project_id=project_id,
        harness_override=harness,
        terminal_launch_args=role_permission_args(harness, initial),
        labels={
            PROJECT_IDENTITY_LABEL_KEY: identity_id,
            WRAPPER_LABEL_KEY: native.wrapper_label,
            **role_permission_config_labels(
                harness, initial, role_permission_args(harness, initial)
            ),
            ROLE_PERMISSION_MODE_LABEL_KEY: initial,
        },
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.grant(ALICE, session.id, LEVEL_OWNER)
    _share(db_uri, project_id, LEVEL_EDIT)
    runner = install_recording_runner(monkeypatch)
    try:
        url = f"/v1/sessions/{session.id}"
        readable = await client.get(url, headers=AS_BOB)
        assert readable.status_code == 200, readable.text
        assert readable.json()["permission_level"] == LEVEL_EDIT
        refused = await client.patch(url, json={picker: selected}, headers=AS_BOB)
        assert refused.status_code == 403, refused.text
        unchanged = store.get_conversation(session.id)
        assert unchanged is not None
        assert unchanged.terminal_launch_args == session.terminal_launch_args
        assert unchanged.labels == session.labels
        response = await client.patch(url, json={picker: selected}, headers=HEADERS)
        assert response.status_code == 200, response.text
        resumed = store.get_conversation(session.id)
        assert resumed is not None
        assert resumed.terminal_launch_args == role_permission_args(harness, selected)
        assert resumed.labels[ROLE_PERMISSION_MODE_LABEL_KEY] == selected
        assert role_session_permission_args(
            harness, resumed.labels, resumed.terminal_launch_args
        ) == (role_permission_args(harness, selected))
    finally:
        await runner.client.aclose()


@pytest.mark.parametrize("native", [False, True])
async def test_a_role_session_never_switches_to_a_mode_that_skips_approval(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, native: bool
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    host_id = None
    original_id = None
    explicit_agent = {}
    if native:
        host_id = _online_host(client._transport.app, monkeypatch)
        SqlAlchemyProjectIdentityStore(db_uri).update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            agent_id=NATIVE_AGENT_ID,
            session_overrides={
                "host_id": host_id,
                "workspace": "/work/reviewer",
            },
        )
    else:
        uploaded = await client.post(
            "/v1/sessions",
            data={"metadata": "{}"},
            files={
                "bundle": (
                    "agent.tar.gz",
                    bundle_files(
                        {
                            "config.yaml": _spec(
                                "mutable-role", "harness: claude-sdk\n    permission_mode: default"
                            ),
                        }
                    ),
                    "application/gzip",
                )
            },
            headers=HEADERS,
        )
        assert uploaded.status_code == 201, uploaded.text
        original_id = uploaded.json()["session_id"]
        original = SqlAlchemyConversationStore(db_uri).get_conversation(original_id)
        assert original is not None
        explicit_agent = {"agent_id": original.agent_id}
    started = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": identity_id, **explicit_agent},
        headers=HEADERS,
    )
    assert started.status_code == 201, started.text
    if native:
        assert started.json()["host_id"] == host_id
        assert started.json()["runner_id"] is not None
    role = f"/v1/sessions/{started.json()['id']}"
    validation_agent_reads = []
    if not native:
        with recorded_statements(db_uri) as statements:
            await client.patch(
                role,
                json={"labels": {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "0"}},
                headers=HEADERS,
            )
        validation_statements = statements[
            : next(index for index, sql in enumerate(statements) if is_write_statement(sql))
        ]
        validation_agent_reads = [sql for sql in validation_statements if "FROM agents" in sql]
        SqlAlchemyConversationStore(db_uri).delete_label(
            started.json()["id"], CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY
        )
    loop_agent_reads = []
    loop_thread = threading.get_ident()

    def record_loop_agent_read(_conn, _cursor, statement, *_args):
        if "FROM agents" in statement and threading.get_ident() == loop_thread:
            loop_agent_reads.append(statement)

    engine = SqlAlchemyConversationStore(db_uri)._engine
    sa.event.listen(engine, "before_cursor_execute", record_loop_agent_read)
    # Refused for the owner too: a role's session runs with the owner's credentials.
    try:
        for edit in [*APPROVAL_SKIPPING_EDITS, *OWNER_LABEL_SPELLING_EDITS]:
            refused = await client.patch(role, json=edit, headers=HEADERS)
            assert refused.status_code == 400, (edit, refused.text)
            assert "skips approval" in refused.text, (edit, refused.text)
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_loop_agent_read)
    if not native:
        assert (len(validation_agent_reads), len(loop_agent_reads)) == (0, 0)
    if native:
        from omnigent.server.routes._sessions.common import (
            _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        )

        conversations = SqlAlchemyConversationStore(db_uri)
        before = conversations.get_conversation(started.json()["id"])
        for extra in ({}, {"title": "Must not change", "permission_mode": "default"}):
            refused = await client.patch(
                role,
                json={
                    **extra,
                    "labels": {_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"},
                },
                headers=HEADERS,
            )
            assert refused.status_code == 400 and "skips approval" in refused.text, refused.text
            assert conversations.get_conversation(started.json()["id"]) == before
        fork = await client.post(f"{role}/fork", json={}, headers=HEADERS)
        assert fork.status_code == 201, fork.text
        saved = conversations.get_conversation(fork.json()["id"])
        assert saved is not None and saved.terminal_launch_args == ["--permission-mode", "auto"]
        # An unreadable pane's ``unknown`` keeps the role's validated launch args.
        role_id = started.json()["id"]
        conversations.set_labels(role_id, {_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "unknown"})
        fork = await client.post(f"{role}/fork", json={}, headers=HEADERS)
        assert fork.status_code == 201, fork.text
        saved = conversations.get_conversation(fork.json()["id"])
        assert saved is not None and saved.terminal_launch_args == ["--permission-mode", "auto"]
        previous_mode = before.labels.get(_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
        if previous_mode is None:
            conversations.delete_label(role_id, _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY)
        else:
            conversations.set_labels(
                role_id, {_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: previous_mode}
            )
    session = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["id"])
    assert session is not None
    assert session.terminal_launch_args == (["--permission-mode", "auto"] if native else None)
    # Clearing an existing session's flags retains the manual fallback.
    expected_args = ["--permission-mode", "default"] if native else None
    cleared = await client.patch(role, json={"terminal_launch_args": []}, headers=HEADERS)
    assert cleared.status_code == 200, cleared.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["id"])
    assert session is not None and session.terminal_launch_args == expected_args
    assert CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY not in session.labels
    # Even flags unrelated to permission modes need an explicit role allowlist.
    refused = await client.patch(
        role, json={"terminal_launch_args": ["--verbose"]}, headers=HEADERS
    )
    assert refused.status_code == 400, refused.text

    if native:
        from omnigent.factory.role_launch import ROLE_CONTINUATION_SOURCE_LABEL_KEY
        from omnigent.native._native_supersession import clear_replacement_create_body

        conversations = SqlAlchemyConversationStore(db_uri)
        identities = client._transport.app.state.factory.identities
        set_active = identities.set_active_session
        old_id = session.id
        # The unchanged installed clients copy all labels from a real snapshot.
        for turn in range(2):
            conversations.set_labels(
                role.rsplit("/", 1)[-1],
                {FACTORY_STARTED_BY_LABEL_KEY: BOB, FACTORY_STOPPED_BY_LABEL_KEY: BOB},
            )
            snapshot = (await client.get(role, headers=HEADERS)).json()
            labels = dict(snapshot["labels"])
            labels.setdefault("omnigent.claude_native.bridge_id", old_id)
            replacement = clear_replacement_create_body(
                snapshot, agent_id=snapshot["agent_id"], labels=labels
            )
            assert labels[ROLE_CONTINUATION_SOURCE_LABEL_KEY] == snapshot["id"]
            before = {row.id for row in conversations.list_conversations(limit=100).data}
            for headers, changes, status in (
                (AS_BOB, {}, 403),
                (_token_only(ALICE), {}, 403),
                (HEADERS, {"permission_mode": "bypassPermissions"}, 400),
                (
                    HEADERS,
                    {"labels": {**labels, PROJECT_IDENTITY_LABEL_KEY: uuid.uuid4().hex}},
                    400,
                ),
                (
                    HEADERS,
                    {
                        "labels": {
                            key: value
                            for key, value in labels.items()
                            if key != ROLE_CONTINUATION_SOURCE_LABEL_KEY
                        }
                    },
                    400,
                ),
            ):
                refused = await client.post(
                    "/v1/sessions", json={**replacement, **changes}, headers=headers
                )
                assert refused.status_code == status, refused.text
            assert {row.id for row in conversations.list_conversations(limit=100).data} == before
            if turn:

                def change_before_binding(
                    project: str, identity: str, target: str | None, *, expected: object = None
                ) -> bool:
                    assert set_active(project, identity, old_id, expected=expected)
                    return set_active(project, identity, target, expected=expected)

                with monkeypatch.context() as patch:
                    patch.setattr(identities, "set_active_session", change_before_binding)
                    refused = await client.post("/v1/sessions", json=replacement, headers=HEADERS)
                assert refused.status_code == 409, refused.text
                assert {
                    row.id for row in conversations.list_conversations(limit=100).data
                } == before
                assert identities.get_identity(project_id, identity_id).active_session_id == old_id
                assert set_active(project_id, identity_id, snapshot["id"], expected=old_id)
            continuation_headers = HEADERS
            if turn:
                token = f"runner-{uuid.uuid4().hex}"
                conversations.set_runner_id(snapshot["id"], token_bound_runner_id(token))
                continuation_headers = {**HEADERS, RUNNER_TUNNEL_TOKEN_HEADER: token}
            continued = await client.post(
                "/v1/sessions", json=replacement, headers=continuation_headers
            )
            assert continued.status_code == 201, continued.text
            role = f"/v1/sessions/{continued.json()['id']}"
            active = conversations.get_conversation(continued.json()["id"])
            assert active is not None and active.terminal_launch_args == expected_args
            assert active.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
            assert active.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
            assert ROLE_CONTINUATION_SOURCE_LABEL_KEY not in active.labels
            assert FACTORY_STARTED_BY_LABEL_KEY not in active.labels
            assert FACTORY_STOPPED_BY_LABEL_KEY not in active.labels
            assert identities.get_identity(project_id, identity_id).active_session_id == active.id
            for edit in APPROVAL_SKIPPING_EDITS:
                refused = await client.patch(role, json=edit, headers=HEADERS)
                assert refused.status_code == 400, refused.text

    if original_id is not None:
        contents = await client.get(f"{role}/agent/contents", headers=HEADERS)
        assert contents.status_code == 200, contents.text
        changed_bundle = bundle_files(
            {
                "config.yaml": _spec("mutable-role", AGENT_SPECS[SDK_BYPASS_AGENT_ID][1]),
            }
        )
        # Existing role sessions retain their invariant after the feature is disabled.
        monkeypatch.setattr(
            client._transport.app.state,
            "feature_flags",
            resolve_feature_flags({"OMNIGENT_FEATURES": ""}),
        )
        refused = await client.put(
            f"{role}/agent",
            files={"bundle": ("agent.tar.gz", changed_bundle, "application/gzip")},
            headers=HEADERS,
        )
        assert refused.status_code == 400, refused.text
        changed = await client.put(
            f"/v1/sessions/{original_id}/agent",
            files={"bundle": ("agent.tar.gz", changed_bundle, "application/gzip")},
            headers=HEADERS,
        )
        assert changed.status_code == 200, changed.text
        refused = await client.get(f"{role}/agent/contents", headers=HEADERS)
        assert refused.status_code == 400, refused.text
        assert "skipping approval" in refused.text


@pytest.mark.parametrize("features", ["factory", ""], ids=["factory-on", "factory-off"])
async def test_an_ordinary_session_edit_is_unchanged_and_reads_no_factory_table(
    client_for: Any, db_uri: str, features: str
) -> None:
    client = client_for(features)
    created = await client.post(
        "/v1/sessions", json={"agent_id": NATIVE_AGENT_ID}, headers=HEADERS
    )
    assert created.status_code == 201, created.text
    url = f"/v1/sessions/{created.json()['id']}"
    conversations = SqlAlchemyConversationStore(db_uri)
    # Claude rejects these permission/approval modes but permits saved launch args and labels.
    expected_statuses = [400, 400, 400, 400, 200, 200, 200]
    with recorded_statements(db_uri) as statements:
        for edit, expected_status in zip(APPROVAL_SKIPPING_EDITS, expected_statuses, strict=True):
            before = conversations.get_conversation(created.json()["id"])
            assert before is not None
            response = await client.patch(url, json=edit, headers=HEADERS)
            assert response.status_code == expected_status, (edit, response.text)
            assert "Factory role" not in response.text
            saved = conversations.get_conversation(before.id)
            if expected_status == 400:
                assert saved == before
            else:
                assert saved is not None
                assert saved.terminal_launch_args == edit.get(
                    "terminal_launch_args", before.terminal_launch_args
                )
                # An owner's launch-args edit also records the remembered launch mode.
                launch_key = "omnigent.claude_native.launch_permission_mode"
                assert {k: v for k, v in saved.labels.items() if k != launch_key} == {
                    k: v
                    for k, v in {**before.labels, **edit.get("labels", {})}.items()
                    if k != launch_key
                }
        archived = await client.patch(url, json={"archived": True}, headers=HEADERS)
        assert archived.status_code == 200, archived.text
    assert not [s for s in statements if "project_identit" in s or "project_ticket" in s]
    assert not [s for s in statements if "project_shares" in s or "beta_factory" in s]


@pytest.mark.parametrize("layer", ["project", "identity", "spec"])
async def test_role_launch_flags_are_checked_in_each_layer(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    flag = "--plugin-dir"
    if layer == "spec":
        name, executor = AGENT_SPECS[NATIVE_AGENT_ID]
        monkeypatch.setitem(
            AGENT_SPECS,
            NATIVE_AGENT_ID,
            (name, executor + f"\n    terminal_launch_args: ['{flag}']"),
        )
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    overrides: dict[str, Any] = {}
    if layer == "identity":
        overrides["terminal_launch_args"] = [flag]
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    if layer == "identity":
        from dataclasses import replace

        legacy = replace(
            identities.get_identity(project_id, identity_id),
            agent_id=NATIVE_AGENT_ID,
            session_overrides=overrides,
        )
        monkeypatch.setattr(
            SqlAlchemyProjectIdentityStore, "get_identity", lambda *args, **kwargs: legacy
        )
    else:
        identities.update_identity(
            project_id,
            identity_id,
            actor_user_id=ALICE,
            agent_id=NATIVE_AGENT_ID,
            session_overrides=overrides,
        )
    if layer == "project":
        SqlAlchemyProjectStore(db_uri).update(
            project_id,
            user_id=ALICE,
            config={"agent_id": NATIVE_AGENT_ID, "terminal_launch_args": [flag]},
        )
    response = await client.post(
        "/v1/sessions",
        json={
            "project_id": project_id,
            "project_identity_id": identity_id,
            "permission_mode": "default",
        },
        headers=HEADERS,
    )
    assert response.status_code == 400, response.text
    assert "launch args" in response.text


@pytest.mark.parametrize(
    ("harness", "command", "failure"),
    [
        ("claude-sdk", "clear", None),
        ("claude-native", "clear", None),
        ("codex-native", "clear", None),
        ("claude-native", "clear", "detach"),
        ("codex-native", "clear", "detach"),
        ("claude-sdk", "rewind", None),
        ("claude-native", "rewind", None),
        ("claude-sdk", "clear", "binding"),
        ("claude-sdk", "rewind", "grant"),
    ],
)
async def test_role_clear_and_rewind_transfer_the_active_identity_before_handoff(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    command: str,
    failure: str | None,
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.entities import NewConversationItem
    from omnigent.factory.instructions import FactoryInstructionsProvider
    from omnigent.server import session_instructions
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions import orchestration
    from tests.server.integration._session_continuation import _RUNNER_ID, install_live_runner

    client = client_for("factory")
    app = client._transport.app
    archive = AsyncMock(wraps=app.state.session_archive)
    monkeypatch.setattr(app.state, "session_archive", archive)
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    identities = app.state.factory.identities
    identities.update_identity(
        project_id, identity_id, actor_user_id=ALICE, instructions="Review every change."
    )
    started = await _start(client, project_id, identity_id)
    assert started.status_code == 200, started.text
    source_id = started.json()["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(source_id, harness_override=harness)
    store.replace_runner_id(source_id, _RUNNER_ID)
    [prompt] = store.append(
        source_id,
        [
            NewConversationItem.model_validate(
                {**_message("Review this."), "response_id": "resp_review"}
            )
        ],
    )
    monkeypatch.setattr(
        session_instructions, "_providers", [FactoryInstructionsProvider(app.state.factory)]
    )
    bind = identities.set_active_session
    winner = uuid.uuid4().hex
    attempted: list[str] = []

    def transfer(project: str, identity: str, session: str, *, expected: object) -> bool:
        if expected == source_id:
            attempted.append(session)
            if failure == "binding":
                bind(project, identity, winner, expected=source_id)
        return bind(project, identity, session, expected=expected)

    monkeypatch.setattr(identities, "set_active_session", transfer)
    if failure == "grant":
        grant = SqlAlchemyPermissionStore.grant

        def grant_source_only(self: Any, user: str, session: str, level: int) -> Any:
            if session != source_id:
                raise OmnigentError("grant failed", code=ErrorCode.INTERNAL_ERROR)
            return grant(self, user, session, level)

        monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", grant_source_only)

    async with install_live_runner(app, monkeypatch) as runner:
        runner.posts.clear()
        runner_stops = AsyncMock(return_value=True)
        monkeypatch.setattr(orchestration, "_stop_host_runner_intentionally", runner_stops)
        monkeypatch.setattr(sessions, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)

        def observe_handoff() -> None:
            active = identities.get_identity(project_id, identity_id)
            assert active is not None and active.active_session_id == attempted[-1]
            successor = store.get_conversation(attempted[-1])
            assert successor is not None
            assert successor.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
            assert successor.labels[PROJECT_IDENTITY_PENDING_LABEL_KEY] == "1"

        runner.on_session_init = observe_handoff
        if command == "clear" and harness != "claude-sdk":
            from omnigent.native._native_supersession import clear_replacement_create_body

            snapshot = (await client.get(f"/v1/sessions/{source_id}", headers=HEADERS)).json()
            created = await client.post(
                "/v1/sessions",
                json=clear_replacement_create_body(
                    snapshot, agent_id=snapshot["agent_id"], labels=dict(snapshot["labels"])
                ),
                headers=HEADERS,
            )
            assert created.status_code == 201, created.text
            successor_id = created.json()["id"]
            host_id = _online_host(app, monkeypatch)
            store.set_host_id(source_id, host_id, "/work/reviewer", "topic")
            store.set_host_id(successor_id, host_id, "/work/reviewer", "topic")
            store.replace_runner_id(successor_id, _RUNNER_ID)
            if failure != "detach":
                store.clear_runner_id(source_id)
            resolve_runner = sessions._get_runner_client

            async def bound_runner(session_id: str, *args: Any, **kwargs: Any) -> Any:
                conversation = kwargs.get("conversation") or store.get_conversation(session_id)
                if conversation is None or conversation.runner_id is None:
                    return None
                return await resolve_runner(session_id, *args, **kwargs)

            monkeypatch.setattr(sessions, "_get_runner_client", bound_runner)
            monkeypatch.setitem(sessions._session_status_cache, successor_id, "running")
            response = await client.post(
                f"/v1/sessions/{source_id}/events",
                json={
                    "type": "external_session_superseded",
                    "data": {"target_conversation_id": successor_id},
                },
                headers=HEADERS,
            )
        else:
            response = await client.post(
                f"/v1/sessions/{source_id}/{'events' if command == 'clear' else 'rewind'}",
                json={"type": "clear", "data": {}}
                if command == "clear"
                else {"item_id": prompt.id},
                headers=HEADERS,
            )
        active = identities.get_identity(project_id, identity_id)
        assert active is not None
        if failure in {"binding", "grant"}:
            assert response.status_code == (409 if failure == "binding" else 500), response.text
            assert active.active_session_id == (winner if failure == "binding" else source_id)
            assert len(attempted) == 1 and store.get_conversation(attempted[0]) is None
            assert not [body for path, body in runner.posts if path == "/v1/sessions"]
            assert runner.superseded == []
            return
        assert response.status_code == (202 if command == "clear" else 200), response.text
        if harness == "claude-sdk" or command != "clear":
            successor_id = response.json()["session_id"]
        assert active.active_session_id == successor_id
        successor = store.get_conversation(successor_id)
        assert (
            successor is not None and successor.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
        )
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in successor.labels
        if harness == "claude-sdk" or command != "clear":
            [init] = [body for path, body in runner.posts if path == "/v1/sessions"]
            assert "Review every change." in init["session_init"]["session_instructions"]
        await asyncio.gather(*list(orchestration._detached_stop_tasks))
        runner_stops.assert_not_awaited()
        if (harness, command, failure) == ("claude-sdk", "clear", None):
            source = store.get_conversation(source_id)
            assert source is not None and source.host_id is None
            assert source.runner_id == _RUNNER_ID
            assert store.get_conversation(successor_id).runner_id == _RUNNER_ID
            source_path = f"/v1/sessions/{source_id}"
            fork_path = f"/v1/sessions/{successor_id}"
            assert [path for path, _body in runner.posts if path in {source_path, fork_path}] == [
                source_path
            ]
            assert not [
                body
                for path, body in runner.posts
                if path == f"{fork_path}/events" and body.get("type") == "stop_session"
            ]
        if command == "clear" and harness != "claude-sdk":
            assert store.get_conversation(successor_id).runner_id == _RUNNER_ID
            assert sessions._session_status_cache[successor_id] == "running"
            assert not [
                path for path, _body in runner.posts if path == f"/v1/sessions/{source_id}"
            ]
        should_archive = command == "clear" and failure != "detach"
        assert store.get_conversation(source_id).archived is should_archive
        assert archive.await_count == int(should_archive)
        if command == "clear":
            retried = await client.post(
                f"/v1/sessions/{source_id}/events",
                json={
                    "type": "external_session_superseded",
                    "data": {"target_conversation_id": successor_id},
                },
                headers=HEADERS,
            )
            assert retried.status_code == 202, retried.text
            assert archive.await_count == int(should_archive)
            await asyncio.gather(*list(orchestration._detached_stop_tasks))
            runner_stops.assert_not_awaited()
        resumed = await _start(client, project_id, identity_id)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["session_id"] == successor_id
        assert resumed.json()["created"] is False


@pytest.mark.parametrize(
    "session_kind",
    [
        "role",
        "lead",
        "plain",
        "factory-off",
        "owner-flag-off",
        "caller-on-owner-off",
        "binding-stayed",
        "same-session",
        "native-bound",
        "runner-rebound",
    ],
)
async def test_clear_supersession_archives_only_a_replaced_identity(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, session_kind: str
) -> None:
    from unittest.mock import AsyncMock

    from omnigent.server.routes._sessions.helpers import _archive_cleared_role_session
    from tests._helpers.conversation_store import record_background_tasks

    client = client_for("factory")
    app = client._transport.app
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    if session_kind == "lead":
        identity_id = LEAD_IDENTITY_UUID
    started = await _start(client, project_id, identity_id)
    assert started.status_code == 200, started.text
    source_id = started.json()["session_id"]
    store = SqlAlchemyConversationStore(db_uri)
    source = store.get_conversation(source_id)
    assert source is not None
    fork = await client.post(f"/v1/sessions/{source_id}/fork", json={}, headers=HEADERS)
    assert fork.status_code == 201, fork.text
    target_id = fork.json()["id"]
    identities = app.state.factory.identities
    if session_kind == "same-session":
        target_id = source_id
    if session_kind != "binding-stayed":
        assert identities.set_active_session(
            project_id, identity_id, target_id, expected=source_id
        )
    if session_kind == "plain":
        source = replace(source, labels={})
    elif session_kind == "native-bound":
        store.update_conversation(source_id, harness_override="codex-native")
        store.replace_runner_id(source_id, "runner_shared")
        store.replace_runner_id(target_id, "runner_shared")
    elif session_kind == "factory-off":
        monkeypatch.setattr(
            app.state, "feature_flags", resolve_feature_flags({"OMNIGENT_FEATURES": ""})
        )
    elif session_kind == "owner-flag-off":
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda _user_id: False)
        assert app.state.factory.may_be_enabled()
        assert not app.state.factory.enabled_for(ALICE)
    elif session_kind == "caller-on-owner-off":
        monkeypatch.setattr(app.state.factory, "_enabled_for", lambda user_id: user_id == BOB)
        assert app.state.factory.enabled_for(BOB)
        assert not app.state.factory.enabled_for(ALICE)
    caller = BOB if session_kind == "caller-on-owner-off" else ALICE
    archive_operation = app.state.session_archive
    archive = AsyncMock(wraps=archive_operation)
    if session_kind == "runner-rebound":
        archive_tasks = record_background_tasks(app.state.factory.conversation_store, monkeypatch)

        async def rebind_before_archive(*args: Any, **kwargs: Any) -> bool:
            store.replace_runner_id(source_id, f"runner_rebound_{archive.await_count}")
            return await archive_operation(*args, **kwargs)

        archive.side_effect = rebind_before_archive
    monkeypatch.setattr(app.state, "session_archive", archive)
    request = Request({"type": "http", "app": app, "headers": []})
    with recorded_statements(db_uri) as statements:
        await _archive_cleared_role_session(
            request, caller, source, target_id, store, reason="clear"
        )
        first_call_end = len(statements)
        # A retry can still carry the original snapshot.
        await _archive_cleared_role_session(
            request, caller, source, target_id, store, reason="clear"
        )
    if session_kind == "caller-on-owner-off":
        for call_statements in (statements[:first_call_end], statements[first_call_end:]):
            reads = [sql for sql in call_statements if not sql.startswith(("PRAGMA", "BEGIN"))]
            assert len(reads) == 1, call_statements
            assert "\nFROM projects \nWHERE " in reads[0], call_statements
            assert reads[0].count("FROM ") == 1, call_statements
    should_archive = session_kind in {"role", "lead"}
    assert store.get_conversation(source_id).archived is should_archive
    expected_archive_calls = 2 if session_kind == "runner-rebound" else int(should_archive)
    assert archive.await_count == expected_archive_calls
    for call in archive.await_args_list:
        assert call.args == (request, caller, source_id)
        assert call.kwargs["expected_identity"] == (project_id, identity_id)
        checked = call.kwargs["expected_runner"]
        assert checked.id == source_id
        assert checked.labels == {PROJECT_IDENTITY_LABEL_KEY: identity_id}
    if session_kind == "runner-rebound":
        assert archive_tasks == []
    assert identities.get_identity(project_id, identity_id).active_session_id == (
        source_id if session_kind == "binding-stayed" else target_id
    )
    if session_kind in {"plain", "factory-off", "owner-flag-off", "same-session"}:
        assert statements == []


class DecimalStore(SqlAlchemyConversationStore):
    """A deployment adapter with real SQL persistence and decimal public identifiers."""

    @staticmethod
    def _public(conversation):
        return (
            replace(
                conversation,
                id=DECIMAL.to_public(conversation.id),
                root_conversation_id=DECIMAL.to_public(conversation.root_conversation_id),
            )
            if conversation
            else None
        )

    def create_conversation(self, **kwargs):
        assert "conversation_id" not in kwargs, "The session store allocates role-session ids"
        return self._public(super().create_conversation(**kwargs))

    def get_conversation(self, conversation_id, **kwargs):
        return self._public(super().get_conversation(DECIMAL.to_stored(conversation_id), **kwargs))

    def list_items(self, *, conversation_id, **kwargs):
        return super().list_items(conversation_id=DECIMAL.to_stored(conversation_id), **kwargs)

    def get_session_connectivity(self, conversation_ids):
        return {
            DECIMAL.to_public(key): value
            for key, value in super()
            .get_session_connectivity([DECIMAL.to_stored(key) for key in conversation_ids])
            .items()
        }

    def list_conversations(self, **kwargs):
        if kwargs.get("root_conversation_id") is not None:
            kwargs["root_conversation_id"] = DECIMAL.to_stored(kwargs["root_conversation_id"])
        page = super().list_conversations(**kwargs)
        page.data = [self._public(row) for row in page.data]
        return page

    def get_labels(self, conversation_id, keys):
        return super().get_labels(DECIMAL.to_stored(conversation_id), keys)

    def get_session_owner(self, conversation_id, **kwargs):
        return super().get_session_owner(DECIMAL.to_stored(conversation_id), **kwargs)

    def replace_label_if(self, conversation_id, *args, **kwargs):
        return super().replace_label_if(DECIMAL.to_stored(conversation_id), *args, **kwargs)

    async def delete_conversation(self, conversation_id, **kwargs):
        return await super().delete_conversation(DECIMAL.to_stored(conversation_id), **kwargs)


class DecimalPermissions(SqlAlchemyPermissionStore):
    """Deployment grants use the same public-id boundary as its conversation store."""

    def grant(self, user_id, conversation_id, level, **kwargs):
        return super().grant(user_id, DECIMAL.to_stored(conversation_id), level, **kwargs)

    def get(self, user_id, conversation_id):
        return super().get(user_id, DECIMAL.to_stored(conversation_id))


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize("public_session_id", ["16", "42"])
@pytest.mark.parametrize("public_width", [0, 42], ids=["decimal", "42-digit"])
async def test_role_starts_and_deleted_claims_keep_deployment_session_ids(
    db_uri: str,
    public_session_id: str,
    form: str,
    client_for: Any,
    public_width: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Decimal ids expose allocation and delete-hook codec bugs across both transports.
    import sys

    from tests.factory.test_session_ids import DecimalSessionIds

    monkeypatch.setattr(
        sys.modules[__name__], "DECIMAL", DecimalSessionIds(public_width=public_width)
    )
    public_session_id = public_session_id.zfill(public_width)
    client = client_for(
        "factory", conversations=DecimalStore(db_uri), permissions=DecimalPermissions(db_uri)
    )
    app = client._transport.app
    _use_role_form(client, form)
    app.state.factory_session_ids = DECIMAL
    try:
        factory = app.state.factory
        project = _project(db_uri)
        role = factory.identities.create_identity(project, actor_user_id=OWNER, name="Helper")
        factory.identities.update_identity(
            project, role.id, actor_user_id=OWNER, agent_id=IDENTITY_AGENT_ID
        )

        # The base store emits database ids; decimal ids expose rejected and double-encoded claims.
        stored_id = DECIMAL.to_stored(public_session_id)
        assert stored_id is not None
        store = factory.conversation_store
        assert store is not None
        from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

        SqlAlchemyConversationStore(db_uri).create_conversation(
            conversation_id=stored_id,
            project_id=project,
            labels={PROJECT_IDENTITY_LABEL_KEY: role.id},
        )
        session = store.get_conversation(public_session_id)
        assert session is not None
        assert factory.identities.set_active_session(project, role.id, session.id)
        assert await store.delete_conversation(session.id)
        assert factory.identities.get_identity(project, role.id).active_session_id is None

        # The session store allocates; both transports must bind its returned decimal id.
        response = await _start(client, project, role.id, {"X-Forwarded-Email": OWNER})
        assert response.status_code == 200, response.text
        started_id = response.json()["session_id"]
        assert started_id.isdecimal() and DECIMAL.to_stored(started_id) is not None
        if public_width:
            assert len(started_id) == public_width
        assert factory.identities.get_identity(project, role.id).active_session_id == started_id
        persisted = store.get_conversation(started_id)
        assert persisted is not None and persisted.project_id == project
        again = await _start(client, project, role.id, {"X-Forwarded-Email": OWNER})
        assert again.status_code == 200 and again.json()["session_id"] == started_id
        # A padded id must compare equal to itself: reuse carries no fresh-session notice.
        assert "previous_session_id" not in again.json()
        assert "session_notice" not in again.json()
    finally:
        app.state.factory.close()


@pytest.mark.parametrize("form", ["inprocess", "http"])
@pytest.mark.parametrize(
    "offline_hosts", [0, 1, 21], ids=["no-history", "offline-first", "overflow"]
)
async def test_first_run_role_start_resolves_an_agent_after_a_host_connects(
    client_for: Any, db_uri: str, form: str, offline_hosts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real first-run journey guards role starts without saved agents or placement changes.
    client = client_for("factory")
    app = client._transport.app
    created = await client.post("/v1/projects", json={"name": "First project"}, headers=HEADERS)
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    roster = f"/v1/projects/{pid}/identities"
    # Seed the legacy malformed state directly: this scenario owns role recovery
    # after old projects reached Factory without runtime defaults.
    app.state.factory.settings.update(pid, actor_user_id=ALICE, changes={"enabled": True})
    role = await client.post(roster, json={"name": "Developer"}, headers=HEADERS)
    assert role.status_code == 200, role.text
    _use_role_form(client, form)
    for identity_id, name in [("orchestrator", "Lead"), (role.json()["id"], "Developer")]:
        refused = await _start(client, pid, identity_id)
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["code"] == "factory_role_agent_required", refused.text
        assert refused.json()["error"]["message"] == f"Connect a host to start the {name}"
    assert app.state.factory.conversation_store.list_conversations().data == []
    for index in range(offline_hosts):
        host_id = uuid.uuid4().hex
        app.state.host_store.upsert_on_connect(host_id, f"000-offline-{index:02}", ALICE)
        app.state.host_store.set_offline(host_id)
    if offline_hosts > 20:
        # An incomplete scan must preserve main's ordinary session creation.
        uncertain = await _start(client, pid, "orchestrator")
        assert uncertain.status_code == 200, uncertain.text
    online_host = _online_host(app, monkeypatch)
    for identity_id in ["orchestrator", role.json()["id"]]:
        started = await _start(client, pid, identity_id)
        assert started.status_code == 200, started.text
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["session_id"]
        )
        assert session is not None
        assert session.agent_id == _native_copy_id(pid, identity_id, CLAUDE_NATIVE_AGENT_NAME)
        assert session.host_id is None and session.workspace is None
        again = await _start(client, pid, identity_id)
        assert again.status_code == 200 and again.json()["session_id"] == session.id
    if offline_hosts < 21:
        # With the history small enough to know none is online, a role that has claimed its
        # copy is refused as a role without one is, and persists no session.
        role_id = role.json()["id"]
        active = app.state.factory.identities.get_identity(pid, role_id).active_session_id
        assert await app.state.factory.conversation_store.delete_conversation(active)
        app.state.host_store.set_offline(online_host)
        sessions_before = len(app.state.factory.conversation_store.list_conversations().data)
        refused = await _start(client, pid, role_id)
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"]["code"] == "factory_role_agent_required", refused.text
        assert refused.json()["error"]["message"] == "Connect a host to start the Developer"
        assert (
            len(app.state.factory.conversation_store.list_conversations().data) == sessions_before
        )
    ticket = await client.post(
        f"/v1/projects/{pid}/tickets", json={"title": "Our first task"}, headers=HEADERS
    )
    assert ticket.status_code == 200 and ticket.json()["title"] == "Our first task", ticket.text


@pytest.mark.parametrize(
    ("placement_source", "codex_available"),
    [
        ("override", True),
        ("override", False),
        ("managed-override", True),
        ("managed-project", True),
        ("managed-sibling", True),
        ("project", True),
        ("local-project", True),
        ("unregistered", False),
        ("non-operator", False),
    ],
    ids=[
        "next-fits",
        "none-fit",
        "managed-override",
        "managed-project",
        "managed-sibling",
        "project",
        "local-project",
        "unregistered",
        "non-operator",
    ],
)
async def test_role_default_agent_matches_the_target_hosts_harnesses(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    placement_source: str,
    codex_available: bool,
) -> None:
    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    local = placement_source == "local-project"
    sibling = placement_source == "managed-sibling"
    managed = placement_source == "managed-project" or sibling
    inherited = managed or placement_source in {"project", "local-project"}
    project_owner = None if local else ALICE
    host_owner = RESERVED_USER_LOCAL if local else ALICE
    client = client_for("factory", authenticated=not local)
    app = client._transport.app
    launches: list[dict[str, Any]] = []
    if managed:
        from omnigent.server.managed_hosts import parse_sandbox_config
        from omnigent.server.routes.sessions import routes_core

        app.state.picker_curation = replace(
            app.state.picker_curation, default_agent_name=CODEX_NATIVE_AGENT_NAME
        )
        app.state.sandbox_config = parse_sandbox_config(
            {
                "server_url": "https://sandbox.example.test",
                "providers": [{"provider": "modal"}],
            }
        )

        async def record_launch(**kwargs: Any) -> None:
            launches.append(kwargs)

        monkeypatch.setattr(routes_core, "_run_managed_launch", record_launch)
    project_id, identity_id = await _project_without_agents(client, db_uri, owner=project_owner)
    host_id = _online_host(app, monkeypatch, owner=host_owner)
    app.state.host_store.upsert_on_connect(
        host_id,
        "Role host",
        host_owner,
        configured_harnesses={"claude-native": "binary-missing", "codex-native": codex_available},
    )
    project_config = {"workspace": "/work/p"}
    if sibling:
        project_config.update(host_type="managed", host_id="__sandbox__")
        app.state.host_store.bind_sandbox(host_id, provider="modal", sandbox_id="lead")
        app.state.host_store.update_harness_readiness(
            host_id, {"claude-native": True, "codex-native": True}
        )
        conversations = app.state.factory.conversation_store
        lead = conversations.create_conversation(
            project_id=project_id,
            agent_id=NATIVE_AGENT_ID,
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )
        conversations.set_host_id(lead.id, host_id, workspace="/work/p")
        assert app.state.factory.identities.set_active_session(
            project_id, LEAD_IDENTITY_UUID, lead.id
        )
    elif placement_source == "managed-override":
        project_config.update(host_type="managed", host_id="__sandbox__")
    elif inherited:
        project_config["host_id"] = host_id
        if managed:
            project_config["host_type"] = "managed"
    else:
        project_host_id = _online_host(app, monkeypatch)
        app.state.host_store.update_harness_readiness(
            project_host_id, {"claude-native": True, "codex-native": False}
        )
        project_config["host_id"] = project_host_id
    SqlAlchemyProjectStore(db_uri).update(project_id, user_id=project_owner, config=project_config)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        identity_id,
        actor_user_id=project_owner,
        session_overrides={
            "workspace": "/work/reviewer",
            **({} if inherited else {"host_id": host_id}),
        },
    )
    if placement_source in {"unregistered", "non-operator"}:
        agent_store = app.state.factory.agent_store
        for name in (CLAUDE_NATIVE_AGENT_NAME, CODEX_NATIVE_AGENT_NAME):
            agent = agent_store.get_by_name(name)
            assert agent_store.delete(agent.id)
            if placement_source == "non-operator":
                agent_store.create_user_agent(agent.id, name, agent.bundle_location, ALICE)

    uses_claude = managed and not sibling
    agent_name = CLAUDE_NATIVE_AGENT_NAME if uses_claude else CODEX_NATIVE_AGENT_NAME
    harness = "claude-native" if uses_claude else "codex-native"
    mode = "plan" if uses_claude else "read-only"
    incompatible_mode = "read-only" if uses_claude else "plan"
    if local or managed:
        url = f"/v1/projects/{project_id}/identities/{identity_id}"
        settings = (await client.get(url, headers=HEADERS)).json()
        assert settings["effective_harness"] == harness
        assert mode in settings["available_permission_modes"]
        assert incompatible_mode not in settings["available_permission_modes"]
        refused = await client.patch(
            url,
            json={"session_overrides": {"permission_mode": incompatible_mode}},
            headers=HEADERS,
        )
        assert refused.status_code == 400 and harness in refused.text
        saved = await client.patch(
            url, json={"session_overrides": {"permission_mode": mode}}, headers=HEADERS
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["effective_harness"] == harness
        assert saved.json()["effective_permission_mode"] == mode
    if not local:
        placement = await client.get(
            f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement",
            headers=HEADERS,
        )
        assert placement.status_code == 200, placement.text
        if codex_available:
            assert placement.json()["agent_name"] == f"{agent_name} (server default)"
        else:
            assert "agent" in placement.json()["unavailable"]
    started = await _start(client, project_id, identity_id)
    if codex_available:
        if placement_source == "override":
            SqlAlchemyProjectIdentityStore(db_uri).create_identity(
                project_id, actor_user_id=ALICE, name="Writer"
            )
        with recorded_statements(db_uri) as statements:
            listing = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
        [role] = [item for item in listing.json()["data"] if item["id"] == identity_id]
        assert role["effective_harness"] == harness
        assert role["effective_permission_mode"] == (
            mode if local or managed else "approve-for-me"
        )
        # One batched prefetch of the page's stored agents, the role's own copy included, so a
        # retained copy can be judged; plus each host's native default lookup.
        assert len([sql for sql in statements if "FROM agents" in sql]) <= 3
        if placement_source == "override":
            [writer] = [item for item in listing.json()["data"] if item["name"] == "Writer"]
            assert writer["effective_harness"] == "claude-native"
            assert len([sql for sql in statements if "FROM hosts" in sql]) == 1
        assert started.status_code == 200, started.text
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["session_id"]
        )
        assert session is not None
        assert (session.host_id, session.agent_id) == (
            None if managed else host_id,
            _native_copy_id(project_id, identity_id, agent_name),
        )
        expected_mode = mode if local or managed else "approve-for-me"
        assert session.terminal_launch_args == PERMISSION_LAUNCH_ARGS[harness][expected_mode]
        if managed:
            await poll_until_async(lambda: launches, timeout_s=5)
            assert len(launches) == 1
    else:
        assert started.status_code == 400, started.text
        error = started.json()["error"]
        assert error["code"] == "factory_role_agent_required"
        if placement_source in {"unregistered", "non-operator"}:
            assert error["message"] == "Choose an agent for the Reviewer"
        else:
            assert "No default agent can run on this host" in error["message"]
            assert "Install or configure a native harness (Claude, Codex)" in error["message"]
        assert app.state.factory.conversation_store.list_conversations().data == []


@pytest.mark.parametrize("placement", [{"host_type": "managed"}, {"host_id": "__sandbox__"}])
async def test_a_sandbox_role_without_a_default_agent_requests_agent_selection(
    client_for: Any,
    placement: dict[str, str],
) -> None:
    """A sandbox role's missing default is repaired by agent selection, not host connection."""
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    client = client_for("factory")
    app = client._transport.app
    app.state.suppressed_agent_names = frozenset(
        native.agent_name for native in NATIVE_CODING_AGENTS
    )
    created = await client.post(
        "/v1/projects",
        json={"name": "Sandbox defaults", "config": placement},
        headers=HEADERS,
    )
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
    started = await _start(client, pid, "orchestrator")
    assert started.status_code == 400, started.text
    assert started.json()["error"] == {
        "code": "factory_role_agent_required",
        "message": "Choose an agent for the Lead",
    }
    assert app.state.factory.conversation_store.list_conversations().data == []


@pytest.mark.parametrize(
    "copyable,dashed",
    [(True, False), (True, True), (False, True)],
    ids=["hex-copied", "dashed-copied", "dashed-shared"],
)
async def test_a_reset_follows_the_current_default_not_the_old_copy(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, copyable: bool, dashed: bool
) -> None:
    """ "Project default" inherits what the project runs NOW: a reset after the
    default changed gives the role its own copy of the new default, and a reset
    after the default was removed means plain inheritance, where a fresh
    session resolves the native default — never a retained copy of the old."""
    from omnigent.db.utils import get_or_create_engine

    client = client_for("factory")
    app = client._transport.app
    created = await client.post(
        "/v1/projects",
        json={
            "name": "Default moves",
            "config": {
                "host_type": "managed",
                "agent_id": PROJECT_AGENT_ID,
                "workspace": "/work/p",
            },
        },
        headers=HEADERS,
    )
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
    role = await client.post(
        f"/v1/projects/{pid}/identities", json={"name": "PM"}, headers=HEADERS
    )
    assert role.status_code == 200, role.text
    first_copy = role.json()["agent_id"]
    assert first_copy is not None  # a copy of the default the project named
    assert role.json()["agent_is_role_copy"] is True
    if session_id := role.json()["active_session_id"]:
        assert await app.state.factory.conversation_store.delete_conversation(session_id)

    # The default changes to another agent: the role keeps running its copy of
    # the old one — which now reads as a choice, since that is what it runs.
    moved = await client.patch(
        f"/v1/projects/{pid}",
        json={
            "config": {
                "host_type": "managed",
                "agent_id": IDENTITY_AGENT_ID,
                "workspace": "/work/p",
            }
        },
        headers=HEADERS,
    )
    assert moved.status_code == 200, moved.text
    listed = await client.get(f"/v1/projects/{pid}/identities", headers=HEADERS)
    pm = next(item for item in listed.json()["data"] if item["name"] == "PM")
    assert pm["agent_id"] == first_copy
    assert pm["agent_is_role_copy"] is False

    # The reset gives the role its own copy of the NEW default, and a fresh
    # session runs that copy; the copy of the old one stays untouched.
    reset = await client.patch(
        f"/v1/projects/{pid}/identities/{role.json()['id']}",
        json={"agent_id": None},
        headers=HEADERS,
    )
    assert reset.status_code == 200, reset.text
    second_copy = reset.json()["agent_id"]
    assert second_copy is not None and second_copy != first_copy
    assert reset.json()["agent_is_role_copy"] is True
    assert app.state.agent_store.get(first_copy) is not None
    _online_host(app, monkeypatch)
    started = await _start(client, pid, role.json()["id"])
    assert started.status_code == 200, started.text
    session = app.state.factory.conversation_store.get_conversation(started.json()["session_id"])
    assert session is not None and session.agent_id == second_copy
    # A start resumes the active session, so clear it for the fresh one.
    assert await app.state.factory.conversation_store.delete_conversation(
        started.json()["session_id"]
    )

    # The default is removed: the reset means plain inheritance, and a fresh
    # session resolves the native default.
    removed = await client.patch(
        f"/v1/projects/{pid}",
        json={"config": {"host_type": "managed", "workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert removed.status_code == 200, removed.text
    reset_again = await client.patch(
        f"/v1/projects/{pid}/identities/{role.json()['id']}",
        json={"agent_id": None},
        headers=HEADERS,
    )
    assert reset_again.status_code == 200, reset_again.text
    assert reset_again.json()["agent_id"] is None
    assert reset_again.json()["agent_is_role_copy"] is False
    started_again = await _start(client, pid, role.json()["id"])
    assert started_again.status_code == 200, started_again.text
    session_again = app.state.factory.conversation_store.get_conversation(
        started_again.json()["session_id"]
    )
    assert session_again is not None
    assert session_again.agent_id == _native_copy_id(
        pid, role.json()["id"], CLAUDE_NATIVE_AGENT_NAME
    )

    # A default named after the role started on its native copy: the role inherits the
    # named default, as a role with no agent does, and its native copy is kept.
    native_copy = session_again.agent_id
    assert await app.state.factory.conversation_store.delete_conversation(
        started_again.json()["session_id"]
    )
    named_agent_id = IDENTITY_AGENT_ID
    if not copyable:
        named_agent_id = uuid.uuid4().hex
        monkeypatch.setenv("EXAMPLE_FACTORY_KEY", "example-value")
        app.state.factory.artifact_store.put(
            f"{named_agent_id}/bundle",
            bundle_files(
                {
                    "config.yaml": _spec("shared-default", "harness: codex-native")
                    + b"llm:\n  model: openai/gpt-4o\n  connection:\n"
                    b"    api_key: ${EXAMPLE_FACTORY_KEY}\n"
                }
            ),
        )
        app.state.agent_store.create(named_agent_id, "shared-default", f"{named_agent_id}/bundle")
    named = await client.patch(
        f"/v1/projects/{pid}",
        json={
            "config": {
                "host_type": "managed",
                "agent_id": str(uuid.UUID(named_agent_id)) if dashed else named_agent_id,
                "workspace": "/work/p",
                "model": "project-model",
                "effort": "high",
            }
        },
        headers=HEADERS,
    )
    assert named.status_code == 200, named.text
    named_copy = role_agent_id(current_workspace_id(), pid, role.json()["id"], named_agent_id)
    project_agent_reads = []

    def record_project_agent_reads(_conn, _cursor, statement, parameters, *_args):
        if "FROM agents" not in statement:
            return
        values = parameters.values() if isinstance(parameters, dict) else parameters
        identifiers = {
            bytes(value).hex()
            if isinstance(value, (bytes, memoryview))
            else str(value).replace("-", "")
            for value in values
        }
        if named_agent_id in identifiers:
            project_agent_reads.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record_project_agent_reads)
    try:
        started_named = await _start(client, pid, role.json()["id"])
    finally:
        sa.event.remove(engine, "before_cursor_execute", record_project_agent_reads)
    assert started_named.status_code == 200, started_named.text
    # Shared defaults add locked revalidation, create validation and the response snapshot.
    assert len(project_agent_reads) == (1 if copyable else 4)
    session_named = app.state.factory.conversation_store.get_conversation(
        started_named.json()["session_id"]
    )
    assert session_named is not None
    assert session_named.agent_id == (named_copy if copyable else named_agent_id)
    assert session_named.model_override == "project-model"
    assert session_named.reasoning_effort == "high"
    if not copyable:
        launched = await client.get(f"/v1/sessions/{session_named.id}", headers=HEADERS)
        assert launched.status_code == 200, launched.text
        assert launched.json()["harness"] == "codex-native"
    listed_named = await client.get(f"/v1/projects/{pid}/identities", headers=HEADERS)
    pm_named = next(item for item in listed_named.json()["data"] if item["name"] == "PM")
    assert pm_named["agent_id"] == (named_copy if copyable else native_copy)
    assert pm_named["agent_is_role_copy"] is True
    assert app.state.factory.agent_store.get_for_factory(native_copy) is not None


@pytest.mark.parametrize(
    ("saved_agent", "project_default", "entry"),
    [
        (False, False, "role-start"),
        (True, False, "role-start"),
        (False, True, "role-start"),
        (True, True, "role-start"),
        (False, True, "session-create"),
        (True, True, "session-create"),
    ],
)
async def test_role_start_distinguishes_an_absent_agent_from_a_deleted_selection(
    client_for: Any,
    monkeypatch: pytest.MonkeyPatch,
    saved_agent: bool,
    project_default: bool,
    entry: str,
) -> None:
    """A deleted saved selection requires repair while existing project defaults still apply."""
    client = client_for("factory")
    app = client._transport.app
    config = {"host_type": "managed"}
    if project_default:
        config.update(
            agent_id=NATIVE_PARENT_AGENT_ID,
            harness="codex-native",
            model="project-model",
            effort="high",
        )
    created = await client.post(
        "/v1/projects", json={"name": "Role choices", "config": config}, headers=HEADERS
    )
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
    fields: dict[str, Any] = {"name": "Developer"}
    if saved_agent:
        agent_id = uuid.uuid4().hex
        artifacts = app.state.factory.artifact_store
        assert artifacts is not None
        artifacts.put(
            f"{agent_id}/bundle",
            bundle_files(
                {
                    "config.yaml": _spec(
                        "unused-role", "harness: claude-sdk\n    permission_mode: default"
                    )
                }
            ),
        )
        app.state.agent_store.create_user_agent(
            agent_id, "unused-role", f"{agent_id}/bundle", owner=ALICE
        )
        fields["agent_id"] = agent_id
    role = await client.post(f"/v1/projects/{pid}/identities", json=fields, headers=HEADERS)
    assert role.status_code == 200, role.text
    if session_id := role.json()["active_session_id"]:
        assert await app.state.factory.conversation_store.delete_conversation(session_id)
    if saved_agent:
        assert app.state.agent_store.delete(agent_id)
    _online_host(app, monkeypatch)
    if entry == "session-create":
        started = await client.post(
            "/v1/sessions",
            headers=HEADERS,
            json={"project_id": pid, "project_identity_id": role.json()["id"]},
        )
    else:
        started = await _start(client, pid, role.json()["id"])
    if saved_agent and not project_default:
        assert started.status_code == 400, started.text
        assert started.json()["error"] == {
            "code": "factory_role_agent_required",
            "message": "Choose an agent for the Developer",
        }
        assert app.state.factory.conversation_store.list_conversations().data == []
    else:
        assert started.status_code == (201 if entry == "session-create" else 200), started.text
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["id" if entry == "session-create" else "session_id"]
        )
        assert session is not None
        stored = app.state.factory.identities.get_identity(pid, role.json()["id"])
        assert stored is not None
        # A role created with no agent of its own runs the project's default, as a
        # copy minted for it; a project without one gives the role a copy of the native
        # default its host resolves.
        expected = (
            stored.agent_id
            if not saved_agent and project_default
            else NATIVE_PARENT_AGENT_ID
            if project_default
            else _native_copy_id(pid, role.json()["id"], CLAUDE_NATIVE_AGENT_NAME)
        )
        assert session.agent_id == expected
        if project_default:
            assert session.harness_override == "codex-native"
            assert session.model_override == "project-model"
            assert session.reasoning_effort == "high"


# Guards that a sandbox project's role launches its own sandbox; missed because role starts
# build their create fields apart from the project create that already does this.
@pytest.mark.parametrize(
    "placement",
    [
        "sandbox",
        "sharded-sandbox",
        "sharded-keyed-sandbox",
        "sharded-keyed-sandbox-http",
        "before-reply",
        "launch-failed",
        "move-failed",
        "lost-bind",
        "shared-lost-bind",
        "cancel-bind",
        "remote",
        "unbound",
        "connected-host",
    ],
)
async def test_a_role_in_a_sandbox_project_launches_its_own_sandbox(
    client_for: Any, monkeypatch: pytest.MonkeyPatch, placement: str
) -> None:
    from unittest.mock import Mock

    from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
    from omnigent.entities import NewConversationItem
    from omnigent.planes.api import RoleSessionReply
    from omnigent.server.managed_hosts import parse_sandbox_config
    from omnigent.server.routes import _host_launch
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.conversation_store import STARTUP_LABEL

    client = client_for("factory")
    app = client._transport.app
    monkeypatch.setattr(_host_launch, "_host_sharded", placement.startswith("sharded-"))
    app.state.sandbox_config = parse_sandbox_config(
        {
            "server_url": "https://managed-test.example.com",
            "providers": [{"provider": "modal"}, {"provider": "daytona"}],
        }
    )
    launches: list[dict[str, Any]] = []
    store = app.state.factory.conversation_store
    identities = app.state.factory.identities
    created = asyncio.Event()
    observed = asyncio.Event()
    snapshots = []
    fail_launch = placement in {"launch-failed", "move-failed"}

    async def record_launch(**kwargs: Any) -> None:
        launches.append(kwargs)
        if placement == "before-reply":
            await created.wait()
        if (placement == "before-reply" or fail_launch) and len(launches) == 1:
            session = store.get_conversation(kwargs["session_id"])
            identity = identities.get_identity(pid, LEAD_IDENTITY_UUID)
            snapshots.append((session, identity.active_session_id))
            observed.set()
            if fail_launch:
                kwargs["tracker"].fail(session.id, "provisioning failed")

    launch_task = Mock(wraps=routes_core._start_managed_launch_task)
    monkeypatch.setattr(routes_core, "_start_managed_launch_task", launch_task)
    monkeypatch.setattr(routes_core, "_run_managed_launch", record_launch)
    repository = {"url": "https://git.example.com/team/app.git", "branch": "main"}
    config: dict[str, Any] = {"agent_id": PROJECT_AGENT_ID, "repository": repository}
    if placement not in {"connected-host", "move-failed"}:
        config.update(host_id="__sandbox__", sandbox_provider="daytona")
    else:
        config.update(host_id=_online_host(app, monkeypatch), workspace="/work/app")
    pid = (
        await client.post("/v1/projects", json={"name": "P", "config": config}, headers=HEADERS)
    ).json()["id"]
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
    headers = HEADERS.copy()
    if placement == "sharded-keyed-sandbox-http":
        _use_role_form(client, "http")
    slice_key = "a" * 32
    if placement.startswith("sharded-keyed-"):
        headers[OMNIGENT_SLICE_KEY_HEADER] = slice_key
    create = app.state.role_sessions.create
    bind = Mock(wraps=identities.set_active_session)
    monkeypatch.setattr(identities, "set_active_session", bind)
    if placement == "before-reply":

        async def withhold_reply(request):
            reply = await create(request)
            created.set()
            await asyncio.wait_for(observed.wait(), timeout=5)
            return reply

        monkeypatch.setattr(app.state.role_sessions, "create", withhold_reply)
    elif fail_launch:
        app.state.startup_inputs = app.state.session_inputs
    elif placement == "cancel-bind":
        from tests.server.routes.test_projects_crud import _collect_discovery_events

        app.state.startup_inputs = app.state.session_inputs
        paused, release, committed = threading.Event(), threading.Event(), threading.Event()
        set_labels = store.set_labels

        def pause_startup_write(conversation_id, updates, updated_at=None):
            if STARTUP_LABEL in updates:
                paused.set()
                assert release.wait(budget(10))
            set_labels(conversation_id, updates, updated_at)
            if STARTUP_LABEL in updates:
                committed.set()

        monkeypatch.setattr(store, "set_labels", pause_startup_write)
        notifications = []
        monkeypatch.setattr(
            routes_core.session_triggers,
            "notify",
            lambda event_type, session_id, **_: notifications.append((event_type, session_id)),
        )
        async with _collect_discovery_events(ALICE) as events:
            start = asyncio.create_task(_start(client, pid, "orchestrator", headers))
            try:
                assert await asyncio.to_thread(paused.wait, budget(10))
                [candidate] = store.list_conversations().data
                assert app.state.permission_store.list_for_session(candidate.id)[0]
                closing = asyncio.create_task(app.state.role_session_create.aclose())
                # Give an unjoined shutdown time to delete the row before the write starts.
                await asyncio.wait({closing}, timeout=budget(0.5))
            finally:
                release.set()
            await closing
            cancelled = await start
            assert not cancelled.is_success, cancelled.text
            assert await asyncio.to_thread(committed.wait, budget(10))
        assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id is None
        assert store.get_conversation(candidate.id) is None
        assert app.state.permission_store.list_for_session(candidate.id)[0] == []
        assert store.get_labels(candidate.id, (*candidate.labels, STARTUP_LABEL)) == {}
        assert ("session.created", candidate.id) not in notifications
        assert {"type": "session_added", "session_id": candidate.id} not in events
        assert launches == []
        return
    elif placement in {"lost-bind", "shared-lost-bind"}:
        winner = store.create_conversation(
            project_id=pid,
            agent_id=PROJECT_AGENT_ID,
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )

        session_create = app.state.session_create

        async def win_before_create(*args, **kwargs):
            if placement == "shared-lost-bind":
                await poll_until_async(
                    lambda: any(slot.shared for slot in app.state.role_sessions._starts.values()),
                    timeout_s=5,
                )
            assert identities.set_active_session(pid, LEAD_IDENTITY_UUID, winner.id, expected=None)
            return await session_create(*args, **kwargs)

        count = 2 if placement == "shared-lost-bind" else 1
        with monkeypatch.context() as patch:
            patch.setattr(app.state, "session_create", win_before_create)
            starts = await asyncio.gather(
                *(_start(client, pid, "orchestrator", headers) for _ in range(count))
            )
        launch_task.assert_not_called()
        for response in starts:
            assert response.status_code == 200, response.text
            assert response.json()["session_id"] == winner.id and not response.json()["created"]
        assert bind.call_count == 2  # The winner and one unsuccessful claim.
        loser = store.get_conversation(bind.call_args.args[2])
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in loser.labels
        if placement == "lost-bind":
            assert loser.archived
            return
        assert identities.release_active_session(pid, LEAD_IDENTITY_UUID, winner.id)
    elif placement == "remote":

        async def remote_create(request):
            reply = await create(RoleSessionRequest.model_validate_json(request.model_dump_json()))
            bind.assert_not_called()
            return RoleSessionReply.model_validate_json(reply.model_dump_json())

        app.state.role_sessions = SimpleNamespace(create=remote_create)
    elif placement == "unbound":
        # A local managed create that never reaches bind() must still check authority.
        session_create = app.state.session_create
        candidates = []

        async def create_without_bind(context, *args, **kwargs):
            del context.state.bind_role_session
            candidates.append(await session_create(context, *args, **kwargs))
            return candidates[-1]

        async def refuse(request):
            raise OmnigentError("Account authority is unavailable", code=ErrorCode.UNAUTHORIZED)

        monkeypatch.setattr(app.state, "session_create", create_without_bind)
        monkeypatch.setattr(app.state.role_sessions, "_validate_authority", refuse)
        refused = await _start(client, pid, "orchestrator", headers)
        assert refused.status_code == 401, refused.text
        bind.assert_not_called()
        [candidate] = candidates
        assert store.get_conversation(candidate.id).archived
        assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id is None
        return

    started = await _start(client, pid, "orchestrator", headers)
    assert started.status_code == 200, started.text
    session_id = started.json()["session_id"]
    if placement == "shared-lost-bind":
        assert started.json()["created"] and session_id not in {winner.id, loser.id}
        assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id == session_id
    if placement == "before-reply":
        [(session, active)] = snapshots
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in session.labels
        assert active == session.id == session_id
    if placement in {"remote", "before-reply"}:
        bind.assert_called_once_with(pid, LEAD_IDENTITY_UUID, session_id, expected=None)
        assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id == session_id
    if placement == "move-failed":
        assert store.get_conversation(session_id).host_id == config["host_id"]
        [message] = store.append(
            session_id,
            [NewConversationItem(response_id="resp_review", **_message("Review this."))],
        )
        path = f"/v1/sessions/{session_id}"
        released = await client.patch(path, headers=HEADERS, json={"runner_id": ""})
        assert released.status_code == 200, released.text
        moved = await client.post(f"{path}/managed-host", headers=HEADERS, json={})
        assert moved.status_code == 202, moved.text
    if fail_launch:
        await poll_until_async(
            lambda: (
                (session := store.get_conversation(session_id)).runner_id is None
                and session.host_id is None
                and session.labels.get(STARTUP_LABEL) == "failed"
            ),
            timeout_s=5,
        )
        assert snapshots[0][1] == session_id
        restarted = await _start(client, pid, "orchestrator")
        assert restarted.status_code == 200, restarted.text
        if placement == "move-failed":
            assert restarted.json() == {**started.json(), "created": False}
            assert store.get_item(session_id, message.id) == message
            assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id == session_id
            bind.assert_called_once_with(pid, LEAD_IDENTITY_UUID, session_id, expected=None)
            return
        replacement = restarted.json()["session_id"]
        assert replacement != session_id and restarted.json()["created"]
        assert identities.get_identity(pid, LEAD_IDENTITY_UUID).active_session_id == replacement
        assert launch_task.call_count == 2
        return
    if placement != "connected-host":
        await poll_until_async(lambda: launches, timeout_s=5)
        (launch,) = launches
        assert [(repo.url, repo.branch) for repo in launch["repos"]] == [
            tuple(repository.values())
        ]
        assert launch["provider"] == "daytona"
        if OMNIGENT_SLICE_KEY_HEADER in headers:
            assert launch["host_id"]
            assert launch["host_id"] != slice_key
        else:
            assert launch["host_id"] is None
    else:
        assert launches == []


@pytest.mark.parametrize(
    "state",
    [
        "healthy",
        "stop_on_archive",
        "stop_when_archived",
        "factory-off",
        "adoption-timeout",
        "split-db",
        "expired",
        "offline",
        "release-fails",
        "release-raises",
        "cancel-reuse",
        "cancel-reuse-after-commit",
        "cancel-release",
        "agent-changed",
        "concurrent",
        "reuse-unarchive",
        "undo-grace",
        "undo",
        "self-archive",
        "live-runner",
        "late-turn",
        "withdrawn",
        "missing-time",
    ],
)
async def test_restart_stopped_role_sandbox(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    state: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from unittest.mock import AsyncMock, Mock

    from omnigent.server import managed_hosts
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.server.routes import sessions
    from omnigent.server.routes._sessions import helpers, orchestration
    from omnigent.server.routes.sessions import routes_core
    from omnigent.stores.conversation_store import ROLE_LAUNCH_WITHDRAWN_LABEL_KEY, STARTUP_LABEL
    from tests.server.helpers import FakeSandboxLauncher
    from tests.server.test_managed_hosts import _registering_host

    marker = managed_hosts.REQUESTED_HOST_ID_LABEL_KEY
    if state == "split-db":
        conversations = SqlAlchemyConversationStore(db_uri, f"sqlite:///{tmp_path}/sessions.db")
        client = client_for("factory", conversations=conversations)
    else:
        client = client_for("" if state == "factory-off" else "factory")
    app = client._transport.app
    factory = app.state.factory
    store = factory.conversation_store
    hosts = app.state.host_store
    launches = []
    schedule = routes_core._start_managed_launch_task

    def track(session_id, *args, **kwargs):
        if state == "split-db" and launches:
            store.set_labels(session_id, {marker: "another-host"})
        task = schedule(session_id, *args, **kwargs)
        launches.append(task)
        return task

    monkeypatch.setattr(routes_core, "_start_managed_launch_task", track)

    def register(invocation):
        if state == "late-turn" and len(launcher.provisioned_names) == 2:
            monkeypatch.setitem(orchestration._session_status_cache, old.id, "running")
        if state == "agent-changed" and len(launcher.provisioned_names) == 2:
            heartbeat = hosts.get_host(old.host_id).updated_at + 30
            hosts.heartbeat(old.host_id, observed_at=heartbeat)
        _registering_host(hosts)(invocation)

    class ArchiveStoppingLauncher(FakeSandboxLauncher):
        def stop_when_archived(self, *, owner: str, configured: bool) -> bool:
            return True

    launcher_type = (
        ArchiveStoppingLauncher if state == "stop_when_archived" else FakeSandboxLauncher
    )
    launcher = launcher_type(on_host_start=register, can_resume=True)
    app.state.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            "https://sandbox.example.test",
            lambda: launcher,
            3600,
            provider="modal",
            stop_on_archive=state in {"stop_on_archive", "undo", "undo-grace"},
        )
    )
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(
        project_id, config={"host_type": "managed", "agent_id": PROJECT_AGENT_ID}, user_id=ALICE
    )

    if state == "factory-off":
        from omnigent.factory import identity_sessions

        wait = AsyncMock(wraps=identity_sessions.wait_for_local_role_starts)
        lookup = Mock(wraps=orchestration._stopped_role_sandbox)
        monkeypatch.setattr(identity_sessions, "wait_for_local_role_starts", wait)
        monkeypatch.setattr(orchestration, "_stopped_role_sandbox", lookup)
        created = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "host_type": "managed"},
            headers=HEADERS,
        )
        assert created.status_code == 201, created.text
        await asyncio.gather(*launches)
        assert len(launcher.provisioned_names) == 1
        wait.assert_not_called()
        lookup.assert_not_called()
        return

    async def start():
        response = await _start(client, project_id, "orchestrator")
        assert response.status_code == 200, response.text
        await asyncio.gather(*launches)
        session = store.get_conversation(response.json()["session_id"])
        assert session.host_id and hosts.get_host(session.host_id)
        return session

    async def stop() -> None:
        # Sandbox handoff follows an explicit archive, rather than pausing the Lead.
        identity = factory.identities.get_identity(project_id, "orchestrator")
        session_id = identity.active_session_id
        archived = await client.patch(
            f"/v1/sessions/{session_id}", json={"archived": True}, headers=HEADERS
        )
        assert archived.status_code == 200, archived.text
        store.set_labels(session_id, {ARCHIVED_AT_LABEL_KEY: archive_time})

    old = await start()
    archive_time = "1"
    end_grace = asyncio.Event()
    if state in {"undo-grace", "undo"}:
        # Keep the restart one second into Undo and hold teardown until the test releases it.
        archive_time = str(old.updated_at)
        monkeypatch.setattr(orchestration, "now_epoch", lambda: old.updated_at + 1)
        clock = SimpleNamespace(**vars(asyncio))
        grace = sessions._ARCHIVE_STOP_UNDO_GRACE_S
        clock.sleep = lambda delay: end_grace.wait() if delay == grace else asyncio.sleep(delay)
        monkeypatch.setattr(orchestration, "asyncio", clock)
    path = f"/v1/sessions/{old.id}"
    runner = token_bound_runner_id("old-runner")
    has_runner = state in {"reuse-unarchive", "undo-grace", "undo", "self-archive", "live-runner"}
    if has_runner:
        assert store.set_runner_id(old.id, runner)
    if state == "live-runner":
        store.touch_runner_liveness([runner], old.updated_at)
    if state == "self-archive":
        store.set_session_live_status(old.id, "running")
        headers = {
            **HEADERS,
            ORCHESTRATION_SOURCE_HEADER: old.id,
            RUNNER_TUNNEL_TOKEN_HEADER: "old-runner",
        }
        archived = await client.patch(path, headers=headers, json={"archived": True})
        assert archived.status_code == 200, archived.text
        store.set_labels(old.id, {ARCHIVED_AT_LABEL_KEY: "1"})
    else:
        await stop()
    if state == "withdrawn":
        # A late bind is still waiting for the withdrawn launch to roll it back.
        store.set_labels(old.id, {ROLE_LAUNCH_WITHDRAWN_LABEL_KEY: "1"})
    if state == "missing-time":
        store.delete_label(old.id, ARCHIVED_AT_LABEL_KEY)
    if state == "agent-changed":
        projects.update(
            project_id,
            config={"host_type": "managed", "agent_id": IDENTITY_AGENT_ID},
            user_id=ALICE,
        )
    if state == "release-raises":
        app.state.startup_inputs = app.state.session_inputs
        monkeypatch.setattr(
            managed_hosts, "terminate_managed_host", AsyncMock(side_effect=RuntimeError)
        )
    if state in {
        "offline",
        "release-fails",
        "release-raises",
        "cancel-release",
        "late-turn",
    }:
        hosts.set_offline(old.host_id)
    handoff = Mock(wraps=store.handoff_archived_host)
    monkeypatch.setattr(store, "handoff_archived_host", handoff)
    if state == "split-db":
        store.set_labels(old.id, {marker: old.host_id})
    if state == "expired":
        from omnigent.stores import host_store

        heartbeat = hosts.get_host(old.host_id).updated_at
        expired = heartbeat + host_store.HOST_LIVENESS_TTL_S + 1
        monkeypatch.setattr(
            host_store, "now_epoch", lambda: expired if handoff.called else heartbeat
        )
    released = []

    def terminate(sandbox_id: str) -> None:
        active = factory.identities.get_identity(project_id, "orchestrator").active_session_id
        released.append((sandbox_id, active, store.get_conversation(active).host_id))
        if state == "release-fails":
            raise RuntimeError("provider unavailable")

    monkeypatch.setattr(launcher, "terminate", terminate)
    if state.startswith("cancel-reuse"):
        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame
        from tests.server.helpers import install_recording_runner, register_test_runner
        from tests.server.integration.test_session_orchestration import (
            _answer_workspace_and_launch,
        )
        from tests.server.integration.test_sessions_permissions import _register_online_host
        from tests.server.routes.test_sessions_runner_relay import _HeartbeatStreamResponse

        def answer(connection, payload):
            frame = decode_host_frame(payload)
            if isinstance(frame, HostLaunchRunnerFrame):
                register_test_runner(app, token_bound_runner_id(frame.binding_token), owner=ALICE)
            _answer_workspace_and_launch(connection, payload)

        _register_online_host(app, old.host_id, ALICE)
        monkeypatch.setattr(app.state.host_registry, "send_text", answer)
    if state == "cancel-reuse-after-commit":
        loop = asyncio.get_running_loop()
        dispatch = loop.run_in_executor

        def cancel_on_result(executor, func, *args):
            future = dispatch(executor, func, *args)
            if getattr(func, "keywords", {}).get("reuse"):
                # Register before the launch task can resume from the completed worker.
                future.add_done_callback(lambda _: launches[-1].cancel())
            return future

        monkeypatch.setattr(loop, "run_in_executor", cancel_on_result)
    if state.startswith("cancel-"):
        app.state.startup_inputs = app.state.session_inputs
        entered, proceed, committed = threading.Event(), threading.Event(), threading.Event()

        def paused_handoff(*args, **kwargs):
            entered.set()
            assert proceed.wait(timeout=budget(10))
            result = handoff(*args, **kwargs)
            committed.set()
            return result

        monkeypatch.setattr(store, "handoff_archived_host", paused_handoff)
        response = await _start(client, project_id, "orchestrator")
        assert response.status_code == 200, response.text
        shutdown = None
        try:
            assert await asyncio.to_thread(entered.wait, budget(10))
            task = launches[-1]
            entry = app.state.managed_launches.get(response.json()["session_id"])
            if state == "cancel-reuse":
                monkeypatch.setattr(helpers, "_MANAGED_LAUNCH_FAILURE_RECORD_TIMEOUT_S", 0.05)
                shutdown = asyncio.create_task(sessions.cancel_managed_launch_tasks())
                await asyncio.wait_for(asyncio.shield(shutdown), timeout=budget(0.5))
                assert any(
                    record.levelname == "WARNING"
                    and "1 managed launch task(s) still running" in record.getMessage()
                    for record in caplog.records
                )
                assert task in helpers._managed_launch_tasks and not task.done()
            elif state == "cancel-release":
                task.cancel()
                await asyncio.sleep(0)
        finally:
            proceed.set()
            if shutdown is not None:
                await shutdown
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await asyncio.to_thread(committed.wait, budget(10))
        new = store.get_conversation(response.json()["session_id"])
        assert store.get_conversation(old.id).host_id is None
        if state.startswith("cancel-reuse"):
            assert new.host_id == old.host_id and not released
            assert entry.settled.is_set() and entry.error is None
            assert entry.bound.is_set() and entry.host_id == old.host_id
            assert new.runner_id and app.state.tunnel_registry.get(new.runner_id)
            connection = app.state.host_registry.get(new.host_id)
            await app.state.startup_inputs._recover_session(app, new.id, connection)
            assert STARTUP_LABEL not in store.get_conversation(new.id).labels
            recording = install_recording_runner(monkeypatch)
            done = asyncio.Event()
            monkeypatch.setattr(
                recording.client, "stream", Mock(return_value=_HeartbeatStreamResponse(done))
            )
            async with recording.client:
                try:
                    sent = await client.post(
                        f"/v1/sessions/{new.id}/events", headers=HEADERS, json=_message("Resume")
                    )
                    assert sent.status_code == 202, sent.text
                    assert ("POST", f"/v1/sessions/{new.id}/events") in recording.requests
                finally:
                    done.set()
        else:
            assert new.host_id and new.host_id != old.host_id
            assert released == [("sb-fake-1", new.id, new.host_id)]
        assert new.labels.get(STARTUP_LABEL) != "failed"
        return
    if state in {"healthy", "adoption-timeout"}:
        from omnigent.factory import identity_sessions

        reads = Mock(wraps=store.get_conversation)
        monkeypatch.setattr(store, "get_conversation", reads)
        if state == "adoption-timeout":
            monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 0.05)
            caplog.set_level("INFO", logger=identity_sessions.__name__)
        lifecycle = identity_sessions._identity_lifecycle_lock(project_id, "orchestrator")
        wait = lifecycle.wait_for_starts
        reached = asyncio.Event()
        create = app.state.role_sessions.create

        async def waiting(timeout):
            reached.set()
            await wait(timeout)

        async def delayed_reply(request):
            reply = await create(request)
            if state == "adoption-timeout":
                # Adoption cannot finish until the background launch proceeds on its own.
                await asyncio.wait_for(launches[-1], budget(5))
            else:
                launches[-1].add_done_callback(lambda _: reached.set())
                await asyncio.wait_for(reached.wait(), budget(5))
            return reply

        monkeypatch.setattr(lifecycle, "wait_for_starts", waiting)
        if state == "adoption-timeout":
            # Only a remote start still waits for the create reply before binding.
            app.state.role_sessions = SimpleNamespace(create=delayed_reply)
        else:
            monkeypatch.setattr(app.state.role_sessions, "create", delayed_reply)
    if state == "concurrent":
        # Two independent creators. The HTTP loser stays unarchived and launches first.
        _use_role_form(client, "http")
        peer = client_for("factory")
        peer._transport.app.state.sandbox_config = app.state.sandbox_config
        create = app.state.role_sessions.create
        launch = routes_core._run_managed_launch
        winner = None

        async def race(request):
            nonlocal winner
            winner = await _start(peer, project_id, "orchestrator")
            return await create(request)

        async def launch_loser_first(**kwargs):
            if kwargs["host_store"] is not hosts:
                await asyncio.wait_for(loser_done.wait(), timeout=5)
            await launch(**kwargs)
            loser_done.set()

        loser_done = asyncio.Event()
        monkeypatch.setattr(app.state.role_sessions, "create", race)
        monkeypatch.setattr(routes_core, "_run_managed_launch", launch_loser_first)
    factory_progress = []
    if state == "stop_when_archived":
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()

        def build_launcher():
            if threading.get_ident() != loop_thread:
                ready = threading.Event()
                loop.call_soon_threadsafe(ready.set)
                factory_progress.append(ready.wait(timeout=budget(5)))
            return launcher

        app.state.sandbox_config.default.launcher_factory = build_launcher
    new = await start()
    if state == "stop_when_archived":
        assert factory_progress and all(factory_progress)
    assert new.id != old.id
    if state == "concurrent":
        assert len(launcher.provisioned_names) == 2
        assert new.id == winner.json()["session_id"]
        assert new.host_id == old.host_id
        assert released == []
    elif state in {"healthy", "reuse-unarchive"}:
        assert len(launcher.provisioned_names) == 1
        assert (new.host_id, new.workspace) == (old.host_id, old.workspace)
        if state == "reuse-unarchive":
            restored = await client.patch(path, headers=HEADERS, json={"archived": False})
            assert restored.status_code == 200, restored.text
            assert not store.get_conversation(old.id).archived
            # Resume on a new sandbox and replay the message as the resume picker does.
            app.state.startup_inputs = app.state.session_inputs
            attached = await client.post(f"{path}/managed-host", headers=HEADERS, json={})
            assert attached.status_code == 202, attached.text
            await asyncio.gather(*launches)
            assert store.get_conversation(old.id).host_id not in (None, new.host_id)
            message = _message("Resume")
            sent = await client.post(f"{path}/events", headers=HEADERS, json=message)
            assert sent.status_code == 202 and sent.json()["queued"], sent.text
            [pending] = store.list_pending_inputs(old.id)
            assert pending.data.content == message["data"]["content"]
            assert pending.status == "in_progress"
            return
        reads.assert_any_call(new.id, label_keys=())
        await stop()
        _use_role_form(client, "http")
        assert (await start()).host_id == old.host_id
        assert len(launcher.provisioned_names) == 1
        assert released == []
    else:
        assert len(launcher.provisioned_names) == 2
        assert new.host_id != old.host_id
        if state in {"offline", "expired", "release-fails", "agent-changed"}:
            assert released == [("sb-fake-1", new.id, new.host_id)]
            if state == "release-fails":
                assert "Failed to terminate managed sandbox sb-fake-1" in caplog.text
            return
        if state == "release-raises":
            assert "Failed to release stopped role sandbox" in caplog.text
            assert store.get_conversation(old.id).host_id is None
            assert new.labels.get(STARTUP_LABEL) != "failed"
            return
        if state in {"stop_on_archive", "stop_when_archived"}:
            assert hosts.get_host(new.host_id).sandbox_id == "sb-fake-2"
        if state == "missing-time":
            assert not [record for record in caplog.records if record.exc_info]
            store.set_labels(old.id, {ARCHIVED_AT_LABEL_KEY: "unknown"})
            assert orchestration._stopped_role_sandbox(old.id, new, ALICE, store, hosts) is None
        if state == "undo":
            undone = await client.patch(path, headers=HEADERS, json={"archived": False})
            assert undone.status_code == 200, undone.text
        source = store.get_conversation(old.id)
        assert (source.host_id, source.workspace) == (old.host_id, old.workspace)
        if has_runner:
            assert source.runner_id == runner
        if state == "undo":
            assert not source.archived and hosts.get_host(old.host_id)
        if state == "undo-grace":
            stop_runner = AsyncMock(return_value=True)
            monkeypatch.setattr(sessions, "_stop_session_host_runner", stop_runner)
            end_grace.set()
            try:
                await orchestration._pending_archive_stops[old.id]
            finally:
                # An acknowledged stop keeps its marker until a disconnect consumes it, and
                # none runs here. Drop it so later tests in this process see a clean cache.
                sessions._intentional_stop_sessions.pop(old.id, None)
            assert stop_runner.await_args.args[:3] == (old.id, old.host_id, runner)
            assert launcher.stopped == ["sb-fake-1"]
        assert released == []
        if state == "split-db":
            assert source.labels[marker] == old.host_id
            assert new.labels[marker] == "another-host"
            return
        if state == "adoption-timeout":
            assert "Timed out waiting for role starts" in caplog.text
        assert handoff.call_count == {"late-turn": 1, "adoption-timeout": 2}.get(state, 0)


async def _filed_session(client: httpx.AsyncClient, project_id: str, **fields: Any) -> str:
    response = await client.post(
        "/v1/sessions", json={"project_id": project_id, **fields}, headers=HEADERS
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


async def test_list_and_watch_keep_factory_root_sharing_metadata_stable(
    client_for: Any, db_uri: str
) -> None:
    client = client_for("factory")
    active_project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    root_id = await _filed_session(client, active_project_id, agent_id=PROJECT_AGENT_ID)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(BOB)
    permissions.grant(BOB, root_id, LEVEL_READ)

    def watched_rows(session_ids: list[str]) -> dict[str, dict[str, Any]]:
        with TestClient(client._transport.app).websocket_connect(
            "/v1/sessions/updates", headers=HEADERS
        ) as socket:
            socket.send_json({"type": "watch", "session_ids": session_ids})
            snapshot = socket.receive_json()
        assert snapshot["type"] == "snapshot"
        return {row["id"]: row for row in snapshot["items"]}

    async def listed_rows(kind: str) -> dict[str, dict[str, Any]]:
        response = await client.get(f"/v1/sessions?kind={kind}&limit=1000", headers=HEADERS)
        assert response.status_code == 200, response.text
        return {row["id"]: row for row in response.json()["data"]}

    # An owned root with a historical direct grant is filtered even when it is
    # the only row in the authorization batch.
    assert (await listed_rows("default"))[root_id]["shared_with_others"] is False
    assert watched_rows([root_id])[root_id]["shared_with_others"] is False

    child = conversations.create_conversation(
        kind="sub_agent",
        title="child",
        parent_conversation_id=root_id,
        project_id=active_project_id,
        agent_id=IDENTITY_AGENT_ID,
    )
    permissions.grant(ALICE, child.id, LEVEL_OWNER)
    all_rows = await listed_rows("any")
    assert {root_id, child.id} <= all_rows.keys()
    assert all_rows[root_id]["shared_with_others"] is False
    assert watched_rows([root_id, child.id])[root_id]["shared_with_others"] is False

    # Projects opted out of Factory keep their stored session grants.
    inactive_project = await client.post(
        "/v1/projects",
        json={"name": "Opt out", "config": {"agent_id": PROJECT_AGENT_ID}},
        headers=HEADERS,
    )
    assert inactive_project.status_code == 200, inactive_project.text
    inactive_project_id = inactive_project.json()["id"]
    inactive_root_id = await _filed_session(client, inactive_project_id, agent_id=PROJECT_AGENT_ID)
    permissions.grant(BOB, inactive_root_id, LEVEL_READ)
    assert (await listed_rows("default"))[inactive_root_id]["shared_with_others"] is True
    assert watched_rows([inactive_root_id])[inactive_root_id]["shared_with_others"] is True


# A role session stays in its Factory project on every move path, which the UI's row gate
# can't promise for a family's hidden role member or for API callers.
async def test_role_sessions_stay_in_their_project_on_single_family_and_bulk_moves(
    client_for: Any, db_uri: str
) -> None:
    on = client_for(f"factory,{Feature.SIBLING_SESSIONS.value}")
    project_id, identity_id = await _project_with_identity(on, db_uri, factory_on=True)
    second = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=ALICE, name="Engineer", agent_id=IDENTITY_AGENT_ID
    )
    elsewhere = await on.post("/v1/projects", json={"name": "Elsewhere"}, headers=HEADERS)
    assert elsewhere.status_code == 200, elsewhere.text
    other_id = elsewhere.json()["id"]
    plain = await _filed_session(on, project_id, agent_id=PROJECT_AGENT_ID)
    solo_plain = await _filed_session(on, project_id, agent_id=PROJECT_AGENT_ID)
    solo_role = await _filed_session(on, project_id, project_identity_id=identity_id)
    hidden_role = await _filed_session(on, project_id, project_identity_id=second.id)
    conversations = SqlAlchemyConversationStore(db_uri)
    # The plain session was created first, so it represents the family the role joins.
    conversations.add_new_sibling(plain, hidden_role, user_id=ALICE, move_existing=True)
    assert [m.id for m in conversations.get_session_family(plain)] == [plain, hidden_role]

    async def move(client: httpx.AsyncClient, session_id: str, target: str) -> httpx.Response:
        return await client.patch(
            f"/v1/sessions/{session_id}", json={"project_id": target}, headers=HEADERS
        )

    for session_id in (solo_role, plain):
        for target in (other_id, ""):
            refused = await move(on, session_id, target)
            assert refused.status_code == 409, refused.text
            assert refused.json()["error"]["code"] == "conflict"
            assert "Factory role's session stays in its project" in refused.text
    kept = await move(on, solo_role, project_id)
    assert kept.status_code == 200, kept.text
    # The destination is still checked: another owner's project or an unknown id is a 404.
    foreign = await on.post("/v1/projects", json={"name": "Not yours"}, headers=AS_BOB)
    assert foreign.status_code == 200, foreign.text
    for destination in (foreign.json()["id"], uuid.uuid4().hex):
        missing = await move(on, solo_plain, destination)
        assert missing.status_code == 404, missing.text
        unchanged = conversations.get_conversation(solo_plain)
        assert unchanged is not None and unchanged.project_id == project_id
    # Joining a nest copies the source's project, so it can't pull a role session out.
    outside = await _filed_session(on, other_id, agent_id=PROJECT_AGENT_ID)
    nested = await on.patch(
        f"/v1/sessions/{solo_role}", json={"nest_source_id": outside}, headers=HEADERS
    )
    assert nested.status_code == 409, nested.text
    assert "Factory role's session stays in its project" in nested.text
    still_home = conversations.get_conversation(solo_role)
    assert still_home is not None and still_home.project_id == project_id
    assert still_home.family_id is None
    # A role session can still join a nest inside its own project.
    third = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=ALICE, name="Designer", agent_id=IDENTITY_AGENT_ID
    )
    joining_role = await _filed_session(on, project_id, project_identity_id=third.id)
    host = await _filed_session(on, project_id, agent_id=PROJECT_AGENT_ID)
    joined = await on.patch(
        f"/v1/sessions/{joining_role}", json={"nest_source_id": host}, headers=HEADERS
    )
    assert joined.status_code == 200, joined.text
    # A refused move writes nothing, not even the runner detach it carries.
    assert conversations.set_runner_id(solo_role, "f" * 32)
    before = conversations.get_conversation(solo_role)
    items_before = (await on.get(f"/v1/sessions/{solo_role}", headers=HEADERS)).json()["items"]
    combined = await on.patch(
        f"/v1/sessions/{solo_role}",
        json={"project_id": other_id, "runner_id": ""},
        headers=HEADERS,
    )
    assert combined.status_code == 409, combined.text
    after = conversations.get_conversation(solo_role)
    assert after == before and after is not None and after.runner_id == "f" * 32
    shown = (await on.get(f"/v1/sessions/{solo_role}", headers=HEADERS)).json()
    assert shown["items"] == items_before
    # A bulk move sends one request per session: only the plain session leaves.
    bulk = await asyncio.gather(*(move(on, s, other_id) for s in (solo_plain, solo_role, plain)))
    assert [r.status_code for r in bulk] == [200, 409, 409]
    stored = {s: conversations.get_conversation(s) for s in (plain, solo_role, hidden_role)}
    assert all(row is not None and row.project_id == project_id for row in stored.values())

    # Deleting the project archives and unfiles each family in one request, a role's included.
    writer = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=ALICE, name="Writer", agent_id=IDENTITY_AGENT_ID
    )
    leaving_role = await _filed_session(on, project_id, project_identity_id=writer.id)
    unfile = {"archived": True, "project_id": "", "labels": {"omni_project": ""}}
    deleting = await on.patch(f"/v1/sessions/{leaving_role}", json=unfile, headers=HEADERS)
    assert deleting.status_code == 200, deleting.text
    left = conversations.get_conversation(leaving_role)
    assert left is not None and left.archived and left.project_id is None
    # Archiving a representative unfiles its family, so a live role sibling still holds it.
    holding = await on.patch(f"/v1/sessions/{plain}", json=unfile, headers=HEADERS)
    assert holding.status_code == 409, holding.text
    assert {m.project_id for m in conversations.get_session_family(plain)} == {project_id}

    # With Factory off, the same moves succeed within the route's statement budget.
    off = client_for(Feature.SIBLING_SESSIONS.value)
    with recorded_statements(db_uri) as statements:
        moved = await move(off, solo_role, other_id)
    assert moved.status_code == 200, moved.text
    # An exact real-route SQL budget: the off path reads no session owner. Five are the
    # Mac Chrome write middleware's one-time look at this session's provenance stamp on a
    # fresh app, which it then remembers.
    assert len(statements) == 71, statements
    unfiled = await move(off, plain, "")
    assert unfiled.status_code == 200, unfiled.text
    assert {m.project_id for m in conversations.get_session_family(plain)} == {None}


@pytest.mark.parametrize("hide_codex", [False, True], ids=["prefer-codex", "hidden-from-picker"])
async def test_new_role_honors_host_compatible_deployment_default(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, hide_codex: bool
) -> None:
    monkeypatch.setitem(
        AGENT_SPECS, uuid.uuid4().hex, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    app.state.picker_curation = replace(
        app.state.picker_curation,
        default_agent_name=None if hide_codex else CODEX_NATIVE_AGENT_NAME,
        restrict_to_agent_names=(CLAUDE_NATIVE_AGENT_NAME,) if hide_codex else (),
    )
    project, identity = await _project_without_agents(client, db_uri)
    host_id = _online_host(app, monkeypatch)
    app.state.host_store.update_harness_readiness(
        host_id, {"codex-native": True, "claude-native": not hide_codex}
    )
    SqlAlchemyProjectStore(db_uri).update(
        project, user_id=ALICE, config={"host_id": host_id, "workspace": "/work/p"}
    )
    reply = await _start(client, project, identity)
    assert reply.status_code == 200, reply.text
    session = app.state.factory.conversation_store.get_conversation(reply.json()["session_id"])
    assert (
        app.state.factory.agent_store.get_for_factory(session.agent_id).name
        == CODEX_NATIVE_AGENT_NAME
    )


async def test_roles_without_a_project_default_run_their_own_copies_of_the_host_default(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no default named, a role's first start gives it its own copy of the native
    default its host resolves; a later start on that host reuses the copy, and a host
    that lacks the harness moves the role to a copy of the one it has. The earlier
    copy stays for the sessions that ran it."""
    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    agents = SqlAlchemyAgentStore(db_uri)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    project_id, pm = await _project_without_agents(client, db_uri)
    created = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "QA"}, headers=HEADERS
    )
    assert created.status_code == 200, created.text
    # Creation mints nothing: a role without a named default inherits until it starts.
    assert created.json()["agent_id"] is None
    assert created.json()["agent_is_role_copy"] is False
    qa = created.json()["id"]
    _online_host(app, monkeypatch)

    def copy_of(identity_id: str, agent_name: str) -> str:
        return _native_copy_id(project_id, identity_id, agent_name)

    # Each role's first start gives it a copy of the claude default and runs that copy.
    started = {identity: await _start(client, project_id, identity) for identity in (pm, qa)}
    for identity, reply in started.items():
        assert reply.status_code == 200, reply.text
        session = store.get_conversation(reply.json()["session_id"])
        assert session is not None
        assert session.agent_id == copy_of(identity, CLAUDE_NATIVE_AGENT_NAME)
        assert identities.get_identity(project_id, identity).agent_id == session.agent_id
    claude_pm, claude_qa = (
        copy_of(pm, CLAUDE_NATIVE_AGENT_NAME),
        copy_of(qa, CLAUDE_NATIVE_AGENT_NAME),
    )
    assert claude_pm != claude_qa
    for copy_id in (claude_pm, claude_qa):
        minted = app.state.agent_store.get_for_factory(copy_id)
        assert minted is not None and minted.project_id is not None
        assert minted.name == CLAUDE_NATIVE_AGENT_NAME
    listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    assert listed.status_code == 200, listed.text
    roles = [item for item in listed.json()["data"] if item["name"] in {"Reviewer", "QA"}]
    assert len(roles) == 2 and all(item["agent_is_role_copy"] for item in roles)
    personal = {item.id for item in app.state.agent_store.list_user_agents(ALICE).data}
    assert not {claude_pm, claude_qa} & personal

    # A second start on the same host, once its session has ended, reuses the copy and
    # adds no agent row.
    project_agents = {item.id for item in agents.list_project_agents(ALICE, project_id).data}
    for identity in (pm, qa):
        session_id = started[identity].json()["session_id"]
        assert await store.delete_conversation(session_id)
        again = await _start(client, project_id, identity)
        assert again.status_code == 200, again.text
        assert store.get_conversation(again.json()["session_id"]).agent_id == copy_of(
            identity, CLAUDE_NATIVE_AGENT_NAME
        )
        assert await store.delete_conversation(again.json()["session_id"])
    assert {item.id for item in agents.list_project_agents(ALICE, project_id).data} == (
        project_agents
    )

    # A codex-only host moves the role to its copy of codex; the claude copy stays.
    codex_host = _online_host(app, monkeypatch)
    app.state.host_store.upsert_on_connect(
        codex_host,
        "Codex host",
        ALICE,
        configured_harnesses={"claude-native": "binary-missing", "codex-native": True},
    )
    identities.update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": codex_host},
    )
    moved = await _start(client, project_id, pm)
    assert moved.status_code == 200, moved.text
    session = store.get_conversation(moved.json()["session_id"])
    assert session is not None
    assert (session.host_id, session.agent_id) == (
        codex_host,
        copy_of(pm, CODEX_NATIVE_AGENT_NAME),
    )
    assert identities.get_identity(project_id, pm).agent_id == copy_of(pm, CODEX_NATIVE_AGENT_NAME)
    assert agents.get_for_factory(claude_pm) is not None

    # The codex copy is deleted from under the role: its next start recreates the same copy,
    # and the session runs it.
    codex_copy = copy_of(pm, CODEX_NATIVE_AGENT_NAME)
    assert await store.delete_conversation(moved.json()["session_id"])
    removed = await client.delete(
        f"/v1/agents/{codex_copy}", params={"force": "true"}, headers=HEADERS
    )
    assert removed.status_code == 200, removed.text
    assert agents.get_for_factory(codex_copy) is None
    recreated = await _start(client, project_id, pm)
    assert recreated.status_code == 200, recreated.text
    session = store.get_conversation(recreated.json()["session_id"])
    assert session is not None and session.agent_id == codex_copy
    assert agents.get_for_factory(codex_copy) is not None


async def test_concurrent_first_starts_of_a_role_share_one_copy(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two starts of one role with no copy yet end on one copy, and both sessions run it."""
    client = client_for("factory")
    app = client._transport.app
    project_id, pm = await _project_without_agents(client, db_uri)
    _online_host(app, monkeypatch)

    first, second = await asyncio.gather(
        _start(client, project_id, pm), _start(client, project_id, pm)
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    store = app.state.factory.conversation_store
    copy_id = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    assert {
        store.get_conversation(first.json()["session_id"]).agent_id,
        store.get_conversation(second.json()["session_id"]).agent_id,
    } == {copy_id}
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, pm)
    assert stored is not None and stored.agent_id == copy_id


async def test_a_native_default_that_cannot_be_copied_runs_by_reference(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native default whose copy would load differently is run as it is, and the role
    stays without an agent of its own, as before roles had copies."""
    from omnigent.factory import role_agents

    monkeypatch.setattr(role_agents, "_loads_like_the_copy", lambda bundle: False)
    client = client_for("factory")
    app = client._transport.app
    project_id, pm = await _project_without_agents(client, db_uri)
    _online_host(app, monkeypatch)
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    session = app.state.factory.conversation_store.get_conversation(started.json()["session_id"])
    assert session is not None and session.agent_id == NATIVE_AGENT_ID
    assert SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, pm).agent_id is None


async def test_a_copy_holding_role_pinned_to_an_offline_host_is_refused(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role that claimed its native copy and is pinned to a host that went offline is
    refused the way a role without a copy is, and no session is persisted."""
    client = client_for("factory")
    app = client._transport.app
    project_id, pm = await _project_without_agents(client, db_uri)
    host = _online_host(app, monkeypatch)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": host},
    )
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    store = app.state.factory.conversation_store
    assert await store.delete_conversation(started.json()["session_id"])
    app.state.host_store.set_offline(host)
    sessions_before = len(store.list_conversations().data)
    refused = await _start(client, project_id, pm)
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["code"] == "factory_role_agent_required", refused.text
    assert refused.json()["error"]["message"] == "Connect a host to start the Reviewer"
    assert len(store.list_conversations().data) == sessions_before


@pytest.mark.parametrize(
    ("moves", "expect_conflict", "resolved"),
    [
        (["codex"], False, ["claude", "codex"]),
        (["codex", "claude"], True, ["claude", "codex"]),
    ],
    ids=["one-move", "moved-back"],
)
async def test_a_host_change_during_a_copy_never_runs_the_new_hosts_native_by_reference(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    moves: list[str],
    expect_conflict: bool,
    resolved: list[str],
) -> None:
    """The owner moves a role to another host while a copy is being made, at the copy's
    artifact boundary. The role then runs its copy of the new host's default, or the
    start is refused with a retryable conflict, and never runs that default by reference
    while the role holds the old copy."""
    from omnigent.factory import role_agents

    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    project_id, pm = await _project_without_agents(client, db_uri)
    host_claude = _online_host(app, monkeypatch)
    # A second online host of the owner's: host names are unique per owner, so it is
    # registered by hand rather than through the helper that names every host alike.
    from omnigent.host.frames import HostHelloFrame

    host_codex = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(
        host_codex,
        "Codex host",
        ALICE,
        configured_harnesses={"claude-native": "binary-missing", "codex-native": True},
    )
    app.state.host_registry.register(
        host_codex,
        type("FakeWS", (), {"send_text": lambda self, d: None, "receive_text": lambda self: ""})(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host_codex),
        owner=ALICE,
    )
    identities.update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": host_claude},
    )
    hosts = {"claude": host_claude, "codex": host_codex}

    def move_host(target: str) -> None:
        identities.update_identity(
            project_id,
            pm,
            actor_user_id=ALICE,
            session_overrides={"workspace": "/work/reviewer", "host_id": hosts[target]},
        )

    pending_moves = [lambda target=target: move_host(target) for target in moves]
    original_copy = role_agents.copy_agent_bundle

    def copy_at_the_boundary(*args: Any, **kwargs: Any) -> Any:
        # Runs inside each copy, after its bundle is read and before the copy is stored.
        if pending_moves:
            pending_moves.pop(0)()
        return original_copy(*args, **kwargs)

    monkeypatch.setattr(role_agents, "copy_agent_bundle", copy_at_the_boundary)
    # Each host's default is resolved once per start: a refresh after a claim resolves only a
    # host the start has not yet seen.
    from omnigent.factory import identity_sessions

    resolutions: list[str] = []
    resolve_default = identity_sessions.default_project_agent

    def counting_resolution(request: Any, factory: Any, host_id: Any, **kwargs: Any) -> Any:
        resolutions.append(next(name for name, host in hosts.items() if host == host_id))
        return resolve_default(request, factory, host_id, **kwargs)

    monkeypatch.setattr(identity_sessions, "default_project_agent", counting_resolution)
    started = await _start(client, project_id, pm)
    assert resolutions == resolved, resolutions
    if expect_conflict:
        assert started.status_code == 409, started.text
        assert started.json()["error"]["code"] == "conflict", started.text
        assert store.list_conversations().data == []
        return
    assert started.status_code == 200, started.text
    session = store.get_conversation(started.json()["session_id"])
    assert session is not None
    codex_copy = _native_copy_id(project_id, pm, CODEX_NATIVE_AGENT_NAME)
    assert (session.host_id, session.agent_id) == (host_codex, codex_copy)
    assert session.agent_id != codex_agent_id
    assert identities.get_identity(project_id, pm).agent_id == codex_copy


@pytest.mark.parametrize("named", [True, False], ids=["named-default", "automatic-copy"])
async def test_a_role_on_its_copy_of_the_canonical_native_default_starts_again(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, named: bool
) -> None:
    """Production seeds native agents under their built-in ids, so a role's copy of one can
    carry the id an automatic native copy has. Such a role starts again and again on that
    copy, with no conflict and no agent writes after its first start."""
    import re

    from omnigent.db.utils import builtin_agent_id

    canonical = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    monkeypatch.delitem(AGENT_SPECS, NATIVE_AGENT_ID)
    monkeypatch.setitem(
        AGENT_SPECS, canonical, (CLAUDE_NATIVE_AGENT_NAME, "harness: claude-native")
    )
    client = client_for("factory")
    app = client._transport.app
    created = await client.post("/v1/projects", json={"name": "Canonical"}, headers=HEADERS)
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    config: dict[str, Any] = {"workspace": "/work/p"}
    if named:
        config["agent_id"] = canonical
    patched = await client.patch(f"/v1/projects/{pid}", json={"config": config}, headers=HEADERS)
    assert patched.status_code == 200, patched.text
    app.state.factory.settings.update(pid, actor_user_id=ALICE, changes={"enabled": True})
    role = await client.post(
        f"/v1/projects/{pid}/identities", json={"name": "Developer"}, headers=HEADERS
    )
    assert role.status_code == 200, role.text
    role_id = role.json()["id"]
    # A named default's copy is the named default's copy, whatever native agent it is.
    copy_id = (
        role_agent_id(current_workspace_id(), pid, identity_key(role_id) or role_id, canonical)
        if named
        else _native_copy_id(pid, role_id, CLAUDE_NATIVE_AGENT_NAME)
    )
    assert role.json()["agent_id"] == (copy_id if named else None)
    _online_host(app, monkeypatch)
    store = app.state.factory.conversation_store
    agent_rows: set[str] = set()
    for attempt in range(3):
        with recorded_statements(db_uri) as statements:
            started = await _start(client, pid, role_id)
        assert started.status_code == 200, started.text
        session = store.get_conversation(started.json()["session_id"])
        assert session is not None and session.agent_id == copy_id
        agent_writes = [
            statement
            for statement in statements
            if is_write_statement(statement) and re.search(r"\bagents\b", statement)
        ]
        if attempt:
            assert agent_writes == [], agent_writes
        agent_rows = {
            item.id for item in app.state.agent_store.list_project_agents(ALICE, pid).data
        }
        assert await store.delete_conversation(started.json()["session_id"])
    assert copy_id in agent_rows


@pytest.mark.parametrize("later", ["replaced", "removed"])
async def test_a_named_native_copy_survives_a_later_default_change(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """A role's copy of a named default that is a canonical native agent is that default's
    copy: once the default is replaced or removed it stays on the role, reads as a
    choice, and is not redirected to another agent or to the host's native default."""
    from omnigent.db.utils import builtin_agent_id

    canonical = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    monkeypatch.delitem(AGENT_SPECS, NATIVE_AGENT_ID)
    monkeypatch.setitem(
        AGENT_SPECS, canonical, (CLAUDE_NATIVE_AGENT_NAME, "harness: claude-native")
    )
    client = client_for("factory")
    app = client._transport.app
    created = await client.post("/v1/projects", json={"name": "Named native"}, headers=HEADERS)
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    patched = await client.patch(
        f"/v1/projects/{pid}",
        json={"config": {"host_type": "managed", "workspace": "/work/p", "agent_id": canonical}},
        headers=HEADERS,
    )
    assert patched.status_code == 200, patched.text
    app.state.factory.settings.update(pid, actor_user_id=ALICE, changes={"enabled": True})
    role = await client.post(
        f"/v1/projects/{pid}/identities", json={"name": "PM"}, headers=HEADERS
    )
    assert role.status_code == 200, role.text
    role_id = role.json()["id"]
    named_copy = role_agent_id(
        current_workspace_id(), pid, identity_key(role_id) or role_id, canonical
    )
    assert role.json()["agent_id"] == named_copy
    first = await _start(client, pid, role_id)
    assert first.status_code == 200, first.text
    store = app.state.factory.conversation_store
    assert store.get_conversation(first.json()["session_id"]).agent_id == named_copy
    assert await store.delete_conversation(first.json()["session_id"])

    change: dict[str, Any] = {"host_type": "managed", "workspace": "/work/p"}
    if later == "replaced":
        change["agent_id"] = IDENTITY_AGENT_ID
    changed = await client.patch(f"/v1/projects/{pid}", json={"config": change}, headers=HEADERS)
    assert changed.status_code == 200, changed.text
    started = await _start(client, pid, role_id)
    assert started.status_code == 200, started.text
    session = store.get_conversation(started.json()["session_id"])
    assert session is not None and session.agent_id == named_copy
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(
        pid, identity_key(role_id) or role_id
    )
    assert stored is not None and stored.agent_id == named_copy
    listed = await client.get(f"/v1/projects/{pid}/identities", headers=HEADERS)
    pm = next(item for item in listed.json()["data"] if item["name"] == "PM")
    assert pm["agent_id"] == named_copy and pm["agent_is_role_copy"] is False
    assert app.state.factory.agent_store.get_for_factory(named_copy) is not None


async def test_an_automatic_copy_cannot_be_chosen_explicitly(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retained automatic copy is Factory's to move, not an owner's choice: explicitly
    choosing a role's own copy, or another role's, is refused, and the role keeps the
    copy its host gives it. Keeping its current agent is no new choice and passes."""
    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    project_id, pm = await _project_without_agents(client, db_uri)
    created = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "QA"}, headers=HEADERS
    )
    assert created.status_code == 200, created.text
    qa = created.json()["id"]
    dual_host = _online_host(app, monkeypatch)
    codex_host = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(
        codex_host,
        "Codex host",
        ALICE,
        configured_harnesses={"claude-native": "binary-missing", "codex-native": True},
    )
    from omnigent.host.frames import HostHelloFrame

    app.state.host_registry.register(
        codex_host,
        type("FakeWS", (), {"send_text": lambda self, d: None, "receive_text": lambda self: ""})(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=codex_host),
        owner=ALICE,
    )
    codex_copy = _native_copy_id(project_id, pm, CODEX_NATIVE_AGENT_NAME)
    claude_copy = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    other_copy = _native_copy_id(project_id, qa, CLAUDE_NATIVE_AGENT_NAME)

    def pin(host: str) -> None:
        identities.update_identity(
            project_id,
            pm,
            actor_user_id=ALICE,
            session_overrides={"workspace": "/work/reviewer", "host_id": host},
        )

    # A codex-only host gives the role its codex copy; a dual host then gives it claude,
    # and the codex copy stays on the role.
    pin(codex_host)
    first = await _start(client, project_id, pm)
    assert first.status_code == 200, first.text
    assert await store.delete_conversation(first.json()["session_id"])
    assert identities.get_identity(project_id, pm).agent_id == codex_copy
    pin(dual_host)
    second = await _start(client, project_id, pm)
    assert second.status_code == 200, second.text
    assert store.get_conversation(second.json()["session_id"]).agent_id == claude_copy
    assert await store.delete_conversation(second.json()["session_id"])
    assert identities.get_identity(project_id, pm).agent_id == claude_copy
    assert app.state.agent_store.get_for_factory(codex_copy) is not None

    # The owner may not choose the retained codex copy, nor another role's copy.
    refused = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={"agent_id": codex_copy},
        headers=HEADERS,
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"]["code"] == "invalid_input", refused.text
    assert "automatic copy" in refused.json()["error"]["message"], refused.text
    other_role = await _start(client, project_id, qa)
    assert other_role.status_code == 200, other_role.text
    assert await store.delete_conversation(other_role.json()["session_id"])
    refused_other = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={"agent_id": other_copy},
        headers=HEADERS,
    )
    assert refused_other.status_code == 400, refused_other.text
    assert identities.get_identity(project_id, pm).agent_id == claude_copy

    # Equivalent spellings of a copy's id name the same copy, so they meet the same refusal.
    dashed = lambda value: f"{value[:8]}-{value[8:12]}-{value[12:16]}-{value[16:20]}-{value[20:]}"  # noqa: E731
    for copy in (codex_copy, other_copy):
        for spelling in (copy.upper(), dashed(copy), f"ag_{copy}"):
            spelled = await client.patch(
                f"/v1/projects/{project_id}/identities/{pm}",
                json={"agent_id": spelling},
                headers=HEADERS,
            )
            assert spelled.status_code == 400, (spelling, spelled.text)
            assert spelled.json()["error"]["code"] == "invalid_input", spelled.text
            assert "automatic copy" in spelled.json()["error"]["message"], spelled.text
    assert identities.get_identity(project_id, pm).agent_id == claude_copy

    # The role keeps its current agent, and its next start runs that copy.
    kept = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={"agent_id": claude_copy},
        headers=HEADERS,
    )
    assert kept.status_code == 200, kept.text
    again = await _start(client, project_id, pm)
    assert again.status_code == 200, again.text
    assert store.get_conversation(again.json()["session_id"]).agent_id == claude_copy


def _codex_only_host(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> str:
    """An online host of Alice's that has only Codex: Claude's binary is missing."""
    from omnigent.host.frames import HostHelloFrame

    host_id = uuid.uuid4().hex
    app.state.host_store.upsert_on_connect(
        host_id,
        "Codex host",
        ALICE,
        configured_harnesses={"claude-native": "binary-missing", "codex-native": True},
    )
    app.state.host_registry.register(
        host_id,
        type("FakeWS", (), {"send_text": lambda self, d: None, "receive_text": lambda self: ""})(),
        HostHelloFrame(version="0.1.0", frame_protocol_version=1, name=host_id),
        owner=ALICE,
    )
    return host_id


async def test_a_copy_moved_by_patch_is_judged_on_its_new_host(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role on its automatic Claude copy, moved by PATCH to a Codex-only host with a
    Codex mode, is accepted; its views report Codex, the PATCH mints nothing, and the next
    start runs its Codex copy. An explicit selection and a named default's copy still
    validate against their own harness."""
    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    project_id, pm = await _project_without_agents(client, db_uri)
    claude_host = _online_host(app, monkeypatch)
    codex_host = _codex_only_host(app, monkeypatch)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": claude_host},
    )
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    claude_copy = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    assert store.get_conversation(started.json()["session_id"]).agent_id == claude_copy
    assert await store.delete_conversation(started.json()["session_id"])
    rows_before = {
        item.id for item in app.state.agent_store.list_project_agents(ALICE, project_id).data
    }

    moved = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={
            "session_overrides": {
                "workspace": "/work/reviewer",
                "host_id": codex_host,
                "permission_mode": "read-only",
            }
        },
        headers=HEADERS,
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["effective_harness"] == "codex-native", moved.text
    assert moved.json()["agent_id"] == claude_copy
    listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    [role] = [item for item in listed.json()["data"] if item["id"] == pm]
    assert role["effective_harness"] == "codex-native"
    placement = await client.get(
        f"/v1/projects/{project_id}/factory/identities/{pm}/placement", headers=HEADERS
    )
    assert placement.status_code == 200, placement.text
    assert placement.json()["agent_name"] == f"{CODEX_NATIVE_AGENT_NAME} (server default)"
    assert {
        item.id for item in app.state.agent_store.list_project_agents(ALICE, project_id).data
    } == rows_before

    restarted = await _start(client, project_id, pm)
    assert restarted.status_code == 200, restarted.text
    session = store.get_conversation(restarted.json()["session_id"])
    codex_copy = _native_copy_id(project_id, pm, CODEX_NATIVE_AGENT_NAME)
    assert (session.host_id, session.agent_id) == (codex_host, codex_copy)
    assert app.state.agent_store.get_for_factory(claude_copy) is not None


async def test_an_explicit_or_named_copy_still_validates_against_its_own_harness(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex mode moved to a Codex-only host is refused while the role runs an explicit
    Claude agent, or a copy of a named Claude default: neither inherits the host."""
    client = client_for("factory")
    app = client._transport.app
    project_id, pm = await _project_without_agents(client, db_uri)
    _online_host(app, monkeypatch)
    codex_host = _codex_only_host(app, monkeypatch)
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identities.update_identity(project_id, pm, actor_user_id=ALICE, agent_id=IDENTITY_AGENT_ID)
    refused = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={
            "session_overrides": {
                "workspace": "/work/reviewer",
                "host_id": codex_host,
                "permission_mode": "read-only",
            }
        },
        headers=HEADERS,
    )
    assert refused.status_code == 400, refused.text
    assert identities.get_identity(project_id, pm).agent_id == IDENTITY_AGENT_ID


async def test_a_retained_copy_is_judged_while_no_native_default_resolves(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restarting with OMNIGENT_SEEDED_AGENTS="" suppresses the native names, so no host
    default resolves, but the role's project-scoped Claude copy stays usable and its
    next Start keeps running it. The views and the permission edit must judge that same
    copy, not report the role as unavailable."""
    from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS

    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    project_id, pm = await _project_without_agents(client, db_uri)
    host = _online_host(app, monkeypatch)
    identities.update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": host},
    )
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    claude_copy = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    assert store.get_conversation(started.json()["session_id"]).agent_id == claude_copy
    assert await store.delete_conversation(started.json()["session_id"])

    # The seeder keeps the native rows but suppresses their names from default selection,
    # which is what OMNIGENT_SEEDED_AGENTS="" does to the host default.
    app.state.suppressed_agent_names = frozenset(
        native.agent_name for native in NATIVE_CODING_AGENTS
    )
    placement = await client.get(
        f"/v1/projects/{project_id}/factory/identities/{pm}/placement", headers=HEADERS
    )
    assert placement.status_code == 200, placement.text
    assert "agent" not in placement.json()["unavailable"], placement.text
    assert placement.json()["agent_name"] == CLAUDE_NATIVE_AGENT_NAME
    listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    [role] = [item for item in listed.json()["data"] if item["id"] == pm]
    assert role["effective_harness"] == "claude-native"
    assert "plan" in role["available_permission_modes"]

    saved = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={
            "session_overrides": {
                "workspace": "/work/reviewer",
                "host_id": host,
                "permission_mode": "plan",
            }
        },
        headers=HEADERS,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective_permission_mode"] == "plan"
    restarted = await _start(client, project_id, pm)
    assert restarted.status_code == 200, restarted.text
    session = store.get_conversation(restarted.json()["session_id"])
    assert (session.host_id, session.agent_id) == (host, claude_copy)
    assert identities.get_identity(project_id, pm).agent_id == claude_copy


async def test_an_edited_copy_is_what_the_views_judge_and_start_runs(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner edits a role's automatic Claude copy to Codex through the agent route, while
    the host still prefers Claude with both harnesses available. Start reuses that copy, so
    the views and the permission edit must judge the Codex copy, and Start must run it with
    the mode they accepted."""
    codex_agent_id = uuid.uuid4().hex
    monkeypatch.setitem(
        AGENT_SPECS, codex_agent_id, (CODEX_NATIVE_AGENT_NAME, "harness: codex-native")
    )
    client = client_for("factory")
    app = client._transport.app
    store = app.state.factory.conversation_store
    project_id, pm = await _project_without_agents(client, db_uri)
    host = _online_host(app, monkeypatch)
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        pm,
        actor_user_id=ALICE,
        session_overrides={"workspace": "/work/reviewer", "host_id": host},
    )
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    copy_id = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    assert store.get_conversation(started.json()["session_id"]).agent_id == copy_id
    assert await store.delete_conversation(started.json()["session_id"])

    edited = await client.patch(
        f"/v1/agents/{copy_id}", json={"harness": "codex-native"}, headers=HEADERS
    )
    assert edited.status_code == 200, edited.text

    # Outcome 1: the views judge the edited copy's Codex harness.
    listed = await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
    [role] = [item for item in listed.json()["data"] if item["id"] == pm]
    assert role["effective_harness"] == "codex-native", role
    assert "read-only" in role["available_permission_modes"]
    assert "plan" not in role["available_permission_modes"]
    # Outcome 2: the placement names the role's native default, as an unset role is.
    placement = await client.get(
        f"/v1/projects/{project_id}/factory/identities/{pm}/placement", headers=HEADERS
    )
    assert placement.status_code == 200, placement.text
    # The copy is named as the unset role it inherits, as before roles had copies; the
    # views and the edit judge the copy itself, which is outcomes 1 and 3.
    assert placement.json()["agent_name"] == f"{CLAUDE_NATIVE_AGENT_NAME} (server default)"
    # Outcome 3: the Codex mode is accepted by the permission edit.
    saved = await client.patch(
        f"/v1/projects/{project_id}/identities/{pm}",
        json={
            "session_overrides": {
                "workspace": "/work/reviewer",
                "host_id": host,
                "permission_mode": "read-only",
            }
        },
        headers=HEADERS,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective_harness"] == "codex-native"
    # Outcome 4: Start runs the edited copy, with the mode accepted above.
    restarted = await _start(client, project_id, pm)
    assert restarted.status_code == 200, restarted.text
    session = store.get_conversation(restarted.json()["session_id"])
    assert (session.host_id, session.agent_id) == (host, copy_id)


async def test_an_automatic_copy_is_named_as_the_unset_role_it_inherits(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A role's placement label reads the same to the owner and to a Manager before its first
    start and after it claims its automatic copy: the copy is named as the unset role it
    inherits from, the host's default, as before roles had copies."""
    from omnigent.factory.identity_store import identity_key

    client = client_for("factory")
    app = client._transport.app
    project_id, pm = await _project_without_agents(client, db_uri)
    _online_host(app, monkeypatch)
    _share(db_uri, project_id, LEVEL_MANAGE)

    async def labels() -> tuple[dict[str, Any], dict[str, Any]]:
        url = f"/v1/projects/{project_id}/factory/identities/{pm}/placement"
        owner = await client.get(url, headers=HEADERS)
        manager = await client.get(url, headers=AS_BOB)
        assert owner.status_code == 200 and manager.status_code == 200, (owner.text, manager.text)
        return (
            {"agent_name": owner.json()["agent_name"], "unavailable": owner.json()["unavailable"]},
            {
                "agent_name": manager.json()["agent_name"],
                "unavailable": manager.json()["unavailable"],
            },
        )

    before = await labels()
    assert before[0]["agent_name"] == f"{CLAUDE_NATIVE_AGENT_NAME} (server default)"
    started = await _start(client, project_id, pm)
    assert started.status_code == 200, started.text
    copy_id = _native_copy_id(project_id, pm, CLAUDE_NATIVE_AGENT_NAME)
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(
        project_id, identity_key(pm) or pm
    )
    assert stored is not None and stored.agent_id == copy_id
    assert await app.state.factory.conversation_store.delete_conversation(
        started.json()["session_id"]
    )
    assert await labels() == before
