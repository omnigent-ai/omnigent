"""Sessions started as a Factory project identity: its overrides, label and binding."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import traceback
import uuid
from collections.abc import AsyncIterator, Collection
from contextvars import ContextVar
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI, Request
from sqlalchemy.exc import SQLAlchemyError

from omnigent.entities.conversation import MessageData
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID, SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.session_overlay import identity_create_fields
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.planes.api import PLANE_API_VERSION, RoleSessionRequest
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
    UnifiedAuthProvider,
)
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.session import bundle_files
from tests._helpers.statements import recorded_statements
from tests.factory.test_session_ids import DECIMAL, OWNER, _project
from tests.server.routes.test_factory_routes import AS_BOB, BOB, _from_agent, _share, _token_only

pytestmark = pytest.mark.asyncio

ALICE = "alice@example.com"
PROJECT_AGENT_ID = "187b7cb7ac30abf4debfaa578d052ec6"
IDENTITY_AGENT_ID = "287b7cb7ac30abf4debfaa578d052ec6"
NATIVE_AGENT_ID = "387b7cb7ac30abf4debfaa578d052ec6"
BYPASS_AGENT_ID = "487b7cb7ac30abf4debfaa578d052ec6"
YOLO_AGENT_ID = "587b7cb7ac30abf4debfaa578d052ec6"
SDK_BYPASS_AGENT_ID = "687b7cb7ac30abf4debfaa578d052ec6"
NATIVE_PARENT_AGENT_ID = "787b7cb7ac30abf4debfaa578d052ec6"
SDK_PARENT_AGENT_ID = "887b7cb7ac30abf4debfaa578d052ec6"
# The sub-agents each parent agent declares; all but ``careful`` opt into skipping approval.
SUB_AGENTS = {
    "careful": "harness: claude-sdk\n    permission_mode: default",
    "default_native": "harness: codex-native",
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


def _spec(name: str, executor: str, sub_agents: Collection[str] = ()) -> bytes:
    tools = f"tools:\n  agents: [{', '.join(sub_agents)}]\n" if sub_agents else ""
    return f"spec_version: 1\nname: {name}\nexecutor:\n  config:\n    {executor}\n{tools}".encode()


HEADERS = {"X-Forwarded-Email": ALICE}


@pytest_asyncio.fixture
async def client_for(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    clients: list[httpx.AsyncClient] = []

    def make(
        features: str,
        *,
        conversations: SqlAlchemyConversationStore | None = None,
        permissions: SqlAlchemyPermissionStore | None = None,
        plane: str = "all",
        authenticated: bool = True,
        seed_agents: bool = True,
        host_sharded: bool = False,
    ) -> httpx.AsyncClient:
        """A server with *features*. Without *authenticated*, it has no sign-in, like a
        local server for one person."""
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        agents = SqlAlchemyAgentStore(db_uri)
        for agent_id, (name, executor) in (AGENT_SPECS if seed_agents else {}).items():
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
            host_store=HostStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header") if authenticated else None,
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
            plane=plane,
            host_sharded=host_sharded,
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
        await client.aclose()
        client._transport.app.state.factory.close()


async def _project_with_identity(
    client: httpx.AsyncClient, db_uri: str, *, factory_on: bool
) -> tuple[str, str]:
    response = await client.post(
        "/v1/projects",
        json={"name": "Board", "config": {"agent_id": PROJECT_AGENT_ID, "workspace": "/work/p"}},
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    project_id = response.json()["id"]
    if factory_on:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    identity = SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Reviewer",
        agent_id=IDENTITY_AGENT_ID,
        session_overrides={"workspace": "/work/reviewer"},
    )
    return project_id, identity.id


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
    ],
)
async def test_clients_cant_set_the_identity_label(
    client_for: Any, db_uri: str, label: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    attribution = label in (FACTORY_STARTED_BY_LABEL_KEY, FACTORY_STOPPED_BY_LABEL_KEY)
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


def _use_role_form(client: httpx.AsyncClient, form: str) -> None:
    if form == "http":
        app = client._transport.app
        internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))
        app.state.role_sessions = HttpRoleSessions(
            token="role-test-token", transport=httpx.ASGITransport(app=internal)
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
            "deadline-cancel",
            "deadline-lost",
            "deadline-retry",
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
        if (state, form) != ("deadline-cancel", "http")
    ]
    + [("placed-lead-no-runner", form) for form in ("inprocess", "http")]
    + [
        ("placed-lead-other-replica", "inprocess"),
        ("placed-lead-starting", "inprocess"),
        ("placed-lead-managed-offline", "inprocess"),
        ("placed-lead-managed-offline", "automatic"),
    ],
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
    _use_role_form(first, form)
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

            def connect_managed_host(invocation):
                from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS

                _register_online_host(app, invocation.host_id, ALICE)
                app.state.host_registry.get(invocation.host_id).hello.capabilities = [
                    CAP_MCP_REGISTRY,
                    CAP_TCP_EGRESS,
                ]

            launcher = FakeSandboxLauncher(
                on_host_start=lambda invocation: loop.call_soon_threadsafe(
                    connect_managed_host, invocation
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
        if state == "placed-lead-managed-offline":
            from omnigent.mcp_selection import MCP_SELECTION_PREFIX
            from omnigent.server.managed_hosts import (
                REQUESTED_HOST_ID_LABEL_KEY,
                managed_repo_labels,
            )

            store.set_labels(
                session_id,
                {
                    REQUESTED_HOST_ID_LABEL_KEY: host_id,
                    **managed_repo_labels(["https://git.example.test/team/repo.git#main"]),
                    MCP_SELECTION_PREFIX + "launch-service": "1",
                },
            )
        starting = state == "placed-lead-starting"
        if starting:
            store.set_runner_id(session_id, "booting-lead-runner")
            assert app.state.tunnel_registry.get("booting-lead-runner") is None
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

        def answer(connection, payload):
            frame = decode_host_frame(payload)
            if isinstance(frame, HostRunnerStatusFrame):
                if starting:
                    register_test_runner(remote, frame.runner_id, owner=ALICE)
                connection.pending_runner_status[frame.request_id].set_result({"status": "alive"})
                return
            if isinstance(frame, HostLaunchRunnerFrame):
                from omnigent.host.frames import CAP_MCP_REGISTRY, CAP_TCP_EGRESS

                launches.append(frame)
                register_test_runner(
                    remote,
                    token_bound_runner_id(frame.binding_token),
                    owner=ALICE,
                    capabilities=[CAP_MCP_REGISTRY, CAP_TCP_EGRESS],
                )
            _answer_workspace_and_launch(connection, payload)

        monkeypatch.setattr(remote.state.host_registry, "send_text", answer)
        if form == "automatic":
            from omnigent.factory.access import FactoryCaller
            from omnigent.factory.identity_sessions import start_identity_session

            result = await start_identity_session(
                Request({"type": "http", "app": app, "headers": []}),
                app.state.factory,
                FactoryCaller(ALICE, app.state.factory.project(project_id), LEVEL_OWNER),
                identity_id,
                automatic=True,
            )
        else:
            resumed = await _start(first, project_id, identity_id)
            assert resumed.status_code == 200, resumed.text
            result = resumed.json()
        assert (result["session_id"], result["created"]) == (session_id, False)
        assert len(launches) == (0 if remote_role or starting else 1), result
        session = store.get_conversation(session_id)
        assert session is not None and not session.archived
        assert session.runner_id == (
            "remote-lead-runner"
            if remote_role
            else "booting-lead-runner"
            if starting
            else token_bound_runner_id(launches[0].binding_token)
        )
        assert remote.state.tunnel_registry.get(session.runner_id) is not None
        if state == "placed-lead-managed-offline":
            from omnigent.onboarding.sandboxes.base import render_host_config_write_command

            assert hosts.is_online(host_id)
            assert hosts.get_host(host_id).sandbox_id != "sb-stopped-role"
            assert session.host_id == host_id
            assert (
                render_host_config_write_command({"host": {"slice_key_enabled": True}})
                in launcher.commands
            )
            assert any(
                "git clone" in command and "repo.git" in command for command in launcher.commands
            )
            from omnigent.mcp_selection import MCP_SELECTION_HEADER

            bundle = await first.get(
                f"/v1/sessions/{session_id}/agent/contents",
                headers={**HEADERS, MCP_SELECTION_HEADER: "1"},
            )
            assert bundle.status_code == 200, bundle.text
            assert (
                json.loads(bundle.headers[MCP_SELECTION_HEADER])[
                    MCP_SELECTION_PREFIX + "launch-service"
                ]
                == "1"
            )
        assert identities.get_identity(project_id, identity_id).active_session_id == session_id
        return
    if state.startswith("deadline-"):
        # A delayed host reply must still end in adoption or safe disposal without another start.
        from omnigent.factory import identity_sessions, runtime
        from tests._helpers.polling import poll_until_async
        from tests.server.routes.test_factory_identity_routes import _alice_host

        monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 0.2, raising=False)
        if state == "deadline-expired":
            monkeypatch.setattr(runtime, "_ROLE_FINISH_TTL", 0.05)
        if state == "deadline-limit":
            monkeypatch.setattr(runtime, "_ROLE_FINISH_LIMIT", 0)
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
            pending = asyncio.create_task(_start(first, project_id, identity_id))
            try:
                async with asyncio.timeout(10):
                    while not worktrees:
                        await asyncio.sleep(0)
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
                assert len(worktrees) == 1
            finally:
                release.set()
                await asyncio.gather(pending, return_exceptions=True)
                await asyncio.wait_for(
                    asyncio.gather(
                        *app.state.factory._role_finishers.values(), return_exceptions=True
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


@pytest.mark.parametrize(
    "routing",
    [
        "keyed",
        "unkeyed",
        "changed",
        "automatic-unkeyed",
        "public-keyed",
        "public-unkeyed",
        "public-template",
    ],
)
async def test_http_role_create_routes_to_the_saved_host(
    client_for: Any, db_uri: str, routing: str, monkeypatch: pytest.MonkeyPatch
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
        if routing.startswith("public-"):
            from omnigent.server.routes import _host_launch

            factory = left._transport.app.state.factory
            factory._project_store.update(
                project_id,
                user_id=ALICE,
                config={**factory.project(project_id).config, "host_id": host_id},
            )
            monkeypatch.setattr(_host_launch, "_host_sharded", True)
            conversations = SqlAlchemyConversationStore(db_uri)
            template = None
            if routing == "public-template":
                template = conversations.create_conversation(
                    project_id=project_id,
                    agent_id=NATIVE_AGENT_ID,
                    labels={PROJECT_IDENTITY_LABEL_KEY: identity_id},
                )
                left._transport.app.state.permission_store.grant(ALICE, template.id, LEVEL_OWNER)
                factory.identities.set_active_session(project_id, identity_id, template.id)
            keyed = routing != "public-unkeyed"
            headers = HEADERS if keyed else {**HEADERS, OMNIGENT_SLICE_KEY_HEADER: host_id}
            refusal = await _start(left, project_id, identity_id, headers)
            assert refusal.status_code == 400, refusal.text
            error = refusal.json()["error"]
            assert error["code"] == ErrorCode.WRONG_REPLICA
            assert error["slice_key_header"] == OMNIGENT_SLICE_KEY_HEADER
            assert error["slice_key"] == (host_id if keyed else None)
            if template is not None:
                assert not conversations.get_conversation(template.id).archived
                assert (
                    factory.identities.get_identity(project_id, identity_id).active_session_id
                    == template.id
                )
            if routing == "public-unkeyed":
                assert SqlAlchemyConversationStore(db_uri).list_conversations().data == []
                assert (
                    factory.identities.get_identity(project_id, identity_id).active_session_id
                    is None
                )
            replay_headers = dict(HEADERS)
            if error["slice_key"] is not None:
                replay_headers[error["slice_key_header"]] = error["slice_key"]
            started = await _start(right, project_id, identity_id, replay_headers)
            assert started.status_code == 200, started.text
            assert started.json()["created"] is True
            session = SqlAlchemyConversationStore(db_uri).get_conversation(
                started.json()["session_id"]
            )
            assert session and session.host_id == host_id
            if template is not None:
                assert conversations.get_conversation(template.id).archived
                assert (
                    factory.identities.get_identity(project_id, identity_id).active_session_id
                    == session.id
                )
            return

        class RoutedPlane(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
                keys.append(key)
                if routing == "changed" and len(keys) == 1:
                    del request.headers[OMNIGENT_SLICE_KEY_HEADER]
                    target = apps[0]
                else:
                    on_host = key is None if routing.endswith("unkeyed") else key == host_id
                    target = apps[1] if on_host else apps[0]
                if routing == "automatic-unkeyed" and len(keys) == 2:
                    return httpx.Response(503, json={"code": "retry"}, request=request)
                return await httpx.ASGITransport(app=target).handle_async_request(request)

        body = RoleSessionRequest(
            workspace_id=0,
            project_id=project_id,
            identity_id=identity_id,
            start_key=f"{identity_id}:none",
            user_id=ALICE,
            title="Role",
            fields={"agent_id": IDENTITY_AGENT_ID, "host_id": host_id, "workspace": "/work/repo"},
            automatic=routing == "automatic-unkeyed",
        )
        if body.automatic:
            right._transport.app.state.factory.settings.set_role_auto_start(
                project_id, identity_id, actor_user_id=ALICE, allowed=True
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
            if body.automatic:
                with pytest.raises(OmnigentError) as failed:
                    await plane.create(body)
                assert failed.value.code == ErrorCode.RUNNER_UNAVAILABLE
            reply = await plane.create(body)
        assert reply.session_id and not reply.joined
        assert len(SqlAlchemyConversationStore(db_uri).list_conversations().data) == 1
        assert (
            keys
            == {
                "keyed": [host_id],
                "unkeyed": [host_id, None],
                "changed": [host_id, host_id],
                "automatic-unkeyed": [host_id, None, host_id, None],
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
        "revoked-join",
        "revoked-stop",
        "admin-archive",
        "manager-default-agent",
        "manager-empty-object",
    ],
)
async def test_lead_lifecycle_actor_grid(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, form: str, actor: str
) -> None:
    # This real-store security grid guards authority, revocation and provenance across both planes.
    from omnigent.factory.share_provider import SqlProjectShareProvider
    from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL

    client = client_for("factory")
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
    manager = actor in {"manager", "manager-default-agent", "manager-empty-object"}
    allowed = actor == "owner" or manager
    expected = 200 if allowed else 404 if actor == "revoked" else 403
    store = app.state.factory.conversation_store
    factory = app.state.factory
    if actor in {"admin-archive", "revoked-join"}:
        from omnigent.db.utils import get_or_create_engine

        seeded = await _start(client, project_id, "orchestrator")
        assert seeded.status_code == 200, seeded.text
        session_id = seeded.json()["session_id"]
        if actor == "admin-archive":
            SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
            app.state.permission_store.ensure_user(BOB)
            app.state.permission_store.set_admin(BOB, True)
            assert app.state.permission_store.is_admin(BOB)
            response = await client.patch(
                f"/v1/sessions/{session_id}", json={"archived": True}, headers=AS_BOB
            )
            assert response.status_code == 200, response.text
            assert store.get_conversation(session_id).archived
            assert LEAD_IDENTITY_UUID not in factory.project(project_id).config["factory"].get(
                "auto_start_roles", []
            )
        else:
            revoked = []

            def revoke_join(_connection, _cursor, statement, *_args):
                if not revoked and "FROM omnigent_conversation_metadata" in statement:
                    revoked.append(True)
                    SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)

            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "after_cursor_execute", revoke_join)
            try:
                response = await client.post(url, headers=AS_BOB)
            finally:
                sa.event.remove(engine, "after_cursor_execute", revoke_join)
            assert revoked
            assert response.status_code == 403, response.text
            assert not store.get_conversation(session_id).archived
            assert (
                factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
                == session_id
            )
        return
    if actor == "manager":
        empty_stop = await client.post(url + "/stop", headers=AS_BOB)
        assert empty_stop.status_code == 200, empty_stop.text
        assert empty_stop.json()["stopped"] is False
        assert LEAD_IDENTITY_UUID not in factory.project(project_id).config["factory"].get(
            "auto_start_roles", []
        )
    if manager:
        factory.forget_auto_start(project, LEAD_IDENTITY_UUID, actor_user_id=ALICE)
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
    for phase in ("start", "restart"):
        response = await client.post(
            url, headers=headers, **({"json": {}} if actor == "manager-empty-object" else {})
        )
        assert response.status_code == expected, (phase, response.text)
        if not allowed:
            continue
        session_id = response.json()["session_id"]
        session = store.get_conversation(session_id)
        assert store.get_session_owner(session_id, owner_only=True) == ALICE
        assert (session.host_id, session.agent_id, session.workspace) == (
            host_id,
            NATIVE_AGENT_ID if actor == "manager-default-agent" else PROJECT_AGENT_ID,
            "/work/p",
        )
        assert session.labels.get(FACTORY_STARTED_BY_LABEL_KEY) == (BOB if manager else None)
        assert session.labels.get("omnigent.browser_agent_tools") == (None if manager else "on")
        resumed = await client.post(url, headers=headers)
        assert resumed.json() == {**response.json(), "created": False}
        if manager or actor == "owner":
            grants = factory.project(project_id).config["factory"].get("auto_start_roles", [])
            assert (LEAD_IDENTITY_UUID in grants) is (actor == "owner")
        if phase == "start":
            store.update_conversation(session_id, archived=True)
            if actor == "manager":
                keeper = factory.role_keepalive
                keeper.attach(lambda: None)
                try:
                    monkeypatch.setattr(keeper, "_wall_clock", lambda: time.time() + 120)
                    factory.role_owner_available(ALICE)
                    for _ in range(3):
                        await keeper.run_pass()
                    assert store.get_conversation(session_id).archived
                    assert (
                        factory.identities.get_identity(
                            project_id, LEAD_IDENTITY_UUID
                        ).active_session_id
                        == session_id
                    )
                finally:
                    keeper.detach()
    if not allowed:
        seeded = await _start(client, project_id, "orchestrator")
        assert seeded.status_code == 200, seeded.text
        session_id = seeded.json()["session_id"]
    if actor == "manager":
        owner_started = await client.post(url, headers=HEADERS)
        assert owner_started.status_code == 200, owner_started.text
        owner_config = factory.project(project_id).config
        assert LEAD_IDENTITY_UUID in owner_config["factory"]["auto_start_roles"]
        assert (await client.post(url, headers=AS_BOB)).status_code == 200
        assert factory.project(project_id).config == owner_config
        from omnigent.db.query_context import current_query_name
        from omnigent.db.utils import get_or_create_engine

        def refuse_revoke(_connection, _cursor, statement, *_args):
            if (current_query_name() or "").endswith(
                ".set_factory_role_auto_start"
            ) and statement.lstrip().upper().startswith("UPDATE"):
                raise SQLAlchemyError("Synthetic recovery pause failure")

        engine = get_or_create_engine(db_uri)
        sa.event.listen(engine, "before_cursor_execute", refuse_revoke)
        try:
            failed_stop = await client.post(url + "/stop", headers=AS_BOB)
        finally:
            sa.event.remove(engine, "before_cursor_execute", refuse_revoke)
        assert failed_stop.status_code == 503, failed_stop.text
        assert failed_stop.json()["error"]["code"] == "storage_unavailable"
        assert not store.get_conversation(session_id).archived
        assert factory.project(project_id).config == owner_config
    stopped = await client.post(url + "/stop", headers=headers)
    assert stopped.status_code == expected, stopped.text
    session = store.get_conversation(session_id)
    assert session.archived is allowed
    assert session.labels.get(FACTORY_STOPPED_BY_LABEL_KEY) == (BOB if manager else None)
    if allowed:
        assert LEAD_IDENTITY_UUID not in factory.project(project_id).config["factory"].get(
            "auto_start_roles", []
        )
    if actor == "manager":
        keeper = factory.role_keepalive
        keeper.attach(lambda: None)
        try:
            factory.role_owner_available(ALICE)
            for _ in range(3):
                await keeper.run_pass()
            assert store.get_conversation(session_id).archived
            assert (
                factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
                == session_id
            )
        finally:
            keeper.detach()
    if allowed:
        roster_response = (
            await client.get(f"/v1/projects/{project_id}/identities", headers=headers)
        ).json()
        assert roster_response["lead_session_controls"] is True
        roster = roster_response["data"]
        lead = next(item for item in roster if item["is_lead"])
        assert lead["active_session_id"] is None
        assert lead.get("session_stopped_by") == (BOB if manager else None)
    if manager:
        owner_roster = (
            await client.get(f"/v1/projects/{project_id}/identities", headers=HEADERS)
        ).json()["data"]
        owner_lead = next(item for item in owner_roster if item["is_lead"])
        assert owner_lead["active_session_id"] is None
        assert owner_lead["session_stopped_by"] == BOB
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
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.identity_sessions import start_identity_session

    client = client_for("factory")
    app = client._transport.app
    project_id, _role = await _project_with_identity(client, db_uri, factory_on=True)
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
    SqlAlchemyProjectStore(db_uri).update(
        project_id, user_id=ALICE, config={"agent_id": NATIVE_AGENT_ID}
    )
    started = await _start(client, project_id, str(uuid.UUID(LEAD_IDENTITY_UUID)))
    assert started.status_code == 200, started.text
    assert started.json()["identity_id"] == "orchestrator"
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.get_conversation(started.json()["session_id"])
    assert session is not None and (session.agent_id, session.title) == (NATIVE_AGENT_ID, "Lead")
    assert session.labels[PROJECT_IDENTITY_LABEL_KEY] == LEAD_IDENTITY_UUID
    assert session.terminal_launch_args == ["--permission-mode", "default"]
    assert not [key for key in session.labels if "permission_mode" in key]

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
    project_id: str,
    *,
    placed: bool = False,
    host_id: str | None = None,
    agent_id: str = IDENTITY_AGENT_ID,
    launch_args: list[str] | None = None,
    parent_session_id: str | None = None,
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
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    factory = app.state.factory
    keeper = factory.role_keepalive
    host_id = _online_host(app, monkeypatch)
    factory._project_store.update(
        project_id,
        user_id=ALICE,
        config={**factory.project(project_id).config, "host_id": host_id},
    )
    clock, wall_clock = [1000.0], [time.time()]
    monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(keeper, "_wall_clock", lambda: wall_clock[0])
    _share(db_uri, project_id, LEVEL_MANAGE)
    made = await client.post(
        f"/v1/projects/{project_id}/identities", json={"name": "Manager-created"}, headers=AS_BOB
    )
    assert made.status_code == 200, made.text
    managed_role = made.json()["id"]
    keeper.attach(lambda: None)
    try:
        factory.wake_role_sessions(project_id)
        for _ in range(4):
            await keeper.run_pass()
        assert factory.identities.get_identity(project_id, managed_role).active_session_id is None
        refused = await _start(client, project_id, managed_role, AS_BOB)
        assert refused.status_code == 403, refused.text
        assert managed_role not in factory.project(project_id).config["factory"].get(
            "auto_start_roles", []
        )
        authorized = await _start(client, project_id, managed_role)
        assert authorized.status_code == 200, authorized.text
        previous = authorized.json()["session_id"]
        assert managed_role in factory.project(project_id).config["factory"]["auto_start_roles"]
        factory.role_session_ended(
            factory.conversation_store.get_conversation(previous), crashed=True
        )
        clock[0] += 61
        factory.wake_role_sessions(project_id)
        for _ in range(3):
            await keeper.run_pass()
        replacement = factory.identities.get_identity(project_id, managed_role).active_session_id
        assert replacement and replacement != previous
        assert factory.conversation_store.get_conversation(previous).archived
        stopped = await client.patch(
            f"/v1/sessions/{replacement}", json={"archived": True}, headers=HEADERS
        )
        assert stopped.status_code == 200, stopped.text
        assert (
            managed_role not in factory.project(project_id).config["factory"]["auto_start_roles"]
        )
        clock[0] += 70
        wall_clock[0] += 70
        factory.wake_role_sessions(project_id, reset=True)
        for _ in range(3):
            await keeper.run_pass()
        assert (
            factory.identities.get_identity(project_id, managed_role).active_session_id
            == replacement
        )
        restarted = await _start(client, project_id, managed_role)
        assert restarted.status_code == 200, restarted.text
        assert restarted.json()["session_id"] != replacement
    finally:
        keeper.detach()
    agent = _agent_in(db_uri, project_id)
    started = await _start(client, project_id, identity_id, agent)
    assert started.status_code == 200 and started.json()["created"] is True, started.text
    # Another agent asking gets the live session.
    resumed = await _start(client, project_id, identity_id, _agent_in(db_uri, project_id))
    assert resumed.json() == {**started.json(), "created": False}

    spoofed = {**HEADERS, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    # A late authorization refusal must not reset a crashed Lead's owner-authorized recovery.
    from tests.server.helpers import all_session_ids

    factory = client._transport.app.state.factory
    keeper = factory.role_keepalive
    lead = await _start(client, project_id, "orchestrator")
    assert lead.status_code == 200, lead.text
    wake = asyncio.Event()
    keeper.attach(wake.set)
    try:
        factory.role_session_ended(
            factory.conversation_store.get_conversation(lead.json()["session_id"]), crashed=True
        )
        await keeper.run_pass()
        wake.clear()
        retry_before = {key: replace(state) for key, state in keeper._retry.items()}
        assert any(
            key[2] == LEAD_IDENTITY_UUID
            and state.failures
            and state.not_before > factory._monotonic()
            for key, state in retry_before.items()
        )
        pending_before = tuple(keeper._pending)
        bindings_before = factory.identities.list_identities(project_id).items
        sessions_before = all_session_ids(db_uri)
        for headers in (agent, _token_only(ALICE), spoofed):
            refused = await _start(client, project_id, "orchestrator", headers)
            assert refused.status_code == 403, refused.text
            assert keeper._retry == retry_before
            assert tuple(keeper._pending) == pending_before and not wake.is_set()
            assert factory.identities.list_identities(project_id).items == bindings_before
            assert all_session_ids(db_uri) == sessions_before
    finally:
        keeper.detach()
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

    assert factory.identities.delete_identity(project_id, identity_id, actor_user_id=ALICE)
    surviving = successor.json()["session_id"]
    archived = await client.patch(
        f"/v1/sessions/{surviving}",
        json={"archived": True, "title": "Archived after role deletion"},
        headers=HEADERS,
    )
    assert archived.status_code == 200, archived.text
    saved = conversations.get_conversation(surviving)
    assert saved.archived and saved.title == "Archived after role deletion"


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
        assert session.terminal_launch_args == [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ]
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
        assert descendant.terminal_launch_args == session.terminal_launch_args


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

        async def observe_redirect(self, session_id, **kwargs):
            redirecting.set()
            return await wait_ready(self, session_id, **kwargs)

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

        async def observe_redirect(self, session_id, **kwargs):
            redirecting.set()
            return await wait_ready(self, session_id, **kwargs)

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
    if race_kind == "input":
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
        assert [response.status_code for response in responses] == [409, 409]
        conversations = SqlAlchemyConversationStore(db_uri)
        assert all(conversations.get_conversation(session_id) is None for session_id in made)
        monkeypatch.setattr(FactoryRuntime, "identity_session_fields", read)
        monkeypatch.setattr(SqlAlchemyProjectIdentityStore, "set_active_session", bind)
        monkeypatch.setattr(SqlAlchemyPermissionStore, "grant", grant)
        retried = await second.post("/v1/sessions", json=losing_body, headers=HEADERS)
        assert retried.status_code == 201, retried.text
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
    if race_kind == "input":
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
        list_bound = conversations.list_conversations_by_runner_id

        def observe_scan(*args, **kwargs):
            rows = list_bound(*args, **kwargs)
            scanned.set()
            return rows

        monkeypatch.setattr(conversations, "list_conversations_by_runner_id", observe_scan)
        try:
            inputs.runner_changed(app, "race-runner")
            assert await asyncio.to_thread(scanned.wait, 5)
            conversations.set_runner_id(winner, "race-runner")
            await poll_until_async(
                lambda: sent == ["From the second"] and not inputs._drains,
                timeout_s=10,
                interval_s=0.01,
            )
        finally:
            await inputs.shutdown()
        assert sent == ["From the second"]
        assert conversations.list_pending_inputs(winner) == []


def _online_host(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> str:
    """A host of Alice's that answers workspace checks and launches."""
    from tests.server.integration.test_session_orchestration import _answer_workspace_and_launch
    from tests.server.integration.test_sessions_permissions import _register_online_host

    host_id = uuid.uuid4().hex
    _register_online_host(app, host_id, ALICE)
    from omnigent.host.frames import (
        HostModelOptionsFrame,
        HostRunnerStatusFrame,
        HostStatFrame,
        decode_host_frame,
    )
    from tests.server.helpers import register_test_runner

    def answer(connection, payload):
        frame = decode_host_frame(payload)
        if isinstance(frame, HostStatFrame) and frame.path == "~":
            connection.pending_stats[frame.request_id].set_result(
                {
                    "status": "ok",
                    "exists": True,
                    "type": "directory",
                    "canonical_path": "/home/alice",
                }
            )
        elif isinstance(frame, HostModelOptionsFrame):
            connection.pending_model_options[frame.request_id].set_result({"models": []})
        elif isinstance(frame, HostRunnerStatusFrame):
            register_test_runner(app, frame.runner_id, owner=ALICE)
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

    # It starts in its harness's default, whatever mode its starter runs in, and where
    # the identity works, not on the agent's own workspace.
    assert await start() == (["--permission-mode", "default"], "/work/reviewer")
    # With a mode of its own, it runs in that one.
    identities.update_identity(
        project_id,
        identity_id,
        actor_user_id=ALICE,
        session_overrides={**placement, "permission_mode": "acceptEdits"},
    )
    assert await start() == (["--permission-mode", "acceptEdits"], "/work/reviewer")


async def test_no_identity_session_skips_approval_even_when_its_owner_asks_in_person(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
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
    # Refused for the owner too: a role's session runs with the owner's credentials.
    for edit in APPROVAL_SKIPPING_EDITS:
        refused = await client.patch(role, json=edit, headers=HEADERS)
        assert refused.status_code == 400, (edit, refused.text)
        assert "skips approval" in refused.text, (edit, refused.text)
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
        assert saved is not None and saved.terminal_launch_args == ["--permission-mode", "default"]
    session = SqlAlchemyConversationStore(db_uri).get_conversation(started.json()["id"])
    expected_args = ["--permission-mode", "default"] if native else None
    assert session is not None and session.terminal_launch_args == expected_args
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
                assert saved.labels == {**before.labels, **edit.get("labels", {})}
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
    from omnigent.entities import NewConversationItem
    from omnigent.factory.instructions import FactoryInstructionsProvider
    from omnigent.server import session_instructions
    from tests.server.integration._session_continuation import _RUNNER_ID, install_live_runner

    client = client_for("factory")
    app = client._transport.app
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

        def observe_handoff() -> None:
            active = identities.get_identity(project_id, identity_id)
            assert active is not None and active.active_session_id == attempted[-1]
            successor = store.get_conversation(attempted[-1])
            assert successor is not None
            assert successor.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
            assert successor.labels[PROJECT_IDENTITY_PENDING_LABEL_KEY] == "1"

        runner.on_session_init = observe_handoff
        response = await client.post(
            f"/v1/sessions/{source_id}/{'events' if command == 'clear' else 'rewind'}",
            json={"type": "clear", "data": {}} if command == "clear" else {"item_id": prompt.id},
            headers=HEADERS,
        )
        active = identities.get_identity(project_id, identity_id)
        assert active is not None
        if failure:
            assert response.status_code == (409 if failure == "binding" else 500), response.text
            assert active.active_session_id == (winner if failure == "binding" else source_id)
            assert len(attempted) == 1 and store.get_conversation(attempted[0]) is None
            assert not [body for path, body in runner.posts if path == "/v1/sessions"]
            assert runner.superseded == []
            return
        assert response.status_code == (202 if command == "clear" else 200), response.text
        successor_id = response.json()["session_id"]
        assert active.active_session_id == successor_id
        successor = store.get_conversation(successor_id)
        assert (
            successor is not None and successor.labels[PROJECT_IDENTITY_LABEL_KEY] == identity_id
        )
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in successor.labels
        [init] = [body for path, body in runner.posts if path == "/v1/sessions"]
        assert "Review every change." in init["session_init"]["session_instructions"]
        resumed = await _start(client, project_id, identity_id)
        assert resumed.status_code == 200, resumed.text
        assert resumed.json()["session_id"] == successor_id
        assert resumed.json()["created"] is False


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
async def test_role_starts_and_deleted_claims_keep_deployment_session_ids(
    db_uri: str,
    public_session_id: str,
    form: str,
    client_for: Any,
) -> None:
    # Decimal ids expose allocation and delete-hook codec bugs across both transports.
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
        assert factory.identities.get_identity(project, role.id).active_session_id == started_id
        persisted = store.get_conversation(started_id)
        assert persisted is not None and persisted.project_id == project
        again = await _start(client, project, role.id, {"X-Forwarded-Email": OWNER})
        assert again.status_code == 200 and again.json()["session_id"] == started_id
    finally:
        app.state.factory.close()


@pytest.mark.parametrize("form", ["inprocess", "http", "http-old"])
async def test_first_run_team_keeps_role_sessions_alive(
    client_for: Any, db_uri: str, form: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A real first-run journey guards saved placement, actionable guidance and recovery.
    client = client_for("factory")
    app = client._transport.app
    factory = app.state.factory
    store = factory.conversation_store
    clock = [0.0]
    monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
    created = await client.post("/v1/projects", json={"name": "First project"}, headers=HEADERS)
    assert created.status_code == 200, created.text
    pid = created.json()["id"]
    roster = f"/v1/projects/{pid}/identities"
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 400, enabled.text
    assert (
        enabled.json()["error"]["message"]
        == "Factory projects need a host and a working directory on it"
    )
    factory.settings.update(pid, actor_user_id=ALICE, changes={"enabled": True})
    role = await client.post(roster, json={"name": "Developer"}, headers=HEADERS)
    assert role.status_code == 200, role.text
    _use_role_form(client, "http" if form == "http-old" else form)
    explicit = await client.post(roster + "/orchestrator/session", headers=HEADERS)
    assert explicit.status_code == 400, explicit.text
    assert explicit.json()["error"]["message"] == "Connect a host to start the Lead"
    requested = await _start(client, pid, role.json()["id"])
    assert requested.status_code == 400, requested.text
    assert requested.json()["error"]["message"] == "Connect a host to start the Developer"
    keeper = factory.role_keepalive
    keeper.attach(lambda: None)
    try:
        factory.wake_role_sessions(pid)
        await keeper.run_pass()
        team = await client.get(roster, headers=HEADERS)
        assert all(item["active_session_id"] is None for item in team.json()["data"])
        assert team.json()["data"][0]["session_start"]["error"] == enabled.json()["error"]
        assert store.list_conversations().data == []
        assert not keeper._retry
        host_id = _online_host(app, monkeypatch)
        saved = await client.patch(
            f"/v1/projects/{pid}",
            json={"config": {"host_id": host_id, "workspace": "/work/project"}},
            headers=HEADERS,
        )
        assert saved.status_code == 200, saved.text
        if form == "http-old":
            internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))
            receiver = httpx.ASGITransport(app=internal)

            class OldReceiver(httpx.AsyncBaseTransport):
                async def handle_async_request(self, request):
                    wire = json.loads(request.content)
                    fields = wire["fields"]
                    assert fields["host_id"] == host_id
                    assert fields["workspace"] == "/work/project"
                    ProjectSessionCreateRequest.model_validate({**fields, "project_id": pid})
                    wire.pop("automatic", None)
                    wire.pop("expected_session_id", None)
                    return await receiver.handle_async_request(
                        httpx.Request(
                            request.method,
                            request.url,
                            json=wire,
                            headers={
                                key: value
                                for key, value in request.headers.items()
                                if key != "content-length"
                            },
                        )
                    )

            app.state.role_sessions = HttpRoleSessions(
                token="role-test-token", transport=OldReceiver()
            )
        factory.role_owner_available(ALICE)
        await asyncio.gather(*(keeper.run_pass() for _ in range(4)))
        roles = factory.identities.list_identities(pid).items
        assert all(item.active_session_id for item in roles)
        assert len(store.list_conversations().data) == 2
        assert all(
            store.get_conversation(item.active_session_id).host_id == host_id for item in roles
        )
        assert all(
            store.get_conversation(item.active_session_id).workspace == "/work/project"
            for item in roles
        )
        assert all(
            store.get_conversation(item.active_session_id).agent_id == NATIVE_AGENT_ID
            for item in roles
        )
        assert all(item.agent_id is None for item in roles)
        lead = next(item for item in roles if item.is_lead)
        deleted = await client.delete(f"/v1/sessions/{lead.active_session_id}", headers=HEADERS)
        assert deleted.status_code in (200, 204), deleted.text
        await keeper.run_pass()
        clock[0] += 61
        factory.wake_role_sessions(pid)
        await asyncio.gather(
            keeper.run_pass(), client.post(roster + "/orchestrator/session", headers=HEADERS)
        )
        replacement = factory.identities.get_identity(pid, lead.id)
        assert (
            replacement.active_session_id
            and replacement.active_session_id != lead.active_session_id
        )
        assert len(store.list_conversations().data) == 2
        ticket = await client.post(
            f"/v1/projects/{pid}/tickets", json={"title": "Our first task"}, headers=HEADERS
        )
        assert ticket.status_code == 200, ticket.text
        assert ticket.json()["title"] == "Our first task"
    finally:
        keeper.detach()


@pytest.mark.parametrize(
    "gate",
    [
        "factory-off",
        "factory-off-hooks",
        "background-off",
        "project-off",
        "remote-host",
        "revoked-owner",
        "crash-backoff",
        "crash-during-start",
        "launch-failed",
        "crash-replicas",
        "exit-budget",
        "exit-budget-sparse",
        "exit-budget-off",
        "exit-budget-short-off",
        "revoke-during-adoption",
        "files-deleting",
        "deferred-http-gate",
        "deferred-http-pending",
        "deferred-http-revoke",
        "deferred-http-retry-revoke",
        "deferred-http-joiner",
        "public-start-metadata",
        "live-config-full",
        "fresh-config-full",
        "crash-interleaving",
        "archive-labels",
        "host-scan",
        "foreign-host",
        "host-rotation",
        "unplaced-native",
        "separate-plane",
        "sandbox-default",
        "archive-undo",
        "archive-undo-replica",
        "local-owner",
    ],
)
async def test_factory_role_keepalive_gates(
    client_for: Any,
    db_uri: str,
    gate: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Real-store gates cover deferred HTTP races, private/shared cleanup and persisted Undo grace.
    client = client_for("factory", authenticated=gate != "local-owner")
    app = client._transport.app
    factory = app.state.factory
    if gate == "local-owner":
        from omnigent.server.auth import RESERVED_USER_LOCAL
        from tests.server.integration.test_sessions_permissions import _register_online_host

        host_id = uuid.uuid4().hex
        _register_online_host(app, host_id, RESERVED_USER_LOCAL)
        made = await client.post(
            "/v1/projects",
            json={
                "name": "Local project",
                "config": {
                    "agent_id": PROJECT_AGENT_ID,
                    "host_id": host_id,
                    "workspace": "/work/p",
                },
            },
        )
        assert made.status_code == 200, made.text
        pid, _role = made.json()["id"], LEAD_IDENTITY_UUID
        assert (
            await client.put(f"/v1/projects/{pid}/factory", json={"enabled": True})
        ).status_code == 200
    else:
        pid, _role = await _project_with_identity(client, db_uri, factory_on=gate != "project-off")
    # Seed an existing authorized role; the owner journey checks the only grant writers.
    from omnigent.db.db_models import SqlProject, current_workspace_id
    from omnigent.db.utils import get_or_create_engine
    from omnigent.stores.project_store.sqlalchemy_store import encode_config

    project_config = factory.project(pid).config
    project_config.setdefault("factory", {})["auto_start_roles"] = sorted(
        {LEAD_IDENTITY_UUID, _role}
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.workspace_id == current_workspace_id(), SqlProject.id == pid)
            .values(config=encode_config(project_config))
        )
    keeper = factory.role_keepalive
    keeper.attach(lambda: None)
    try:
        if gate == "local-owner":
            from omnigent.server.auth import RESERVED_USER_LOCAL
            from tests.server.integration.test_session_orchestration import (
                _answer_workspace_and_launch,
            )
            from tests.server.integration.test_sessions_permissions import _register_online_host

            monkeypatch.setattr(app.state.host_registry, "send_text", _answer_workspace_and_launch)
            factory.role_owner_available(RESERVED_USER_LOCAL)
            await keeper.run_pass()
            bound = factory.identities.get_identity(pid, _role).active_session_id
            assert bound and factory.conversation_store.get_conversation(bound).host_id == host_id
            return
        if gate != "remote-host":
            host_id = _online_host(app, monkeypatch)
            if gate != "host-scan":
                factory._project_store.update(
                    pid, user_id=ALICE, config={**factory.project(pid).config, "host_id": host_id}
                )
        if gate.startswith("factory-off-"):
            session = factory.conversation_store.create_conversation(
                project_id=pid,
                host_id=host_id,
                workspace="/workspace",
                agent_id=NATIVE_AGENT_ID,
                labels={PROJECT_IDENTITY_LABEL_KEY: _role},
            )
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "-factory"})
            before_tasks = asyncio.all_tasks()
            with recorded_statements(db_uri) as queries:
                factory.role_owner_available(ALICE)
                factory.role_session_ended(session, crashed=True)
                factory.wake_role_sessions(pid, reset=True)
                await keeper.run_pass()
                assert queries == []
            assert not (asyncio.all_tasks() - before_tasks)
            assert not keeper._pending and not keeper._retry and not keeper._crashed
            assert not factory._role_finishers
            assert not factory.conversation_store.get_conversation(session.id).archived
            return
        if gate in {"crash-during-start", "launch-failed"}:
            from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame

            clock = [0.0]
            monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
            store = factory.conversation_store
            answer = app.state.host_registry.send_text
            launches = []

            def settle_launch(connection, payload):
                frame = decode_host_frame(payload)
                session = (
                    store.get_conversation(frame.session_id)
                    if isinstance(frame, HostLaunchRunnerFrame)
                    else None
                )
                if session is not None and session.labels.get(PROJECT_IDENTITY_LABEL_KEY) == _role:
                    launches.append(session.id)
                    if len(launches) == 1:
                        if gate == "launch-failed":
                            connection.pending_launches[frame.request_id].set_result(
                                {"status": "failed", "error": "Synthetic spawn failure"}
                            )
                            return
                        factory.role_session_ended(session, crashed=True)
                answer(connection, payload)

            monkeypatch.setattr(app.state.host_registry, "send_text", settle_launch)
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert len(launches) == 1
            original = factory.identities.get_identity(pid, _role).active_session_id
            if gate == "crash-during-start":
                assert keeper._crashed[(0, pid, _role)][0] == original
            else:
                assert original is None
            assert keeper.status(pid, _role)["state"] == "waiting"
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert len(launches) == 1
            clock[0] += 61
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            replacement = factory.identities.get_identity(pid, _role).active_session_id
            assert replacement and replacement != original
            assert len(launches) == 2
            return
        if gate == "factory-off":
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
        elif gate == "background-off":
            app.state.factory_background_gate = lambda: False
        elif gate == "revoked-owner":
            from omnigent.db.db_models import SqlUser
            from omnigent.db.utils import get_or_create_engine

            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.insert(SqlUser).values(
                        workspace_id=0,
                        id=ALICE,
                        created_at=1,
                        deleted_at=2,
                        account_generation="revoked",
                    )
                )
        if gate == "host-rotation":
            # Reconnecting under the same owned name migrates bindings, not saved defaults.
            project = factory.project(pid)
            factory._project_store.update(
                pid, user_id=ALICE, config={**project.config, "host_id": host_id}
            )
            started = await _start(client, pid, _role)
            assert started.status_code == 200, started.text
            session_id = started.json()["session_id"]
            host = app.state.host_store.get_host(host_id)
            rotated_id = uuid.uuid4().hex
            app.state.host_store.upsert_on_connect(rotated_id, host.name, ALICE)
            assert app.state.host_store.get_host(host_id) is None
            assert factory.conversation_store.get_conversation(session_id).host_id == rotated_id
            resumed = await _start(client, pid, _role)
            assert resumed.status_code == 200, resumed.text
            assert resumed.json() == {**started.json(), "created": False}
            return
        if gate == "archive-labels":
            # Per-user label fan-out must not expand a conditional archive's locked read.
            from omnigent.stores.conversation_store import (
                ARCHIVED_AT_LABEL_KEY,
                muted_label_key,
                pinned_label_key,
            )

            labels = {PROJECT_IDENTITY_LABEL_KEY: _role}
            labels.update(
                {
                    key: "1"
                    for index in range(64)
                    for key in (
                        pinned_label_key(f"viewer-{index}"),
                        muted_label_key(f"viewer-{index}"),
                    )
                }
            )
            store = factory.conversation_store
            session = store.create_conversation(project_id=pid, labels=labels)
            # Actual SQL budgets cover keeper hydration, live joins and stranded-template reads.
            from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

            lifecycle = {
                PROJECT_IDENTITY_LABEL_KEY,
                ARCHIVED_AT_LABEL_KEY,
                CLOSED_LABEL_KEY,
            }
            projected: list[set[Any]] = []
            watched = {session.id}
            unrestricted: list[str] = []

            def record_labels(_connection, _cursor, statement, parameters, *_args):
                if (
                    statement.lstrip().upper().startswith("SELECT")
                    and "conversation_labels" in statement
                ):
                    raw = parameters.values() if isinstance(parameters, dict) else parameters
                    raw = (getattr(value, "obj", value) for value in raw)
                    values = {
                        bytes(value).hex()
                        if isinstance(value, (bytes, bytearray, memoryview))
                        else value.hex
                        if isinstance(value, uuid.UUID)
                        else value
                        for value in raw
                    }
                    if watched & values:
                        normalized = statement.replace('"', "").replace("`", "").lower()
                        if not any(
                            predicate in normalized
                            for predicate in (
                                "conversation_labels.key in (",
                                "conversation_labels.key =",
                            )
                        ):
                            unrestricted.append(statement)
                    if lifecycle <= values:
                        projected.append(values)

            lead = store.create_conversation(
                project_id=pid, labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID}
            )
            factory.identities.set_active_session(pid, LEAD_IDENTITY_UUID, lead.id)
            factory.identities.set_active_session(pid, _role, session.id)
            sa.event.listen(sa.Engine, "before_cursor_execute", record_labels)
            try:
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert not unrestricted, unrestricted
                assert sum(session.id in values for values in projected) >= 1
                retained = store.create_conversation(project_id=pid, labels=labels)
                store.update_conversation(retained.id, archived=True)
                store.set_labels(retained.id, {ARCHIVED_AT_LABEL_KEY: str(time.time() - 60)})
                watched.add(retained.id)
                factory.identities.set_active_session(pid, _role, retained.id)
                clock = [factory._monotonic()]
                monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                clock[0] += 61
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert not unrestricted, unrestricted
                replacement = factory.identities.get_identity(pid, _role).active_session_id
                assert replacement and replacement != retained.id
                factory.identities.set_active_session(pid, _role, session.id)
                projected.clear()
                resumed = await _start(client, pid, _role)
                assert resumed.status_code == 200, resumed.text
                assert not unrestricted, unrestricted
                assert sum(session.id in values for values in projected) >= 1
                stranded = store.create_conversation(
                    project_id=pid, agent_id=NATIVE_AGENT_ID, labels=labels
                )
                watched.add(stranded.id)
                app.state.permission_store.grant(ALICE, stranded.id, LEVEL_OWNER)
                factory.identities.set_active_session(pid, _role, stranded.id)
                projected.clear()
                replaced = await _start(client, pid, _role)
                assert replaced.status_code == 200, replaced.text
                assert not unrestricted, unrestricted
                assert sum(stranded.id in values for values in projected) >= 2
            finally:
                sa.event.remove(sa.Engine, "before_cursor_execute", record_labels)
            with recorded_statements(db_uri) as queries:
                archived = store.archive_conversation_if_runner(
                    session.id, expected_runner=session
                )
            assert archived and archived.archived
            assert set(archived.labels) == {PROJECT_IDENTITY_LABEL_KEY, ARCHIVED_AT_LABEL_KEY}
            reads = [
                query
                for query in queries
                if query.lstrip().upper().startswith("SELECT") and "conversation_labels" in query
            ]
            assert reads and all(" IN (" in query for query in reads)
            persisted = store.get_conversation(session.id)
            assert all(persisted.labels[key] == value for key, value in labels.items())
            return
        if gate == "foreign-host":
            # A foreign host must be rejected before its readiness can affect the response.
            from omnigent.native.native_coding_agents import NATIVE_CODING_AGENTS
            from tests.server.integration.test_sessions_permissions import _register_online_host

            foreign_id = uuid.uuid4().hex
            _register_online_host(app, foreign_id, BOB)
            project = factory.project(pid)
            factory._project_store.update(
                pid,
                user_id=ALICE,
                config={"factory": project.config["factory"], "host_id": foreign_id},
            )
            errors = []
            for ready in (False, True):
                readiness = {native.harness: ready for native in NATIVE_CODING_AGENTS}
                app.state.host_store.upsert_on_connect(
                    foreign_id, f"{BOB}-laptop", BOB, configured_harnesses=readiness
                )
                app.state.host_registry.get(foreign_id).hello.configured_harnesses = readiness
                response = await _start(client, pid, "orchestrator")
                assert response.status_code == 403, response.text
                errors.append(response.json())
            assert errors[0] == errors[1]
            assert not factory.conversation_store.list_conversations().data
            return
        if gate == "host-scan":
            factory.wake_role_sessions(pid)
            with recorded_statements(db_uri) as queries:
                await keeper.run_pass()
            assert not factory.conversation_store.list_conversations().data
            assert not keeper._retry and not keeper._crashed
            assert not any("FROM hosts" in sql or "FROM conversations" in sql for sql in queries)
            assert sum("FROM project_identities" in sql for sql in queries) <= 1
            absent = await client.get(f"/v1/projects/{pid}/identities", headers=HEADERS)
            assert all(
                item["session_start"]["error"]["message"]
                == "Factory projects need a host and a working directory on it"
                for item in absent.json()["data"]
            )
            saved = await client.patch(
                f"/v1/projects/{pid}",
                headers=HEADERS,
                json={"config": {**factory.project(pid).config, "host_id": host_id}},
            )
            assert saved.status_code == 200, saved.text
            factory.role_owner_available(ALICE)
            await keeper.run_pass()
            assert all(
                item.active_session_id for item in factory.identities.list_identities(pid).items
            )
            return
        if gate == "unplaced-native":
            # An old seeded-template binding must not strand the role when its host arrives.
            store = factory.conversation_store
            stranded = store.create_conversation(
                project_id=pid,
                agent_id=NATIVE_AGENT_ID,
                labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
            )
            app.state.permission_store.grant(ALICE, stranded.id, LEVEL_OWNER)
            factory.identities.set_active_session(pid, LEAD_IDENTITY_UUID, stranded.id)
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            replacement = factory.identities.get_identity(
                pid, LEAD_IDENTITY_UUID
            ).active_session_id
            assert replacement and replacement != stranded.id
            assert store.get_conversation(stranded.id).archived
            assert store.get_conversation(replacement).host_id
            project = factory.project(pid)
            factory._project_store.update(
                pid,
                user_id=ALICE,
                config={key: value for key, value in project.config.items() if key != "agent_id"},
            )
            old_lead = store.create_conversation(
                project_id=pid,
                agent_id=NATIVE_AGENT_ID,
                labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
            )
            app.state.permission_store.grant(ALICE, old_lead.id, LEVEL_OWNER)
            factory.identities.set_active_session(pid, LEAD_IDENTITY_UUID, old_lead.id)
            explicit = await _start(client, pid, "orchestrator")
            assert explicit.status_code == 200, explicit.text
            assert explicit.json()["created"] and explicit.json()["session_id"] != old_lead.id
            placed = store.get_conversation(explicit.json()["session_id"])
            assert store.get_conversation(old_lead.id).archived
            assert placed.agent_id == NATIVE_AGENT_ID and placed.host_id == host_id
            assert placed.workspace == "/work/p"
            moved_project = SqlAlchemyProjectStore(db_uri).create(
                uuid.uuid4().hex, "Moved sessions", ALICE
            )
            for destination in (None, moved_project.id, pid):
                role = factory.identities.create_identity(
                    pid, actor_user_id=ALICE, name=f"Moved {destination}"
                )
                stale = store.create_conversation(
                    project_id=pid,
                    agent_id=NATIVE_AGENT_ID,
                    labels={PROJECT_IDENTITY_LABEL_KEY: role.id},
                )
                app.state.permission_store.grant(ALICE, stale.id, LEVEL_OWNER)
                factory.identities.set_active_session(pid, role.id, stale.id)
                before_move = store.get_conversation(stale.id)
                if destination == pid:
                    store.set_labels(stale.id, {PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID})
                else:
                    assert store.set_conversation_project(stale.id, destination)
                assert (
                    store.archive_conversation_if_runner(stale.id, expected_runner=before_move)
                    is None
                )
                if destination == moved_project.id:
                    factory.settings.set_role_auto_start(
                        pid, role.id, actor_user_id=ALICE, allowed=True
                    )
                    factory.wake_role_sessions(pid)
                    for _ in range(3):
                        await keeper.run_pass()
                    assert (
                        factory.identities.get_identity(pid, role.id).active_session_id != stale.id
                    )
                explicit = await _start(client, pid, role.id)
                assert explicit.status_code == 200, explicit.text
                assert explicit.json()["session_id"] != stale.id
                assert not store.get_conversation(stale.id).archived
                assert store.get_conversation(stale.id).project_id == destination
            return
        if gate in {"live-config-full", "fresh-config-full"}:
            original = None
            if gate == "live-config-full":
                started = await _start(client, pid, _role)
                assert started.status_code == 200, started.text
                original = started.json()["session_id"]
            factory.settings.set_role_auto_start(
                pid, _role, actor_user_id=ALICE, allowed=False, expected_session_id=original
            )
            config = factory.project(pid).config
            config["padding"] = ""
            encoded = encode_config(config)
            assert encoded is not None
            config["padding"] = "x" * (65_536 - len(encoded))
            assert len(encode_config(config) or "") == 65_536
            patched = await client.patch(
                f"/v1/projects/{pid}", headers=HEADERS, json={"config": config}
            )
            assert patched.status_code == 200, patched.text
            saved = factory.project(pid).config
            with caplog.at_level("WARNING", logger="omnigent.factory.identity_sessions"):
                resumed = await _start(client, pid, _role)
            assert resumed.status_code == 200, resumed.text
            session_id = resumed.json()["session_id"]
            assert resumed.json()["created"] is (original is None)
            if original is not None:
                assert session_id == original
            assert factory.project(pid).config == saved
            assert _role not in saved["factory"]["auto_start_roles"]
            assert not factory.conversation_store.get_conversation(session_id).archived
            assert (
                sum(
                    "Automatic recovery was not enabled" in record.message
                    for record in caplog.records
                )
                == 1
            )
            with pytest.raises(OmnigentError) as invalid:
                factory.settings.set_role_auto_start(
                    pid,
                    _role,
                    actor_user_id=ALICE,
                    allowed=True,
                    expected_session_id="invalid",
                    skip_if_full=True,
                )
            assert invalid.value.code == ErrorCode.INVALID_INPUT
            return
        if gate == "public-start-metadata":
            started = await _start(client, pid, _role)
            assert started.status_code == 200, started.text
            original = started.json()["session_id"]
            response = await client.post(
                f"/v1/projects/{pid}/identities/{_role}/session",
                headers=HEADERS,
                json={"automatic": True, "expected_session_id": uuid.uuid4().hex},
            )
            assert response.status_code == 422, response.text
            assert response.json()["detail"] == "This route accepts no launch fields"
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            assert not factory.conversation_store.get_conversation(original).archived
            return
        if gate.startswith("deferred-http-"):
            from omnigent.db.db_models import SqlConversation
            from omnigent.factory import identity_sessions
            from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY
            from tests._helpers.polling import poll_until_async
            from tests.server.routes.test_factory_identity_routes import _alice_host

            clock = [factory._monotonic()]
            monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            store = factory.conversation_store
            original = factory.identities.get_identity(pid, _role).active_session_id
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.id == original)
                    .values(created_at=int(time.time()) - 601)
                )
            store.set_labels(original, {CLOSED_LABEL_KEY: "true"})
            before = {item.id for item in store.list_conversations(include_archived=True).data}
            release = asyncio.Event()
            requests = []
            stopped_runners = []
            from omnigent.server.routes import sessions

            monkeypatch.setattr(sessions, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.01)
            registry = app.state.host_registry
            monkeypatch.setattr(registry, "send_text", type(registry).send_text.__get__(registry))
            internal = create_session_plane_app(app, auth=SharedTokenAuth("role-test-token"))

            class RecordingPlane(httpx.ASGITransport):
                async def handle_async_request(self, request):
                    requests.append(request)
                    response = await super().handle_async_request(request)
                    if gate == "deferred-http-gate" and len(requests) == 1:
                        return httpx.Response(503, json={"code": "retry"}, request=request)
                    return response

            app.state.role_sessions = HttpRoleSessions(
                token="role-test-token", transport=RecordingPlane(app=internal)
            )
            monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 0.03)
            joiner = None
            async with _alice_host(
                app, db_uri, release_worktrees=release, stopped_runners=stopped_runners
            ) as (host_id, worktrees):
                factory._project_store.update(
                    pid, user_id=ALICE, config={**factory.project(pid).config, "host_id": host_id}
                )
                factory.identities.update_identity(
                    pid,
                    _role,
                    actor_user_id=ALICE,
                    agent_id=NATIVE_AGENT_ID,
                    session_overrides={
                        "host_id": host_id,
                        "workspace": "/work/repo",
                        "use_worktree": True,
                    },
                )
                factory.wake_role_sessions(pid)

                async def recover():
                    for _ in range(3):
                        await keeper.run_pass()
                        if worktrees:
                            break

                recovery = asyncio.create_task(recover())
                try:
                    await asyncio.wait_for(recovery, 5)
                    assert worktrees, (keeper._retry, len(requests), factory.project(pid).config)
                    assert factory._role_finishers
                    if gate == "deferred-http-retry-revoke":
                        clock[0] = max(state.not_before for state in keeper._retry.values()) + 1
                        factory.wake_role_sessions(pid)
                        await keeper.run_pass()
                    if gate == "deferred-http-gate":
                        app.state.factory_background_gate = lambda: False
                    elif gate == "deferred-http-pending":
                        team = await client.get(f"/v1/projects/{pid}/identities", headers=HEADERS)
                        assert team.status_code == 200, team.text
                        role = next(item for item in team.json()["data"] if item["id"] == _role)
                        assert role["active_session_id"] == original
                        assert role["session_start"]["state"] == "starting"
                    else:
                        factory.settings.set_role_auto_start(
                            pid,
                            _role,
                            actor_user_id=ALICE,
                            allowed=False,
                            expected_session_id=original,
                        )
                    if gate == "deferred-http-joiner":
                        monkeypatch.setattr(identity_sessions, "_ROLE_START_WAIT", 5)
                        joiner = asyncio.create_task(_start(client, pid, _role))
                        await poll_until_async(
                            lambda: any(
                                entry.shared
                                for entry in app.state.role_session_create._starts.values()
                            ),
                            timeout_s=5,
                        )
                        factory.settings.set_role_auto_start(
                            pid,
                            _role,
                            actor_user_id=ALICE,
                            allowed=False,
                            expected_session_id=original,
                        )
                    finishers = list(factory._role_finishers.values())
                    release.set()
                    await asyncio.wait_for(asyncio.gather(*finishers), 5)
                    if joiner is not None:
                        joined = await joiner
                        assert joined.status_code == 200, joined.text
                        await asyncio.wait_for(
                            asyncio.gather(*factory._role_finishers.values()), 5
                        )
                    await poll_until_async(
                        lambda: (
                            len(store.list_conversations(include_archived=True).data) > len(before)
                        ),
                        timeout_s=5,
                    )
                    [candidate] = [
                        item
                        for item in store.list_conversations(include_archived=True).data
                        if item.id not in before
                    ]
                    if gate in {"deferred-http-revoke", "deferred-http-retry-revoke"}:
                        assert candidate.archived
                        assert (
                            factory.identities.get_identity(pid, _role).active_session_id
                            == original
                        )
                        assert candidate.runner_id
                        await poll_until_async(
                            lambda: candidate.runner_id in stopped_runners, timeout_s=5
                        )
                        assert len(requests) == 1
                    elif gate == "deferred-http-joiner":
                        assert not candidate.archived
                        assert (
                            factory.identities.get_identity(pid, _role).active_session_id
                            == candidate.id
                        )
                        assert candidate.runner_id not in stopped_runners
                    else:
                        assert len(requests) == 1, (
                            "A detached automatic start must not retry creates"
                        )
                        if gate == "deferred-http-pending":
                            team = await client.get(
                                f"/v1/projects/{pid}/identities", headers=HEADERS
                            )
                            assert team.status_code == 200, team.text
                            role = next(
                                item for item in team.json()["data"] if item["id"] == _role
                            )
                            assert role["active_session_id"] == candidate.id
                            assert not candidate.archived
                            assert keeper.status(pid, _role)["state"] == "waiting"
                    assert not factory._role_finishers
                finally:
                    release.set()
                    await asyncio.gather(
                        recovery, *([joiner] if joiner else []), return_exceptions=True
                    )
                    await asyncio.gather(*factory._role_finishers.values(), return_exceptions=True)
            return
        if gate in {"revoke-during-adoption", "files-deleting"}:
            from omnigent.db.db_models import SqlConversation
            from omnigent.db.query_context import current_query_name
            from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

            store = factory.conversation_store
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            original = factory.identities.get_identity(pid, _role).active_session_id
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.id == original)
                    .values(created_at=int(time.time()) - 601)
                )
            store.set_labels(original, {CLOSED_LABEL_KEY: "true"})
            assert not store.get_conversation(original).archived
            before = {item.id for item in store.list_conversations().data}
            reached, released = threading.Event(), threading.Event()

            def adoption_barrier(_connection, _cursor, _statement, *_args):
                if not reached.is_set() and (current_query_name() or "").endswith(
                    ".set_project_identity_session"
                ):
                    reached.set()
                    assert released.wait(10)

            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "before_cursor_execute", adoption_barrier)
            factory.wake_role_sessions(pid)
            recovery = asyncio.create_task(keeper.run_pass())
            try:
                assert await asyncio.to_thread(reached.wait, 10)
                if gate == "files-deleting":
                    await asyncio.to_thread(factory.file_lifecycle.mark_project_deleting, pid)
                else:
                    revoked = await asyncio.to_thread(
                        factory.settings.set_role_auto_start,
                        pid,
                        _role,
                        actor_user_id=ALICE,
                        allowed=False,
                        expected_session_id=original,
                    )
                    assert _role not in revoked.config["factory"]["auto_start_roles"]
            finally:
                released.set()
                await recovery
                sa.event.remove(engine, "before_cursor_execute", adoption_barrier)
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            candidates = [
                item
                for item in store.list_conversations(include_archived=True).data
                if item.id not in before
            ]
            assert len(candidates) == 1 and candidates[0].archived
            if gate == "files-deleting":
                stopped = await client.post(
                    f"/v1/projects/{pid}/identities/orchestrator/session/stop", headers=HEADERS
                )
                archived = await client.patch(
                    f"/v1/sessions/{original}", json={"archived": True}, headers=HEADERS
                )
                assert stopped.status_code == archived.status_code == 409
                before = {item.id for item in store.list_conversations(include_archived=True).data}
                keeper._retry.clear()
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert {
                    item.id for item in store.list_conversations(include_archived=True).data
                } == before
            return
        if gate == "crash-interleaving":
            # SQL-boundary recovery after the reconciler's read must win over archival.
            from omnigent.db.db_models import SqlConversation, SqlConversationMetadata
            from omnigent.db.utils import get_or_create_engine

            store = factory.conversation_store
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            original = factory.identities.get_identity(pid, _role).active_session_id
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.id == original)
                    .values(created_at=int(time.time()) - 601)
                )
            snapshot = store.get_conversation(original)
            factory.role_session_ended(snapshot, crashed=True)
            recovered_runner = uuid.uuid4().hex
            injected = []

            def recover(connection, _cursor, statement, *_args):
                if not injected and "FROM session_permissions" in statement:
                    injected.append(True)
                    connection.execute(
                        sa.update(SqlConversationMetadata)
                        .where(SqlConversationMetadata.id == original)
                        .values(runner_id=recovered_runner)
                    )

            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "before_cursor_execute", recover)
            try:
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
            finally:
                sa.event.remove(engine, "before_cursor_execute", recover)
            assert injected
            recovered = store.get_conversation(original)
            assert recovered.runner_id == recovered_runner and not recovered.archived
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            return
        if gate == "sandbox-default":
            project = factory.project(pid)
            factory._project_store.update(
                pid, user_id=ALICE, config={**project.config, "host_id": "__sandbox__"}
            )
            response = await _start(client, pid, "orchestrator")
            assert response.status_code == 200, response.text
            assert (
                factory.conversation_store.get_conversation(response.json()["session_id"]).host_id
                is None
            )
            # An explicit external role host overrides the project's managed default.
            factory._project_store.update(
                pid,
                user_id=ALICE,
                config={**project.config, "host_id": "__sandbox__", "host_type": "managed"},
            )
            factory.identities.update_identity(
                pid,
                _role,
                actor_user_id=ALICE,
                session_overrides={"host_id": host_id, "workspace": "/work/reviewer"},
            )
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            placed = factory.identities.get_identity(pid, _role).active_session_id
            assert placed
            assert factory.conversation_store.get_conversation(placed).host_id == host_id
            return
        if gate == "separate-plane":
            receiver = client_for("factory")._transport.app
            host_id = _online_host(receiver, monkeypatch)
            factory._project_store.update(
                pid,
                user_id=ALICE,
                config={
                    "factory": factory.project(pid).config["factory"],
                    "host_id": host_id,
                    "workspace": "/work/p",
                },
            )
            from omnigent.host.frames import (
                HostModelOptionsFrame,
                HostStatFrame,
                decode_host_frame,
            )
            from tests.server.integration.test_session_orchestration import (
                _answer_workspace_and_launch,
            )

            def reply(connection, payload):
                frame = decode_host_frame(payload)
                if isinstance(frame, HostStatFrame) and frame.path == "~":
                    connection.pending_stats[frame.request_id].set_result(
                        {
                            "status": "ok",
                            "exists": True,
                            "type": "directory",
                            "canonical_path": "/home/alice",
                        }
                    )
                elif isinstance(frame, HostModelOptionsFrame):
                    connection.pending_model_options[frame.request_id].set_result({"models": []})
                else:
                    _answer_workspace_and_launch(connection, payload)

            monkeypatch.setattr(receiver.state.host_registry, "send_text", reply)
            for local in list(app.state.host_registry.online_host_ids()):
                app.state.host_registry.deregister(local)
            internal = create_session_plane_app(receiver, auth=SharedTokenAuth("role-test-token"))
            app.state.role_sessions = HttpRoleSessions(
                token="role-test-token", transport=httpx.ASGITransport(app=internal)
            )
            receiver.state.host_store.upsert_on_connect(
                host_id, f"{ALICE}-laptop", ALICE, configured_harnesses={"claude-native": False}
            )
            unavailable = await _start(client, pid, "orchestrator")
            assert unavailable.status_code == 400, unavailable.text
            assert unavailable.json()["error"]["code"] == "factory_role_agent_required"
            assert not factory.conversation_store.list_conversations().data
            receiver.state.host_store.upsert_on_connect(
                host_id, f"{ALICE}-laptop", ALICE, configured_harnesses={"claude-native": True}
            )
            response = await _start(client, pid, "orchestrator")
            assert response.status_code == 200, response.text
            session = factory.conversation_store.get_conversation(response.json()["session_id"])
            assert session.host_id == host_id and session.workspace == "/work/p"
            return
        if gate in {"archive-undo", "archive-undo-replica"}:
            from omnigent.db.db_models import SqlConversation
            from omnigent.db.utils import get_or_create_engine

            clock = [0.0]
            monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            original = factory.identities.get_identity(pid, _role).active_session_id
            wall_start = time.time()
            monkeypatch.setattr(keeper, "_wall_clock", lambda: wall_start + clock[0])
            with get_or_create_engine(db_uri).begin() as connection:
                connection.execute(
                    sa.update(SqlConversation)
                    .where(SqlConversation.id == original)
                    .values(created_at=int(time.time()) - 601)
                )
            url = f"/v1/sessions/{original}"
            if gate == "archive-undo":
                from omnigent.db.query_context import current_query_name

                def refuse_revoke(_connection, _cursor, statement, *_args):
                    if (current_query_name() or "").endswith(
                        ".set_factory_role_auto_start"
                    ) and statement.lstrip().upper().startswith("UPDATE"):
                        raise SQLAlchemyError("Synthetic settings write outage")

                engine = get_or_create_engine(db_uri)
                sa.event.listen(engine, "before_cursor_execute", refuse_revoke)
                try:
                    refused = await client.patch(url, json={"archived": True}, headers=HEADERS)
                finally:
                    sa.event.remove(engine, "before_cursor_execute", refuse_revoke)
                assert refused.status_code == 503, refused.text
                assert refused.json()["error"]["code"] == "storage_unavailable"
                assert "retry" in refused.json()["error"]["message"].lower()
                assert not factory.conversation_store.get_conversation(original).archived
                assert _role in factory.project(pid).config["factory"]["auto_start_roles"]
                clock[0] += 61
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert factory.identities.get_identity(pid, _role).active_session_id == original
                assert not factory.conversation_store.get_conversation(original).archived
            assert (
                await client.patch(url, json={"archived": True}, headers=HEADERS)
            ).status_code == 200
            await keeper.run_pass()
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            archived = factory.conversation_store.get_conversation(original)
            assert (
                await client.patch(url, json={"archived": False}, headers=HEADERS)
            ).status_code == 200
            # An exit reported from the archived snapshot must not turn Undo into a crash.
            factory.role_session_ended(archived, crashed=True)
            clock[0] += 9
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert not factory.conversation_store.get_conversation(original).archived
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            assert (
                await client.patch(url, json={"archived": True}, headers=HEADERS)
            ).status_code == 200
            assert (
                await client.patch(url, json={"archived": False}, headers=HEADERS)
            ).status_code == 200
            # Undo then re-archive before another pass must use the new persisted archive time.
            clock[0] += 7
            from omnigent.stores.conversation_store import ARCHIVED_AT_LABEL_KEY

            assert (
                await client.patch(url, json={"archived": True}, headers=HEADERS)
            ).status_code == 200
            factory.conversation_store.set_labels(
                original, {ARCHIVED_AT_LABEL_KEY: str(int(wall_start + clock[0]))}
            )
            if gate == "archive-undo-replica":
                factory.settings.set_role_auto_start(
                    pid,
                    _role,
                    actor_user_id=ALICE,
                    allowed=True,
                    expected_session_id=original,
                )
                keeper.detach()
                keeper = type(keeper)(app, factory, keeper.owner_scope)
                factory.role_keepalive = keeper
                keeper.attach(lambda: None)
                monkeypatch.setattr(keeper, "_wall_clock", lambda: wall_start + clock[0])
                assert _role in factory.project(pid).config["factory"]["auto_start_roles"]
            factory.role_owner_available(
                ALICE
            )  # Availability resets retry backoff, never Undo grace.
            clock[0] += 2
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            clock[0] += 8
            factory.wake_role_sessions(pid)
            for _ in range(3):
                await keeper.run_pass()
            if gate == "archive-undo-replica":
                assert factory.identities.get_identity(pid, _role).active_session_id != original
            else:
                assert factory.identities.get_identity(pid, _role).active_session_id == original
            assert factory.conversation_store.get_conversation(original).archived
            resumed = await _start(client, pid, _role)
            assert resumed.status_code == 200, resumed.text
            assert resumed.json()["session_id"] != original
            return
        if gate in ("crash-backoff", "crash-replicas") or gate.startswith("exit-budget"):
            clock = [0.0]
            monkeypatch.setattr(factory, "_monotonic", lambda: clock[0])
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            original = factory.identities.get_identity(pid, _role).active_session_id
            assert original
            from omnigent.server.auth import LEVEL_EDIT

            app.state.permission_store.grant(BOB, original, LEVEL_EDIT)
            healthy = factory.conversation_store.get_conversation(original)
            if healthy.runner_id is None:
                assert factory.conversation_store.replace_runner_id(
                    original, uuid.uuid4().hex, expected_runner_id=None
                )
                healthy = factory.conversation_store.get_conversation(original)
            for seal in ("", "forged"):
                forged = await client.patch(
                    f"/v1/sessions/{original}",
                    json={
                        "labels": {
                            "omnigent.last_task_error_code": "runner_process_crash",
                            "omnigent.last_task_error_runner_id": healthy.runner_id,
                            "omnigent.last_task_error_host_id": host_id,
                            "omnigent.last_task_error_message": "Synthetic forged diagnostic",
                            "omnigent.last_task_error_at": str(int(time.time())),
                            "omnigent.last_task_error_title": "Synthetic failure",
                            "omnigent.last_task_error_cause": "Synthetic cause",
                            "omnigent.last_task_error_remediation": "Synthetic next step",
                            "omnigent.last_task_error_agent_name": "role-agent",
                            "omnigent.last_task_error_item_id": "synthetic-item",
                            "omnigent.runner_crash_seal": seal,
                        }
                    },
                    headers=AS_BOB,
                )
                assert forged.status_code == 200, forged.text
                factory.wake_role_sessions(pid, reset=True)
                await keeper.run_pass()
                assert not factory.conversation_store.get_conversation(original).archived
                assert factory.identities.get_identity(pid, _role).active_session_id == original
            factory.conversation_store.set_labels(original, {"omnigent.last_task_error_code": ""})
            # Real tunnel telemetry cannot clear a crash pause; readiness and reconnect can.
            from asgiref.testing import ApplicationCommunicator

            from omnigent.host.frames import (
                HostDiskStatusFrame,
                HostDiskVolume,
                HostHarnessLoginCompletedFrame,
                HostHarnessReadinessFrame,
                HostHelloFrame,
                HostProbeAccountsResultFrame,
                HostRunnerExitedFrame,
                encode_host_frame,
            )
            from tests.server.helpers import websocket_scope
            from tests.server.integration.test_sessions_permissions import _register_online_host

            async def connect_host(connected_host_id=host_id, owner=ALICE):
                previous = app.state.host_registry.get(connected_host_id)
                scope = websocket_scope(f"/v1/hosts/{connected_host_id}/tunnel")
                scope["headers"] = [(b"x-forwarded-email", owner.encode())]
                tunnel = ApplicationCommunicator(app, scope)
                await tunnel.send_input({"type": "websocket.connect"})
                accepted = await tunnel.receive_output(timeout=5)
                assert accepted["type"] == "websocket.accept", accepted
                hello = HostHelloFrame(
                    version="0.1.0",
                    frame_protocol_version=1,
                    name=app.state.host_store.get_host(connected_host_id).name,
                    configured_harnesses={"claude-native": False, "claude-sdk": True}
                    if gate == "crash-replicas" or gate.startswith("exit-budget")
                    else {"claude-native": False},
                )
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(hello)}
                )
                async with asyncio.timeout(5):
                    while (
                        connected := app.state.host_registry.get(connected_host_id)
                    ) is None or connected is previous:
                        await asyncio.sleep(0.01)
                return tunnel, connected

            tunnel, connected = await connect_host()
            try:
                if gate.startswith("exit-budget"):
                    from omnigent.db.query_context import current_query_name
                    from omnigent.server import app as server_app
                    from omnigent.stores.conversation_store import sqlalchemy_store
                    from tests._helpers.polling import poll_until_async

                    monkeypatch.setattr(server_app, "_RUNNER_EXIT_BATCH_SIZE", 24, raising=False)
                    monkeypatch.setattr(sqlalchemy_store, "_RUNNER_HOST_LOOKUP_LIMIT", 2)
                    store = factory.conversation_store
                    runner = "exit-budget-" + uuid.uuid4().hex
                    session_prefix = uuid.uuid4().hex[:24]
                    other_host = uuid.uuid4().hex
                    rows, ancestors = [], []
                    short_page = gate == "exit-budget-short-off"
                    sparse_page = gate == "exit-budget-sparse"
                    row_count = 3 if short_page else 72 if sparse_page else 48
                    deleted = {0, *range(24, 48)} if sparse_page else set()
                    for index in range(row_count):
                        parent = None
                        if 2 <= index < 47 and index not in deleted:
                            if index == 3:
                                parent = ancestors[0]
                            else:
                                parent = store.create_conversation(
                                    host_id=other_host if index in (4, 22, 46) else host_id,
                                    workspace="/work/p",
                                )
                                ancestors.append(parent)
                        row = store.create_conversation(
                            conversation_id=f"{session_prefix}{index + 1:08x}",
                            runner_id=runner,
                            workspace="/work/p",
                            host_id=other_host
                            if index == 1
                            else host_id
                            if parent is None
                            else None,
                            kind="sub_agent" if parent is not None else "default",
                            parent_conversation_id=parent.id if parent is not None else None,
                            project_id=pid,
                            labels={
                                PROJECT_IDENTITY_LABEL_KEY: _role
                                if index == row_count - 1
                                else LEAD_IDENTITY_UUID
                            }
                            if index != 0
                            and (not sparse_page or index < 48 or index == row_count - 1)
                            else {},
                        )
                        store.set_session_live_status(row.id, "running")
                        rows.append(row)
                    for index in sorted(deleted):
                        assert await store.delete_conversation(
                            rows[index].id, preserve_host_binding=host_id
                        )
                    if not short_page:
                        factory.identities.set_active_session(pid, _role, rows[-1].id)
                        app.state.permission_store.grant(ALICE, rows[-1].id, LEVEL_OWNER)
                        original = rows[-1].id
                    keeper._crashed.clear()
                    if gate.endswith("-off"):
                        monkeypatch.setattr(app.state, "factory_background_gate", lambda: False)
                    queries, ancestor_queries = [], []

                    def record_exit_queries(_connection, _cursor, statement, _parameters, *_args):
                        if not statement.lstrip().upper().startswith("SELECT"):
                            return
                        name = current_query_name() or ""
                        if name.endswith(".list_conversations_by_runner_id"):
                            queries.append(statement)
                        if any(
                            frame.name == "routing_host_session"
                            for frame in traceback.extract_stack()
                        ):
                            ancestor_queries.append(statement)

                    engine = get_or_create_engine(db_uri)
                    sa.event.listen(engine, "before_cursor_execute", record_exit_queries)
                    try:
                        await tunnel.send_input(
                            {
                                "type": "websocket.receive",
                                "text": encode_host_frame(
                                    HostRunnerExitedFrame(runner, "Synthetic bounded exit", True)
                                ),
                            }
                        )
                        previous_disk = connected.disk_status
                        await tunnel.send_input(
                            {
                                "type": "websocket.receive",
                                "text": encode_host_frame(
                                    HostDiskStatusFrame([HostDiskVolume("/work", 1, 2)])
                                ),
                            }
                        )
                        await poll_until_async(lambda: connected.disk_status is not previous_disk)
                        await poll_until_async(
                            lambda: (
                                store.get_conversation(rows[-1].id).labels.get(
                                    "omnigent.last_task_error_code"
                                )
                                == "runner_process_crash"
                            )
                        )
                    finally:
                        sa.event.remove(engine, "before_cursor_execute", record_exit_queries)
                    page_count = 3 if sparse_page else 2
                    assert len(queries) == (3 if short_page else 3 * page_count + 1), queries
                    assert sum(
                        "FROM omnigent_conversation_metadata" in sql for sql in queries
                    ) == (1 if short_page else page_count + 1)
                    assert sum("FROM conversations" in sql for sql in queries) == (
                        1 if short_page else page_count
                    )
                    assert sum("FROM conversation_labels" in sql for sql in queries) == (
                        1 if short_page else page_count
                    )
                    assert len(ancestor_queries) == (0 if gate.endswith("-off") else 17 * 3)
                    expected_crashes = (
                        {}
                        if gate.endswith("-off")
                        else {(0, pid, _role): (rows[-1].id, runner, host_id)}
                    )
                    assert dict(keeper._crashed) == expected_crashes
                    for index, row in enumerate(rows):
                        observed = store.get_conversation(row.id)
                        if index in deleted:
                            assert observed is None
                            continue
                        if index in (1, 4) and not gate.endswith("-off"):
                            assert observed.live_status == "running"
                        else:
                            assert (
                                observed.labels["omnigent.last_task_error_code"]
                                == "runner_process_crash"
                            )
                        assert not observed.archived
                    assert (
                        factory.identities.get_identity(pid, _role).active_session_id == original
                    )
                    if not gate.endswith("-off"):
                        clock[0] += 61
                        factory.wake_role_sessions(pid)
                        await keeper.run_pass()
                        replacement = factory.identities.get_identity(pid, _role).active_session_id
                        assert replacement and replacement != original
                        assert store.get_conversation(original).archived
                    return
                # Tunnel provenance protects another owner's cache, grace timer and role binding.
                from omnigent.runner.transports.ws_tunnel.frames import HelloFrame, encode_frame
                from omnigent.server.routes import sessions

                monkeypatch.setattr(sessions, "RUNNER_DISCONNECT_GRACE_S", 300.0)
                report_token = "exit-grid-" + uuid.uuid4().hex
                reported_runner = token_bound_runner_id(report_token)
                root = factory.conversation_store.get_conversation(original)
                assert factory.conversation_store.replace_runner_id(
                    original, reported_runner, expected_runner_id=root.runner_id
                )
                runner_scope = websocket_scope(f"/v1/runners/{reported_runner}/tunnel")
                runner_scope["headers"] = [
                    (b"x-forwarded-email", ALICE.encode()),
                    (RUNNER_TUNNEL_TOKEN_HEADER.encode(), report_token.encode()),
                ]
                runner_tunnel = ApplicationCommunicator(app, runner_scope)
                await runner_tunnel.send_input({"type": "websocket.connect"})
                accepted = await runner_tunnel.receive_output(timeout=5)
                assert accepted["type"] == "websocket.accept", accepted
                await runner_tunnel.send_input(
                    {
                        "type": "websocket.receive",
                        "text": encode_frame(
                            HelloFrame(
                                runner_version="0.1.0",
                                frame_protocol_version=1,
                                harnesses=["claude-sdk"],
                                envs=["os_sandbox"],
                            )
                        ),
                    }
                )
                async with asyncio.timeout(5):
                    while app.state.tunnel_registry.get(reported_runner) is None:
                        await asyncio.sleep(0.01)
                await runner_tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
                await runner_tunnel.wait(timeout=5)
                grace = next(
                    t
                    for t in asyncio.all_tasks()
                    if t.get_name() == f"runner-disconnect-grace-{reported_runner}"
                )
                assert not grace.done()
                child_runner = uuid.uuid4().hex
                child = factory.conversation_store.create_conversation(
                    kind="sub_agent",
                    parent_conversation_id=original,
                    runner_id=child_runner,
                    project_id=pid,
                    agent_id=PROJECT_AGENT_ID,
                )
                for session_id in (original, child.id):
                    factory.conversation_store.set_session_live_status(session_id, "running")
                foreign_host = uuid.uuid4().hex
                app.state.host_store.upsert_on_connect(foreign_host, "Bob's test host", BOB)
                foreign_tunnel, foreign = await connect_host(foreign_host, BOB)
                disk_barrier = HostDiskStatusFrame([HostDiskVolume("/work", 1, 2)])
                retry_before = {key: replace(state) for key, state in keeper._retry.items()}
                crash_before, pending_before = dict(keeper._crashed), tuple(keeper._pending)
                try:
                    for reporting_runner in (reported_runner, child_runner):
                        await foreign_tunnel.send_input(
                            {
                                "type": "websocket.receive",
                                "text": encode_host_frame(
                                    HostRunnerExitedFrame(
                                        reporting_runner, "Synthetic unauthorized report", True
                                    )
                                ),
                            }
                        )
                        old_disk = foreign.disk_status
                        await foreign_tunnel.send_input(
                            {"type": "websocket.receive", "text": encode_host_frame(disk_barrier)}
                        )
                        async with asyncio.timeout(5):
                            while foreign.disk_status is old_disk:
                                await asyncio.sleep(0.01)
                        status = await client.get(
                            f"/v1/runners/{reporting_runner}/status", headers=AS_BOB
                        )
                        assert "error" not in status.json(), status.text
                    assert not grace.done() and not grace.cancelled()
                    assert keeper._retry == retry_before and keeper._crashed == crash_before
                    assert tuple(keeper._pending) == pending_before
                    assert (
                        factory.identities.get_identity(pid, _role).active_session_id == original
                    )
                    for session_id in (original, child.id):
                        observed = factory.conversation_store.get_conversation(session_id)
                        assert not observed.archived and not observed.labels.get(
                            "omnigent.last_task_error_code"
                        )
                    for reporting_runner, session_id in (
                        (reported_runner, original),
                        (child_runner, child.id),
                    ):
                        await tunnel.send_input(
                            {
                                "type": "websocket.receive",
                                "text": encode_host_frame(
                                    HostRunnerExitedFrame(
                                        reporting_runner, "Synthetic verified report", True
                                    )
                                ),
                            }
                        )
                        old_disk = connected.disk_status
                        await tunnel.send_input(
                            {"type": "websocket.receive", "text": encode_host_frame(disk_barrier)}
                        )
                        async with asyncio.timeout(5):
                            while connected.disk_status is old_disk:
                                await asyncio.sleep(0.01)
                        observed = factory.conversation_store.get_conversation(session_id)
                        assert (
                            observed.labels["omnigent.last_task_error_code"]
                            == "runner_process_crash"
                        )
                    assert grace.cancelled()
                    if gate == "crash-replicas":
                        from omnigent.factory.role_keepalive import FactoryRoleKeepalive

                        other_factory = client_for("factory")._transport.app.state.factory
                        other_keeper = other_factory.role_keepalive
                        restarted = FactoryRoleKeepalive(app, factory, keeper.owner_scope)
                        for observer in (other_keeper, restarted):
                            observer.attach(lambda: None)
                            try:
                                observer.wake(pid, reset=True)
                                await observer.run_pass()
                                assert not observer._crashed
                                assert not factory.conversation_store.get_conversation(
                                    original
                                ).archived
                                assert (
                                    factory.identities.get_identity(pid, _role).active_session_id
                                    == original
                                )
                            finally:
                                observer.detach()
                        clock[0] += 61
                        factory.wake_role_sessions(pid)
                        await keeper.run_pass()
                        replacement = factory.identities.get_identity(pid, _role).active_session_id
                        assert replacement and replacement != original
                        assert factory.conversation_store.get_conversation(original).archived
                        for _ in range(2):
                            factory.wake_role_sessions(pid)
                            await keeper.run_pass()
                            assert (
                                factory.identities.get_identity(pid, _role).active_session_id
                                == replacement
                            )
                        return
                finally:
                    await foreign_tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
                    await foreign_tunnel.wait(timeout=5)
                    if not grace.done():
                        grace.cancel()
                        await asyncio.gather(grace, return_exceptions=True)
                await factory.conversation_store.delete_conversation(child.id)
                assert factory.conversation_store.replace_runner_id(
                    original, uuid.uuid4().hex, expected_runner_id=reported_runner
                )
                factory.conversation_store.set_labels(
                    original,
                    {
                        "omnigent.last_task_error_code": "",
                        "omnigent.last_task_error_runner_id": "",
                        "omnigent.last_task_error_host_id": "",
                    },
                )
                for _ in range(3):
                    await keeper.run_pass()
                factory.role_session_ended(
                    factory.conversation_store.get_conversation(original), crashed=True
                )
                retry = next(state for key, state in keeper._retry.items() if key[2] == _role)
                before = replace(retry)
                assert before.failures and before.not_before > clock[0]
                disk = HostDiskStatusFrame([HostDiskVolume("/work", 30 * 1024**3, 100 * 1024**3)])
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(disk)}
                )
                async with asyncio.timeout(5):
                    while connected.disk_status is None:
                        await asyncio.sleep(0.01)
                assert retry == before
                unchanged = HostHarnessReadinessFrame(
                    configured_harnesses={"claude-native": False}
                )
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(unchanged)}
                )
                previous_disk = connected.disk_status
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(disk)}
                )
                async with asyncio.timeout(5):
                    while connected.disk_status is previous_disk:
                        await asyncio.sleep(0.01)
                assert retry == before
                ready = HostHarnessReadinessFrame(configured_harnesses={"claude-native": True})
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(ready)}
                )
                async with asyncio.timeout(5):
                    while connected.hello.configured_harnesses != {"claude-native": True}:
                        await asyncio.sleep(0.01)
                assert retry.failures == 0 and retry.not_before == 0
                from omnigent.server.host_registry import HarnessLoginState

                for kind in ("subscription", "api_key"):
                    observed = factory.conversation_store.get_conversation(original)
                    assert factory.conversation_store.replace_runner_id(
                        original, uuid.uuid4().hex, expected_runner_id=observed.runner_id
                    )
                    factory.role_session_ended(
                        factory.conversation_store.get_conversation(original), crashed=True
                    )
                    assert retry.failures and retry.not_before > clock[0]
                    accounts = {"claude-native": {"kind": kind}}
                    if kind == "subscription":
                        login_id = uuid.uuid4().hex
                        connected.harness_logins[login_id] = HarnessLoginState(
                            harness="claude-native",
                            status="pending",
                            expires_at=int(time.time()) + 60,
                        )
                        changed = HostHarnessLoginCompletedFrame(
                            login_id,
                            True,
                            configured_harnesses={"claude-native": True},
                            harness_accounts=accounts,
                        )
                    else:
                        changed = HostProbeAccountsResultFrame(uuid.uuid4().hex, "ok", accounts)
                    await tunnel.send_input(
                        {"type": "websocket.receive", "text": encode_host_frame(changed)}
                    )
                    async with asyncio.timeout(5):
                        while connected.hello.harness_accounts != accounts:
                            await asyncio.sleep(0.01)
                    assert retry.failures == 0 and retry.not_before == 0
                observed = factory.conversation_store.get_conversation(original)
                assert factory.conversation_store.replace_runner_id(
                    original, uuid.uuid4().hex, expected_runner_id=observed.runner_id
                )
                factory.role_session_ended(
                    factory.conversation_store.get_conversation(original), crashed=True
                )
                assert retry.failures and retry.not_before > clock[0]
                before_probe = replace(retry)
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(changed)}
                )
                previous_disk = connected.disk_status
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(disk)}
                )
                async with asyncio.timeout(5):
                    while connected.disk_status is previous_disk:
                        await asyncio.sleep(0.01)
                assert retry == before_probe
                await tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
                await tunnel.wait(timeout=5)
                tunnel, connected = await connect_host()
                assert retry.failures == 0 and retry.not_before == 0
            finally:
                await tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
                await tunnel.wait(timeout=5)
                _register_online_host(app, host_id, ALICE)
            observed = factory.conversation_store.get_conversation(original)
            assert factory.conversation_store.replace_runner_id(
                original, uuid.uuid4().hex, expected_runner_id=observed.runner_id
            )
            for _ in range(3):
                await keeper.run_pass()
            conversation = factory.conversation_store.get_conversation(original)
            # An ordinary failed turn isn't a dead session.
            factory.conversation_store.set_labels(
                original, {"omnigent.last_task_error_code": "upstream_failed"}
            )
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert factory.identities.get_identity(pid, _role).active_session_id == original
            # Recovery on another runner invalidates an earlier crash, even during backoff.
            old_runner = factory.conversation_store.get_conversation(original).runner_id
            new_runner = uuid.uuid4().hex
            factory.role_session_ended(
                factory.conversation_store.get_conversation(original), crashed=True
            )
            assert factory.conversation_store.replace_runner_id(
                original, new_runner, expected_runner_id=old_runner
            )
            clock[0] += 61
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
            assert not factory.conversation_store.get_conversation(original).archived
            factory.wake_role_sessions(pid, reset=True)
            for delay in (60, 120):
                conversation = factory.conversation_store.get_conversation(original)
                factory.role_session_ended(conversation, crashed=True)
                # Another owner's host activity must not erase this owner's retry pause.
                factory.role_owner_available(BOB)
                await keeper.run_pass()
                assert not factory.conversation_store.get_conversation(original).archived
                clock[0] += delay - 1
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert factory.identities.get_identity(pid, _role).active_session_id == original
                clock[0] += 2
                factory.wake_role_sessions(pid)
                await keeper.run_pass()
                assert factory.conversation_store.get_conversation(original).archived
                replacement = factory.identities.get_identity(pid, _role).active_session_id
                assert replacement and replacement != original
                original = replacement
            return
        with recorded_statements(db_uri) as queries:
            factory.wake_role_sessions(pid)
            await keeper.run_pass()
        if gate in ("factory-off", "background-off"):
            assert queries == []
        assert factory.conversation_store.list_conversations().data == []
    finally:
        keeper.detach()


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
    _online_host(app, monkeypatch)
    for identity_id in ["orchestrator", role.json()["id"]]:
        started = await _start(client, pid, identity_id)
        assert started.status_code == 200, started.text
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["session_id"]
        )
        assert session is not None and session.agent_id == NATIVE_AGENT_ID
        assert session.host_id is None and session.workspace is None
        again = await _start(client, pid, identity_id)
        assert again.status_code == 200 and again.json()["session_id"] == session.id
    ticket = await client.post(
        f"/v1/projects/{pid}/tickets", json={"title": "Our first task"}, headers=HEADERS
    )
    assert ticket.status_code == 200 and ticket.json()["title"] == "Our first task", ticket.text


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


@pytest.mark.parametrize("saved_agent", [False, True], ids=["absent", "deleted"])
@pytest.mark.parametrize(
    "project_default", [False, True], ids=["native-default", "project-default"]
)
async def test_role_start_distinguishes_an_absent_agent_from_a_deleted_selection(
    client_for: Any, monkeypatch: pytest.MonkeyPatch, saved_agent: bool, project_default: bool
) -> None:
    """A deleted saved selection requires repair while existing project defaults still apply."""
    client = client_for("factory")
    app = client._transport.app
    config = {"host_type": "managed"}
    if project_default:
        config["agent_id"] = PROJECT_AGENT_ID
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
    if saved_agent:
        assert app.state.agent_store.delete(agent_id)
    _online_host(app, monkeypatch)
    started = await _start(client, pid, role.json()["id"])
    if saved_agent and not project_default:
        assert started.status_code == 400, started.text
        assert started.json()["error"] == {
            "code": "factory_role_agent_required",
            "message": "Choose an agent for the Developer",
        }
        assert app.state.factory.conversation_store.list_conversations().data == []
    else:
        assert started.status_code == 200, started.text
        session = app.state.factory.conversation_store.get_conversation(
            started.json()["session_id"]
        )
        assert session is not None
        assert session.agent_id == (PROJECT_AGENT_ID if project_default else NATIVE_AGENT_ID)
