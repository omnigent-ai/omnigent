"""Sessions started as a Factory project identity: its overrides, label and binding."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import uuid
from collections.abc import AsyncIterator, Collection
from contextvars import ContextVar
from dataclasses import replace
from difflib import SequenceMatcher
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
from omnigent.server.auth import LEVEL_MANAGE, LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    PROJECT_IDENTITY_ROLLOVER_PREFIX,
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
            host_store=HostStore(db_uri),
            auth_provider=UnifiedAuthProvider(source="header") if authenticated else None,
            feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
            plane=plane,
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        clients.append(client)
        return client

    yield make
    for client in clients:
        app = client._transport.app
        if app.state.factory_rollover is not None:
            await app.state.factory_rollover.stop()
        await client._transport.app.state.factory.stop_role_starts()
        await client._transport.app.state.role_session_create.aclose()
        role_sessions = client._transport.app.state.role_sessions
        if isinstance(role_sessions, HttpRoleSessions):
            await role_sessions.aclose()
        app.state.factory.close()
        await client.aclose()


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

    response = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "project_identity_id": identity_id},
        headers=HEADERS,
    )
    assert response.status_code == 201, response.text
    session = response.json()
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
    with recorded_statements(db_uri) as statements:
        response = await client.post(
            "/v1/sessions",
            json={"project_id": project_id, "project_identity_id": identity_id},
            headers=HEADERS,
        )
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

    # Pin ordinary append and claim SQL: a small label subquery can hide in unchanged results.
    from omnigent.entities.conversation import NewConversationItem
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    store = client._transport.app.state.factory.conversation_store

    def append_and_claim(store: Any) -> list[str]:
        from omnigent.db.db_models import SqlConversation, current_workspace_id

        # Both writes must advance updated_at, regardless of a wall-clock second boundary.
        with store._conv_engine.begin() as connection:
            connection.execute(
                sa.update(SqlConversation)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.id == session["id"],
                )
                .values(updated_at=0)
            )
        with recorded_statements(engines=[store._conv_engine]) as pending_sql:
            [saved] = store.append(
                session["id"],
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                        stable_id=uuid.uuid4().hex,
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "Queued"}]
                        ),
                    )
                ],
            )
            assert store.transition_pending_input(
                session["id"], saved.id, expected="in_progress", status="incomplete"
            )
        return pending_sql

    pending_sql = append_and_claim(store)
    # Digests pin the mainline methods' statement lists, excluding bound parameter values.
    expected = {
        "sqlite": "48bdc2f7d259535ccf25964421ae75b0b0d902e99e8771019fb9573d8139e7bc",
        "postgresql": "9dd553b80476949e8119550009f603ab9d02dd3afed5b4adb4eb6e8fc88e58b8",
    }
    dialect = store._conv_engine.dialect.name
    if dialect in expected:
        assert hashlib.sha256(json.dumps(pending_sql).encode()).hexdigest() == expected[dialect]
    assert not any("SELECT conversation_labels.value" in sql for sql in pending_sql)

    # With Factory on, only the two bounded label probes may differ for an ordinary session.
    enabled_store = client_for("factory")._transport.app.state.factory.conversation_store
    enabled_sql = append_and_claim(enabled_store)
    probes = []
    for tag, _a, _b, start, end in SequenceMatcher(a=pending_sql, b=enabled_sql).get_opcodes():
        assert tag in {"equal", "insert"}
        if tag == "insert":
            probes.extend(enabled_sql[start:end])
    assert len(probes) == 2 and probes[0] == probes[1]
    probe = probes[0].replace('"', "").replace("`", "")
    assert "SELECT conversation_labels.key, conversation_labels.value" in probe
    assert "conversation_labels.key IN (" in probe
    # The project process holds a read-only store wrapper and never installs a write fence.
    client_for("factory", plane="project")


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
        *(
            PROJECT_IDENTITY_ROLLOVER_PREFIX + name
            for name in ("reservation", "successor", "predecessor", "finished")
        ),
    ],
)
async def test_clients_cant_set_the_identity_label(
    client_for: Any, db_uri: str, label: str
) -> None:
    client = client_for("factory")
    project_id, identity_id = await _project_with_identity(client, db_uri, factory_on=True)
    seeded = await client.post(
        "/v1/sessions",
        json={"project_id": project_id, "labels": {label: identity_id}},
        headers=HEADERS,
    )
    copied_rollover = label.lower().startswith(PROJECT_IDENTITY_ROLLOVER_PREFIX)
    assert seeded.status_code == (201 if copied_rollover else 400), seeded.text
    if copied_rollover:
        assert label not in seeded.json()["labels"]
    created = await client.post("/v1/sessions", json={"project_id": project_id}, headers=HEADERS)
    assert created.status_code == 201, created.text
    patched = await client.patch(
        f"/v1/sessions/{created.json()['id']}",
        json={"labels": {label: identity_id}},
        headers=HEADERS,
    )
    assert patched.status_code == 400
    # Reserved metadata must stay immutable when a client tries the empty-value clear form.
    session_id = created.json()["id"]
    SqlAlchemyConversationStore(db_uri).set_labels(session_id, {label: identity_id})
    cleared = await client.patch(
        f"/v1/sessions/{session_id}", json={"labels": {label: ""}}, headers=HEADERS
    )
    assert cleared.status_code == 400
    assert (
        SqlAlchemyConversationStore(db_uri).get_conversation(session_id).labels[label]
        == identity_id
    )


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

        def answer(connection, payload):
            frame = decode_host_frame(payload)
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
        resumed = await _start(first, project_id, identity_id)
        assert resumed.status_code == 200, resumed.text
        assert (resumed.json()["session_id"], resumed.json()["created"]) == (session_id, False)
        assert len(launches) == (0 if remote_role else 1), resumed.json()
        session = store.get_conversation(session_id)
        assert session is not None and not session.archived
        assert session.runner_id == (
            "remote-lead-runner"
            if remote_role
            else token_bound_runner_id(launches[0].binding_token)
        )
        assert remote.state.tunnel_registry.get(session.runner_id) is not None
        if state == "placed-lead-managed-offline":
            assert hosts.is_online(host_id)
            assert hosts.get_host(host_id).sandbox_id != "sb-stopped-role"
            assert session.host_id == host_id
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
        json={"config": {"agent_id": BYPASS_AGENT_ID}},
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
    monkeypatch.setattr(app.state.host_registry, "send_text", _answer_workspace_and_launch)
    return host_id


@pytest.mark.parametrize("creator", ["bypass", "automation", "plan"])
async def test_an_identity_session_takes_no_mode_from_whoever_starts_it(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    creator: str,
    request: pytest.FixtureRequest,
) -> None:
    from omnigent.server.scheduled.harness_settings import (
        forget_unrecorded_legacy_run_session,
        note_unrecorded_legacy_run_session,
    )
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
        request.addfinalizer(
            lambda: forget_unrecorded_legacy_run_session(agent[ORCHESTRATION_SOURCE_HEADER])
        )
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
        conversations.set_labels(
            old_id,
            {
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "predecessor": uuid.uuid4().hex,
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "finished": "1",
            },
        )
        for turn in range(2):
            snapshot = (await client.get(role, headers=HEADERS)).json()
            labels = dict(snapshot["labels"])
            labels.setdefault("omnigent.claude_native.bridge_id", old_id)
            replacement = clear_replacement_create_body(
                snapshot, agent_id=snapshot["agent_id"], labels=labels
            )
            assert labels[ROLE_CONTINUATION_SOURCE_LABEL_KEY] == snapshot["id"]
            before = {row.id for row in conversations.list_conversations(limit=100).data}
            if not turn:
                # Copied 'finished' metadata cannot hide an unfinished source handoff.
                conversations.delete_label(
                    snapshot["id"], PROJECT_IDENTITY_ROLLOVER_PREFIX + "finished"
                )
                unfinished = await client.post("/v1/sessions", json=replacement, headers=HEADERS)
                assert unfinished.status_code == 409, unfinished.text
                assert (
                    identities.get_identity(project_id, identity_id).active_session_id
                    == snapshot["id"]
                )
                conversations.set_labels(
                    snapshot["id"], {PROJECT_IDENTITY_ROLLOVER_PREFIX + "finished": "1"}
                )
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
            assert not any(
                key.startswith(PROJECT_IDENTITY_ROLLOVER_PREFIX) for key in active.labels
            )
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


@pytest.mark.parametrize(
    "items,compacted,tokens,window,enabled,expected",
    [
        (1500, 0, "0", "0", True, True),
        (1500, 1499, "0", "0", True, False),
        (1499, 0, "499", "1000", True, False),
        (1, 0, "500", "1000", True, True),
        (1, 0, "bad", "1000", True, False),
        (1, 0, "500", "0", True, False),
        (1500, 0, "1000", "1000", False, False),
    ],
)
async def test_lead_rollover_threshold_contract(
    items: int, compacted: int, tokens: str, window: str, enabled: bool, expected: bool
) -> None:
    # This grid guards the interaction of compaction offsets, reported ratios and opt-out.
    from omnigent.entities import Conversation
    from omnigent.factory.lead_rollover import over_threshold
    from omnigent.factory.project_settings import validate_orchestrator_rollover

    conversation = Conversation(
        id=uuid.uuid4().hex,
        root_conversation_id=uuid.uuid4().hex,
        created_at=0,
        updated_at=0,
        next_position=items,
        labels={"omnigent.last_context_tokens": tokens, "omnigent.last_context_window": window},
    )
    settings = validate_orchestrator_rollover({"enabled": enabled})
    assert over_threshold(conversation, settings, compacted_position=compacted) is expected


async def test_lead_handoff_reads_bounded_open_ticket_history(
    client_for: Any, db_uri: str
) -> None:
    # Real histories guard against losing human asks or leaking closed tickets at the cap.
    from omnigent.factory.lead_rollover import HANDOFF_MAX_BYTES, build_handoff
    from omnigent.factory.ticket_store import EventActor

    client = client_for("factory")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    factory = client._transport.app.state.factory
    project = factory.project(project_id)
    old_id = uuid.uuid4().hex
    assert project is not None
    ticket = factory.tickets.create_ticket(
        project_id,
        title="Keep this work",
        description="Still in progress",
        labels=[{"key": "needs-human", "value": "Please approve the release"}],
        stage_id="open",
        actor=EventActor(user_id=ALICE),
    )
    for actor, text in (
        (EventActor(user_id=ALICE), "Please preserve my request"),
        (EventActor(user_id=ALICE, session_id=old_id), "The Lead will continue this work"),
        (EventActor(user_id=ALICE, session_id=uuid.uuid4().hex), "Unrelated worker reply"),
    ):
        factory.tickets.append_event(
            project_id, ticket.id, kind="comment", payload={"text": text}, actor=actor
        )
    factory.tickets.create_ticket(
        project_id,
        title="Closed work must stay out",
        description="",
        stage_id="done",
        actor=EventActor(user_id=ALICE),
    )
    handoff = build_handoff(factory, project, old_id)
    assert "Please preserve my request" in handoff
    assert "Please approve the release" in handoff
    assert "The Lead will continue this work" in handoff
    assert "Unrelated worker reply" not in handoff
    assert "Closed work must stay out" not in handoff
    for index in range(32):
        factory.tickets.create_ticket(
            project_id,
            title=f"More work {index}",
            description="漢" * 2000,
            stage_id="open",
            actor=EventActor(user_id=ALICE),
        )
    handoff = build_handoff(factory, project, old_id)
    assert len(handoff.encode()) <= HANDOFF_MAX_BYTES
    assert handoff.count('"ticket_id"') <= 30


@pytest.mark.parametrize("harness", ["claude-sdk", "codex-native"])
async def test_role_handoff_is_only_executable_after_binding(
    client_for: Any, db_uri: str, harness: str
) -> None:
    # A latest-input-only native model must receive the handoff, while losing candidates never run.
    from omnigent.db.db_models import current_workspace_id
    from omnigent.db.utils import now_epoch
    from omnigent.factory.lead_rollover import (
        PREDECESSOR,
        RESERVATION,
        LeadRollover,
    )
    from omnigent.factory.ticket_store import EventActor

    client = client_for("factory,factory_lead_rollover_writes")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    factory = app.state.factory
    agent_id = uuid.uuid4().hex
    location = f"{agent_id}/bundle"
    factory.artifact_store.put(
        location,
        bundle_files(
            {
                "config.yaml": _spec(
                    "handoff-agent",
                    f"harness: {harness}"
                    + ("\n    permission_mode: default" if harness == "claude-sdk" else ""),
                )
            }
        ),
    )
    factory.agent_store.create(agent_id, "handoff-agent", location)
    store = factory.conversation_store
    old = store.create_conversation(
        project_id=project_id,
        agent_id=agent_id,
        labels={
            PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
            RESERVATION: json.dumps({"at": 0, "position": 0}),
        },
    )
    app.state.permission_store.grant(ALICE, old.id, LEVEL_OWNER)
    assert factory.identities.set_active_session(
        project_id, LEAD_IDENTITY_UUID, old.id, expected=None
    )
    factory.tickets.create_ticket(
        project_id,
        title="Review freeze checkpoint",
        description="Keep this work open",
        stage_id="open",
        actor=EventActor(user_id=ALICE),
    )
    role_request = RoleSessionRequest(
        workspace_id=current_workspace_id(),
        project_id=project_id,
        identity_id=LEAD_IDENTITY_UUID,
        start_key=f"rollover:{old.id}",
        user_id=ALICE,
        title="Lead",
        fields={"agent_id": agent_id},
    )
    assert "seed" not in RoleSessionRequest.model_fields
    first, joined = await asyncio.gather(
        app.state.role_sessions.create(role_request), app.state.role_sessions.create(role_request)
    )
    assert first.session_id == joined.session_id
    assert store.list_items(first.session_id).data == []
    assert store.list_pending_inputs(first.session_id) == []
    unbound = store.get_conversation(first.session_id)
    with recorded_statements(db_uri) as statements:
        assert await factory.before_role_delivery(unbound)
    assert statements == []
    store.set_labels(first.session_id, {PREDECESSOR: old.id})
    assert not await factory.before_role_delivery(store.get_conversation(first.session_id))
    assert store.list_pending_inputs(first.session_id) == []
    assert factory.identities.set_active_session(
        project_id, LEAD_IDENTITY_UUID, first.session_id, expected=old.id
    )
    loser = await app.state.role_sessions.create(
        role_request.model_copy(update={"start_key": "losing-rollover"})
    )
    assert not factory.identities.set_active_session(
        project_id, LEAD_IDENTITY_UUID, loser.session_id, expected=old.id
    )
    await app.state.role_sessions.discard(loser.session_id)
    assert store.get_conversation(loser.session_id).archived
    assert store.list_pending_inputs(loser.session_id) == []
    app.state.host_sharded = True
    runner_id = f"runner-{uuid.uuid4().hex}"
    store.set_runner_id(first.session_id, runner_id)
    store.touch_runner_liveness([runner_id], now_epoch())
    assert await LeadRollover(
        app, app.state.session_inputs, writes_enabled=app.state.factory_rollover.writes_enabled
    ).check(old.id, ALICE)
    [takeover] = store.list_pending_inputs(first.session_id)
    text = takeover.data.content[0]["text"]
    assert "Review freeze checkpoint" in text and "LEAD_HANDOFF" in text
    assert len(text.encode()) <= 24 * 1024
    assert store.list_items(first.session_id).data == []


@pytest.mark.parametrize(
    "phase",
    [
        "items",
        "ratio",
        "reserved",
        "swapped",
        "two-replicas",
        "pending",
        "retried-before-transfer",
        "submitted",
        "submitted-gate-off",
        "submitted-project-off",
        "archive-gate-pulse",
        "archive-replica-reopen",
        "archive-running",
        "archive-foreign-attempt",
        "archive-stale-attempt",
        "unconfirmed-timeout",
        "attachment",
        "attachment-reopened",
        "attachment-retried",
        "confirmed",
        "deleted-predecessor",
        "next-touch",
        "next-touch-http",
        "next-touch-routed",
        "overflow",
        "dispatch-failed",
        "disabled",
        "http",
        "off",
        "background-off",
        "candidate-reservation-lost",
        "candidate-old-archived",
        "candidate-old-busy",
        "candidate-post-create-error",
        "candidate-post-create-cancel",
        "placement-missing",
        "placement-host",
        "placement-parent",
        "placement-joined",
        "writers-off",
        "finish-writers-off",
        "finish-source-echo",
        "state-background-deadline",
        "state-worker-recovery",
        "state-retired-gate-off",
        "state-owner-archived-pending",
        "state-owner-archive-during-rollback",
        "state-owner-archive-after-transfer",
        "state-unknown-reservation",
        "state-abandoned-archived",
        "state-abandoned-closed",
        "state-abandoned-deleted",
        "state-abandoned-identity",
        "state-orphan-candidate",
        "late-origin-not-replayed",
        "resume-writers-on",
        "writers-paused",
        "native-paused",
        "native-before-snapshot",
        "native-busy-before-snapshot",
        "queued-busy-before-snapshot",
        "queued-echo-writes-off",
        "native-worker-recovery",
        "native-worker-cancelled",
        "native-settle-error",
        "native-deadline-error",
        "native-discard-error",
        "native-legacy-watch",
        "native-expired-bubble",
        "native-cancelled-5xx",
        "native-retry-inflight",
        "native-retry-restart",
        "native-retry-admission",
        "native-retry-owner-cancelled",
        "native-retry-borrower-refused",
        "native-confirmed-retry",
        "native-confirmed-stale-memory",
        "native-duplicate-ack",
        "native-routing-cancelled",
        "native-runner-recovery",
        "native-runner-cancelled",
        "native-incomplete",
        "native-attributed",
        "native-timer",
        "native-parent-wake",
        "native-ambiguous",
        "native-server-error",
        "native-dead-sender",
        "native-forward-failed",
        "native-writers-off",
        "closed-drain-flags-off",
        "archive-deadline",
        "archive-flag",
    ],
)
async def test_lead_rollover_crash_and_delivery_contract(
    client_for: Any, db_uri: str, phase: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Durable phase recovery and real queues guard against lost or duplicated late inputs.
    from omnigent.db.db_models import current_workspace_id
    from omnigent.db.utils import now_epoch
    from omnigent.entities.conversation import NewConversationItem
    from omnigent.factory.lead_rollover import (
        FINISHED,
        PREDECESSOR,
        RESERVATION,
        SUCCESSOR,
        LeadRollover,
    )

    features = (
        "factory"
        if phase in {"writers-off", "native-writers-off", "queued-echo-writes-off"}
        else "factory,factory_lead_rollover_writes"
    )
    client = client_for(features if phase != "off" else "")
    project_id, _ = await _project_with_identity(client, db_uri, factory_on=True)
    app = client._transport.app
    factory = app.state.factory
    store = factory.conversation_store
    if phase == "closed-drain-flags-off":
        # A handoff's jitter must not change ordinary closed-queue timing or off-path reads.
        import time
        from types import SimpleNamespace

        from starlette.datastructures import Headers

        from omnigent.server import startup_inputs
        from omnigent.server.auth import LEVEL_EDIT
        from omnigent.server.schemas import SessionEventInput
        from omnigent.session_level_cap import (
            FORWARDED_INPUT_CAP_LABEL,
            FORWARDED_INPUTS_CLOSED_LABEL,
        )

        session = store.create_conversation(
            project_id=project_id,
            agent_id=NATIVE_AGENT_ID,
            labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
        )
        rollover = app.state.factory_rollover
        assert rollover is not None
        for flags in ("factory_lead_rollover_writes", "factory"):
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": flags})
            with recorded_statements(engines=[sa.engine.Engine]) as statements:
                assert not await rollover.needs_native_admission(session)
            assert statements == []
        all_flags = "factory,factory_forwarded_turn_caps,factory_lead_rollover_writes"
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": all_flags})
        projected = store.get_conversation(session.id, label_keys=())
        with recorded_statements(engines=[sa.engine.Engine]) as statements:
            assert not await rollover.needs_native_admission(projected)
        assert statements == []
        monkeypatch.setattr(
            startup_inputs, "time", SimpleNamespace(**{**vars(time), "monotonic": lambda: 1000.0})
        )
        for mode in ("no-rollover", "writes-off", "no-identity", "rollover"):
            app.state.factory_rollover = None if mode == "no-rollover" else rollover
            app.state.feature_flags = resolve_feature_flags(
                {
                    "OMNIGENT_FEATURES": all_flags.replace(",factory_lead_rollover_writes", "")
                    if mode == "writes-off"
                    else all_flags
                }
            )
            inputs = startup_inputs.ManagedStartupInputs(store, None)
            saved = await inputs.enqueue(
                session.id,
                SessionEventInput(**_message("Wait for the continuation")),
                user_id=ALICE,
                headers=Headers(),
                first=False,
                factory_level_cap=LEVEL_EDIT,
            )
            store.set_labels(
                session.id,
                {
                    FORWARDED_INPUT_CAP_LABEL: json.dumps({saved.id: LEVEL_EDIT}),
                    FORWARDED_INPUTS_CLOSED_LABEL: "a" * 32,
                },
            )

            async def claim(context, session_id, body):
                assert not await context.claim(store, session_id)
                return {"queued": True, "item_id": context.input_id}

            inputs.dispatch = claim
            delays = []
            for _ in range(8):
                await inputs._deliver(
                    app,
                    session.id,
                    store.get_item(session.id, saved.id),
                    label_keys=() if mode == "no-identity" else None,
                )
                delays.append(inputs._closed_retry_wait((current_workspace_id(), session.id)))
            expected = [1, 2, 4, 8, 16, 32, 60, 60]
            if mode == "rollover":
                assert delays[0] == 1
                assert all(
                    0.8 * cap <= delay <= cap for delay, cap in zip(delays, expected, strict=True)
                )
            else:
                assert delays == expected, mode
            assert store.get_item(session.id, saved.id).status == "in_progress"
            await inputs.shutdown()
            store.set_labels(session.id, {FORWARDED_INPUTS_CLOSED_LABEL: ""})
        app.state.factory_rollover = rollover
        return
    placement_host = None
    launched = []
    if phase not in {
        "off",
        "background-off",
        "disabled",
        "http",
        "placement-missing",
    }:
        from omnigent.host.frames import HostLaunchRunnerFrame, decode_host_frame
        from tests.server.integration.test_session_orchestration import (
            _answer_workspace_and_launch,
        )

        placement_host = _online_host(app, monkeypatch)

        def launch_then_detach(connection: Any, payload: str) -> None:
            _answer_workspace_and_launch(connection, payload)
            if isinstance(decode_host_frame(payload), HostLaunchRunnerFrame):
                launched.append(True)
                if phase == "candidate-reservation-lost":
                    store.set_labels(
                        old.id,
                        {
                            RESERVATION: json.dumps(
                                {
                                    "position": 0,
                                    "at": now_epoch(),
                                    "token": "another-attempt",
                                }
                            )
                        },
                    )
                elif phase == "candidate-old-archived":
                    store.update_conversation(old.id, archived=True)
                elif phase == "candidate-old-busy":
                    store.set_session_live_status(old.id, "running")
                # The host connection moves to another replica after accepting the launch.
                app.state.host_registry.deregister(placement_host, conn=connection)

        monkeypatch.setattr(app.state.host_registry, "send_text", launch_then_detach)
    parent = (
        store.create_conversation(host_id=placement_host, workspace="/work/p")
        if phase == "placement-parent"
        else None
    )
    old = store.create_conversation(
        host_id=placement_host
        if parent is None and phase not in {"native-runner-recovery", "native-runner-cancelled"}
        else None,
        workspace="/work/p",
        kind="sub_agent" if parent else "default",
        parent_conversation_id=parent.id if parent else None,
        project_id=project_id,
        agent_id=NATIVE_AGENT_ID if phase.startswith("native-") else PROJECT_AGENT_ID,
        labels={PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID},
    )
    permissions = app.state.permission_store
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, old.id, LEVEL_OWNER)
    factory.identities.set_active_session(project_id, LEAD_IDENTITY_UUID, old.id)
    factory.settings.update(
        project_id,
        actor_user_id=ALICE,
        changes={
            "orchestrator_rollover": {
                "items": 1500 if phase == "ratio" else 1,
                "enabled": phase != "disabled",
            }
        },
    )
    store.append(
        old.id,
        [
            NewConversationItem(
                type="message",
                response_id="original",
                data=MessageData(
                    role="assistant",
                    agent="claude",
                    content=[{"type": "output_text", "text": "Initial work done"}],
                ),
                created_by=ALICE,
            )
        ],
    )
    # Capture the completed assistant turn's activity labels for no-write controls.
    old = store.get_conversation(old.id)
    if phase == "http":
        _use_role_form(client, "http")
    if phase == "background-off":
        app.state.factory_background_gate = lambda: False
    rollover = LeadRollover(
        app, app.state.session_inputs, writes_enabled=app.state.factory_rollover.writes_enabled
    )
    if phase.startswith("candidate-"):
        # A successful create can outlive any pre-swap race without becoming the Lead.
        if phase.startswith("candidate-post-create-"):
            from omnigent.db.query_context import current_query_name

            failed = []
            error = asyncio.CancelledError if phase.endswith("cancel") else RuntimeError

            def fail_after_create(
                _conn: Any, _cursor: Any, _sql: str, parameters: Any, *_args: Any
            ) -> None:
                values = parameters.values() if isinstance(parameters, dict) else parameters
                if (
                    launched
                    and not failed
                    and RESERVATION in values
                    and (current_query_name() or "").endswith(".replace_label_if")
                ):
                    failed.append(True)
                    raise error("Post-create failure")

            sa.event.listen(sa.Engine, "before_cursor_execute", fail_after_create)
            try:
                with pytest.raises(error):
                    await rollover.check(old.id, ALICE)
            finally:
                sa.event.remove(sa.Engine, "before_cursor_execute", fail_after_create)
            assert failed
        else:
            await rollover.check(old.id, ALICE)
        sessions = [
            session
            for session in store.list_conversations(include_archived=True).data
            if session.project_id == project_id
        ]
        [candidate] = [session for session in sessions if session.id != old.id]
        assert candidate.archived
        assert candidate.runner_id is not None
        assert (
            factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
            == old.id
        )
        assert PREDECESSOR not in candidate.labels
        return
    if phase in {"queued-busy-before-snapshot", "queued-echo-writes-off"}:
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput

        queued = await app.state.session_inputs.enqueue(
            old.id,
            SessionEventInput.model_validate(_message("Queued while the Lead was busy")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
        assert store.transition_pending_input(
            old.id, queued.id, expected="in_progress", status="incomplete"
        )
        [answer] = store.append(
            old.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="earlier-turn-answer",
                    data=MessageData(
                        role="assistant",
                        agent="claude",
                        content=[{"type": "output_text", "text": "Earlier work completed"}],
                    ),
                )
            ],
        )
        # Echoes must not load rollover labels with writes off; pending writes retain their fence.
        label_reads = []

        def capture_echo_labels(
            _conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, _many: bool
        ) -> None:
            # Existing session-recovery metadata reads are not rollover-guard reads.
            keys = [
                value for values in context.compiled_parameters or [] for value in values.values()
            ]
            if "conversation_labels" in sql.lower() and PROJECT_IDENTITY_LABEL_KEY in keys:
                label_reads.append(sql)

        sa.event.listen(sa.Engine, "before_cursor_execute", capture_echo_labels)
        try:
            [echo] = store.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="queued-echo",
                        stable_id=queued.id,
                        replaces_pending_id=queued.id,
                        data=queued.data.model_copy(update={"startup_options": None}),
                        created_by=ALICE,
                    )
                ],
            )
        finally:
            sa.event.remove(sa.Engine, "before_cursor_execute", capture_echo_labels)
        assert echo.id == queued.id
        newest = store.list_items(old.id, type="message", order="desc", limit=1).data[0]
        if phase == "queued-echo-writes-off":
            assert label_reads == []
            assert echo.position == queued.position and echo.created_at == queued.created_at
            assert newest.id == answer.id
        else:
            assert echo.position > answer.position
            assert newest.id == echo.id
            store.set_session_live_status(old.id, "idle")
            assert not await rollover.check(old.id, ALICE)
            assert RESERVATION not in store.get_labels(old.id, (RESERVATION,))
            assert (
                factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
                == old.id
            )
        return
    if phase.startswith("native-"):
        # A real native send must hold retirement until its echo, without a second delivery.
        from omnigent.runtime import pending_inputs
        from omnigent.server.routes.sessions import _persist_external_conversation_item
        from omnigent.server.schemas import SessionEventInput

        store.set_labels(old.id, {"omnigent.wrapper": CLAUDE_NATIVE_AGENT_NAME})
        arrived, release = asyncio.Event(), asyncio.Event()
        stable_id = uuid.uuid4().hex
        seen = []
        stream_done = asyncio.Event()
        routing_paused, routing_release = asyncio.Event(), asyncio.Event()
        if phase == "native-routing-cancelled":
            from omnigent.runtime import _globals
            from omnigent.server.routing_backend import RoutingBackends

            class PausedRouter:
                async def route(
                    self, message: str, available_models: dict[str, list[str]]
                ) -> None:
                    routing_paused.set()
                    await routing_release.wait()

            monkeypatch.setattr(
                _globals._caps, "routing_backends", RoutingBackends(local=PausedRouter())
            )
            store.update_conversation(old.id, cost_control_mode_override="on", model_override=None)

        async def persist_echo(content: list[dict[str, Any]] | None = None) -> None:
            await _persist_external_conversation_item(
                old.id,
                store.get_conversation(old.id),
                SessionEventInput(
                    type="external_conversation_item",
                    data={
                        "item_type": "message",
                        "response_id": "native-echo",
                        **(
                            {"source_id": "native-source:accepted:1"}
                            if phase == "native-duplicate-ack"
                            else {}
                        ),
                        "item_data": {
                            "role": "user",
                            "content": body["data"]["content"] if content is None else content,
                        },
                    },
                ),
                store,
                created_by=ALICE,
            )

        class NativeStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"session.heartbeat"}\n\n'
                await stream_done.wait()
                yield b"data: [DONE]\n\n"

        async def runner(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/stream"):
                return httpx.Response(200, stream=NativeStream())
            if request.url.path.endswith("/events"):
                event = json.loads(request.content)
                if "Native work during retirement" in str(event):
                    seen.append(event)
                    arrived.set()
                    await release.wait()
                    if phase == "native-duplicate-ack" and len(seen) > 1:
                        return httpx.Response(
                            200,
                            json={
                                "status": "duplicate",
                                "accepted_delivery_attempt_id": seen[0]["delivery_attempt_id"],
                            },
                        )
                    if (
                        phase in {"native-forward-failed", "native-retry-borrower-refused"}
                        and len(seen) == 1
                    ):
                        return httpx.Response(409, json={"detail": "Runner refused input"})
                    if phase in {"native-server-error", "native-cancelled-5xx"}:
                        return httpx.Response(500, json={"detail": "Internal server error"})
                    if phase == "native-ambiguous":
                        raise httpx.ReadTimeout("Forward reply was lost", request=request)
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner"
        ) as remote:
            from tests.runner.test_routing import _FakeWebSocket, _hello

            native_token = f"runner-{uuid.uuid4().hex}"
            native_runner_id = token_bound_runner_id(native_token)
            app.state.tunnel_registry.register(
                native_runner_id,
                _FakeWebSocket(),
                _hello(harnesses=["claude-sdk", "claude-native"]),
                owner=ALICE,
            )
            app.state.runner_router._clients[native_runner_id] = remote
            store.set_runner_id(old.id, native_runner_id)
            store.touch_runner_liveness([native_runner_id], now_epoch())
            rolling = None
            binding_ready = asyncio.Event()
            binding_release = threading.Event()
            during_rollover = phase in {
                "native-paused",
                "native-dead-sender",
                "native-forward-failed",
                "native-ambiguous",
                "native-server-error",
            }
            if during_rollover:
                from sqlalchemy.orm import Session

                from omnigent.db.query_context import current_query_name

                loop = asyncio.get_running_loop()

                def hold_committed_binding(_session: Any) -> None:
                    if (current_query_name() or "").endswith(".set_project_identity_session"):
                        # The CAS has committed and released its lock; admission is still open.
                        loop.call_soon_threadsafe(binding_ready.set)
                        if not binding_release.wait(10):
                            raise TimeoutError("Native admission did not reach the runner")

                sa.event.listen(Session, "after_commit", hold_committed_binding)
                rolling = asyncio.create_task(rollover.check(old.id, ALICE))
                await asyncio.wait_for(binding_ready.wait(), timeout=10)
                assert (
                    factory.identities.get_identity(
                        project_id, LEAD_IDENTITY_UUID
                    ).active_session_id
                    != old.id
                )
            if phase == "native-ambiguous":
                from omnigent.entities.conversation import ErrorData
                from omnigent.stores.conversation_store import UNCONFIRMED_INPUT_SCAN_CAP

                # A sparse scan must warn that unconfirmed receipts can lie past its window.
                store.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="error",
                            response_id="other-error",
                            data=ErrorData(
                                code="other", message="Earlier diagnostic", source="harness"
                            ),
                        )
                        for _ in range(UNCONFIRMED_INPUT_SCAN_CAP + 1)
                    ],
                )
            body = _message("Native work during retirement")
            body["data"]["stable_id"] = stable_id
            if phase == "native-retry-borrower-refused":
                attached = factory.file_store.create(
                    "refused.txt", 7, "text/plain", session_id=old.id
                )
                factory.artifact_store.put(attached.blob_key or attached.id, b"refused")
                body["data"]["content"].append({"type": "input_file", "file_id": attached.id})
            headers = {
                "X-Forwarded-Email": ALICE,
                RUNNER_TUNNEL_TOKEN_HEADER: native_token,
                "x-omnigent-background-session-titles": "off",
            }
            if phase == "native-attributed":
                body["created_by"] = ALICE
            if phase == "native-ambiguous":
                body["model_override"] = "private-model"

            async def send() -> httpx.Response:
                if phase == "native-timer":
                    from omnigent.entities import ScheduledTask
                    from omnigent.server.scheduled.fire import FireDeps, _send_prompt

                    deps = FireDeps(
                        app.state.scheduled_task_store,
                        app.state.agent_store,
                        store,
                        app.state.permission_store,
                        app.state.host_store,
                        app.state.host_registry,
                        runner_router=app.state.runner_router,
                        app_state=app.state,
                        file_store=factory.file_store,
                        artifact_store=factory.artifact_store,
                        startup_inputs=app.state.session_inputs,
                    )
                    task = ScheduledTask(
                        id=uuid.uuid4().hex,
                        name="timer",
                        prompt="Native work during retirement",
                        rrule="FREQ=DAILY",
                        user_id=ALICE,
                        agent_id=old.agent_id,
                        timezone="UTC",
                        created_at=now_epoch(),
                        kind="timer",
                        session_mode="continue",
                        session_id=old.id,
                    )
                    await _send_prompt(deps, store.get_conversation(old.id), remote, task)
                    return httpx.Response(202, json={"queued": True})
                if phase == "native-parent-wake":
                    from omnigent.server.routes.sessions import _wake_parent_for_blocked_child

                    child = store.create_conversation(
                        parent_conversation_id=old.id, kind="sub_agent"
                    )
                    assert await _wake_parent_for_blocked_child(
                        old.id,
                        child,
                        "Native work during retirement",
                        conversation_store=store,
                        runner_router=app.state.runner_router,
                        agent_store=app.state.agent_store,
                        app_state=app.state,
                    )
                    return httpx.Response(202, json={"queued": True})
                return await client.post(
                    f"/v1/sessions/{old.id}/events", json=body, headers=headers
                )

            admission_paused = asyncio.Event()
            admission_release = threading.Event()
            retrying = None
            if phase in {
                "native-retry-admission",
                "native-retry-owner-cancelled",
                "native-retry-borrower-refused",
            }:
                from omnigent.db.query_context import current_query_name

                loop = asyncio.get_running_loop()
                pauses = []

                def hold_admission(_conn: Any, _cursor: Any, _sql: str, *_args: Any) -> None:
                    if (
                        not pauses
                        and (current_query_name() or "").endswith(".append_conversation_items")
                        and pending_inputs.pending_id_for_stable_id(old.id, stable_id) is not None
                    ):
                        pauses.append(True)
                        loop.call_soon_threadsafe(admission_paused.set)
                        assert admission_release.wait(10)

                sa.event.listen(sa.Engine, "before_cursor_execute", hold_admission)
            sending = asyncio.create_task(send())
            try:
                if phase == "native-routing-cancelled":
                    # Cancelling an unsent turn must leave its ID available for a real retry.
                    await asyncio.wait_for(routing_paused.wait(), timeout=10)
                    assert store.get_item(old.id, stable_id) is None
                    sending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await sending
                    routing_release.set()
                    release.set()
                    retry = await send()
                    assert retry.status_code == 202, retry.text
                    assert len(seen) == 1
                    await persist_echo()
                    assert store.get_item(old.id, stable_id).response_id == "native-echo"
                    assert store.list_pending_inputs(old.id) == []
                    return
                if phase in {
                    "native-retry-admission",
                    "native-retry-owner-cancelled",
                    "native-retry-borrower-refused",
                }:
                    from tests._helpers.polling import poll_until_async

                    await asyncio.wait_for(admission_paused.wait(), timeout=10)
                    assert store.get_item(old.id, stable_id) is None
                    retrying = asyncio.create_task(send())
                    reached = asyncio.create_task(arrived.wait())
                    done, _ = await asyncio.wait(
                        (retrying, reached), timeout=10, return_when=asyncio.FIRST_COMPLETED
                    )
                    assert done
                    if phase == "native-retry-borrower-refused":
                        await asyncio.wait_for(arrived.wait(), timeout=10)
                        admission_release.set()
                        assert (await sending).status_code == 202
                        assert len(pending_inputs.snapshot_for(old.id)) == 1
                        release.set()
                        assert (await retrying).status_code == 502
                        assert len(seen) == 1
                        assert store.get_item(old.id, stable_id) is None
                        assert pending_inputs.snapshot_for(old.id) == []
                        unrelated = [
                            {"type": "input_text", "text": "Typed directly in the terminal"}
                        ]
                        await persist_echo(unrelated)
                        [echo] = [
                            item
                            for item in store.list_items(old.id).data
                            if item.response_id == "native-echo"
                        ]
                        assert echo.data.content == unrelated
                        assert attached.id not in echo.data.model_dump_json()
                        return
                    if phase == "native-retry-owner-cancelled":
                        await asyncio.wait_for(arrived.wait(), timeout=10)
                        sending.cancel()
                        admission_release.set()
                        with pytest.raises(asyncio.CancelledError):
                            await sending
                        assert len(seen) == 1
                        assert len(pending_inputs.snapshot_for(old.id)) == 1
                        assert store.get_item(old.id, stable_id).status == "incomplete"
                        release.set()
                        assert (await retrying).status_code == 202
                        await persist_echo()
                        assert store.get_item(old.id, stable_id).response_id == "native-echo"
                        assert pending_inputs.snapshot_for(old.id) == []
                        return
                    admission_release.set()
                    await asyncio.wait_for(arrived.wait(), timeout=10)
                    await poll_until_async(lambda: sending.done() or retrying.done(), timeout_s=10)
                    loser = sending if sending.done() else retrying
                    assert (await loser).status_code == 202
                    # A losing request must preserve the winner's actual echo correlation.
                    assert len(pending_inputs.snapshot_for(old.id)) == 1
                    release.set()
                    assert sorted(
                        response.status_code
                        for response in await asyncio.gather(sending, retrying)
                    ) == [202, 202]
                    assert len(seen) == 1
                    await persist_echo()
                    assert store.get_item(old.id, stable_id).response_id == "native-echo"
                    assert store.list_pending_inputs(old.id) == []
                    return
                reached = asyncio.create_task(arrived.wait())
                done, _ = await asyncio.wait(
                    (sending, reached), timeout=10, return_when=asyncio.FIRST_COMPLETED
                )
                if sending in done:
                    response = await sending
                    pytest.fail(
                        f"Native request ended before forwarding: {response.status_code} "
                        f"{response.text}"
                    )
                assert reached in done
                if phase == "native-writers-off":
                    assert store.list_pending_inputs(old.id) == []
                    release.set()
                    response = await sending
                    assert response.status_code == 202, response.text
                    assert store.list_pending_inputs(old.id) == []
                    assert len(seen) == 1
                    return
                [inflight] = store.list_pending_inputs(old.id)
                if phase in {"native-timer", "native-parent-wake"}:
                    assert inflight.status == "incomplete"
                    release.set()
                    assert (await sending).status_code == 202
                    assert len(seen) == 1
                    assert "Native work during retirement" in str(seen[0])
                    return
                assert inflight.id == stable_id and inflight.status == "incomplete"
                if phase == "native-duplicate-ack":
                    # A duplicate runner ACK must retire the retry's unexecuted admission.
                    release.set()
                    assert (await sending).status_code == 202
                    await persist_echo()
                    assert store.get_item(old.id, stable_id) is None
                    assert pending_inputs.snapshot_for(old.id) == []
                    retry = await send()
                    assert retry.status_code == 202, retry.text
                    assert len(seen) == 2
                    assert seen[0]["delivery_attempt_id"] != seen[1]["delivery_attempt_id"]
                    assert pending_inputs.snapshot_for(old.id) == []
                    assert store.get_item(old.id, stable_id) is None
                    assert store.list_pending_inputs(old.id) == []
                    echoes = [
                        item
                        for item in store.list_items(old.id).data
                        if item.response_id == "native-echo"
                    ]
                    assert len(echoes) == 1
                    return
                if phase in {"native-confirmed-retry", "native-confirmed-stale-memory"}:
                    # A lost acknowledgement after confirmation must not run the prompt twice.
                    release.set()
                    assert (await sending).status_code == 202
                    await persist_echo()
                    if phase == "native-confirmed-stale-memory":
                        # Another replica can save the echo while this process retains its bubble.
                        pending_inputs.record(
                            old.id, body["data"]["content"], created_by=ALICE, stable_id=stable_id
                        )
                        assert len(pending_inputs.snapshot_for(old.id)) == 1
                    retry = await send()
                    assert retry.status_code == 202, retry.text
                    assert len(seen) == 1
                    assert store.list_pending_inputs(old.id) == []
                    assert pending_inputs.snapshot_for(old.id) == []
                    different = {
                        **body,
                        "data": {
                            **body["data"],
                            "content": [{"type": "input_text", "text": "Different request"}],
                        },
                    }
                    refused = await client.post(
                        f"/v1/sessions/{old.id}/events", json=different, headers=headers
                    )
                    assert refused.status_code == 409
                    from starlette.datastructures import Headers

                    with pytest.raises(OmnigentError):
                        await app.state.session_inputs.enqueue(
                            old.id,
                            SessionEventInput.model_validate(body),
                            user_id=BOB,
                            headers=Headers(headers),
                            first=False,
                            submitted=True,
                        )
                    assert len(seen) == 1
                    return
                if phase == "native-attributed":
                    assert inflight.created_by == ALICE
                    return
                if phase in {
                    "native-worker-recovery",
                    "native-worker-cancelled",
                    "native-runner-recovery",
                    "native-runner-cancelled",
                    "native-settle-error",
                    "native-deadline-error",
                    "native-discard-error",
                    "native-legacy-watch",
                    "native-expired-bubble",
                    "native-cancelled-5xx",
                    "native-retry-inflight",
                    "native-retry-restart",
                }:
                    from types import SimpleNamespace

                    from tests._helpers.polling import poll_until_async

                    inputs = app.state.session_inputs
                    if phase in {"native-retry-inflight", "native-retry-restart"}:
                        if phase == "native-retry-restart":
                            from omnigent.server.startup_inputs import ManagedStartupInputs

                            await inputs.shutdown()
                            pending_inputs.reset_for_tests()
                            inputs = ManagedStartupInputs(store, app.state.host_registry)
                            app.state.session_inputs = inputs
                            assert pending_inputs.snapshot_for(old.id) == []
                        retry = await client.post(
                            f"/v1/sessions/{old.id}/events", json=body, headers=headers
                        )
                        assert retry.status_code == 202, retry.text
                        assert retry.json()["pending_id"]
                        assert len(seen) == 1
                        assert store.get_item(old.id, stable_id).position == inflight.position
                        changed = {
                            **body,
                            "data": {
                                **body["data"],
                                "content": [{"type": "input_text", "text": "Changed retry"}],
                            },
                        }
                        refused = await client.post(
                            f"/v1/sessions/{old.id}/events", json=changed, headers=headers
                        )
                        assert refused.status_code == 409, refused.text
                        from starlette.datastructures import Headers

                        with pytest.raises(OmnigentError):
                            await inputs.enqueue(
                                old.id,
                                SessionEventInput.model_validate(body),
                                user_id=BOB,
                                headers=Headers(headers),
                                first=False,
                                submitted=True,
                            )
                        assert len(seen) == 1
                        release.set()
                        original = await sending
                        assert original.status_code == 202, original.text
                        assert original.json()["pending_id"] == retry.json()["pending_id"]
                        await persist_echo()
                        assert store.list_pending_inputs(old.id) == []
                        return
                    if phase == "native-cancelled-5xx":
                        store.set_labels(old.id, {"omnigent.startup": "cancelled"})
                        release.set()
                        assert (await sending).status_code == 502
                        failed = store.get_item(old.id, stable_id)
                        assert failed is not None and failed.data.code == "input_unconfirmed"
                        return
                    if phase == "native-deadline-error":
                        from omnigent.db.query_context import current_query_name

                        await inputs.shutdown()
                        monkeypatch.setattr(
                            "omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0.01
                        )
                        faults = []

                        def fail_deadline_once(*_args: Any) -> None:
                            if not faults and (current_query_name() or "").endswith(
                                ".replace_native_input_with_error"
                            ):
                                faults.append(True)
                                raise RuntimeError("Transient deadline storage failure")

                        sa.event.listen(sa.Engine, "before_cursor_execute", fail_deadline_once)
                        try:
                            inputs._watch_receipt(
                                old.id,
                                stable_id,
                                native_admission=True,
                                admission_position=inflight.position,
                            )
                            await poll_until_async(
                                lambda: store.get_item(old.id, stable_id).type == "error",
                                timeout_s=5,
                            )
                            assert faults
                        finally:
                            sa.event.remove(sa.Engine, "before_cursor_execute", fail_deadline_once)
                        return
                    # A database fault during settle must leave a live generation-bound deadline.
                    if phase in {"native-settle-error", "native-discard-error"}:
                        from omnigent.db.query_context import current_query_name

                        def fail_replace(*_args: Any) -> None:
                            if (current_query_name() or "").endswith(
                                ".discard_native_admission"
                                if phase == "native-discard-error"
                                else ".replace_native_input_with_error"
                            ):
                                raise RuntimeError("Injected settlement storage failure")

                        sa.event.listen(sa.Engine, "before_cursor_execute", fail_replace)
                        try:
                            with pytest.raises(RuntimeError, match="Injected settlement"):
                                await inputs.fail_native_admission(
                                    old.id,
                                    stable_id,
                                    expected_position=inflight.position,
                                    definitely_not_sent=phase == "native-discard-error",
                                )
                        finally:
                            sa.event.remove(sa.Engine, "before_cursor_execute", fail_replace)
                        assert (
                            current_workspace_id(),
                            old.id,
                            stable_id,
                            inflight.position,
                        ) in inputs._receipt_watches
                        return
                    await inputs.shutdown()
                    if phase in {"native-runner-recovery", "native-runner-cancelled"}:
                        if phase == "native-runner-cancelled":
                            store.set_labels(old.id, {"omnigent.startup": "cancelled"})
                        monkeypatch.setattr(
                            "omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0.02
                        )
                        assert await inputs.deliver_pending(app, old.id)
                        await poll_until_async(
                            lambda: store.get_item(old.id, stable_id).type == "error", timeout_s=5
                        )
                        assert store.get_item(old.id, stable_id).data.code == "input_unconfirmed"
                        assert store.list_pending_inputs(old.id) == []
                        return
                    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0.15)
                    if phase == "native-legacy-watch":
                        inputs._watch_receipt(old.id, stable_id)
                        await asyncio.gather(*list(inputs._receipt_watches.values()))
                        assert store.get_item(old.id, stable_id).status == "incomplete"
                        legacy_failed = store.append(
                            old.id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id=inflight.response_id,
                                    status="failed",
                                    data=inflight.data,
                                )
                            ],
                        )[0]
                        assert not await inputs.retry(old.id)
                        assert store.get_item(old.id, legacy_failed.id).status == "failed"
                        return
                    if phase == "native-worker-cancelled":
                        await inputs.cancel(old.id)
                    elif phase == "native-expired-bubble":
                        await persist_echo()
                        # Recreate the obsolete bubble before arming its recovered deadline,
                        # so receipt setup cannot outlive the short test timeout.
                        pending_inputs.record(old.id, body["data"]["content"], stable_id=stable_id)
                        inputs._watch_receipt(
                            old.id,
                            stable_id,
                            native_admission=True,
                            admission_position=inflight.position,
                        )
                    else:
                        await inputs._recover_session(
                            app, old.id, SimpleNamespace(host_id=old.host_id)
                        )
                    if phase == "native-expired-bubble":
                        await poll_until_async(lambda: not inputs._receipt_watches, timeout_s=5)
                        assert pending_inputs.snapshot_for(old.id) == []
                        return
                    restored = list(inputs._receipt_watches.values())
                    assert restored
                    # A real stale watch survives another replica's refusal and new admission.
                    store.discard_native_admission(
                        old.id, stable_id, expected_position=inflight.position
                    )
                    from starlette.datastructures import Headers

                    fresh = await inputs.enqueue(
                        old.id,
                        SessionEventInput.model_validate(body),
                        user_id=ALICE,
                        headers=Headers(),
                        first=False,
                        submitted=True,
                    )
                    for key, watch in list(inputs._receipt_watches.items()):
                        if len(key) == 4 and key[3] == fresh.position:
                            watch.cancel()
                            await asyncio.gather(watch, return_exceptions=True)
                    await asyncio.gather(*restored)
                    assert store.get_item(old.id, stable_id).status == "incomplete"
                    # Worker restoration must expire the new row into a non-executable receipt.
                    monkeypatch.setattr("omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0.01)
                    await inputs._recover_session(
                        app, old.id, SimpleNamespace(host_id=old.host_id)
                    )
                    await poll_until_async(
                        lambda: store.get_item(old.id, stable_id).type == "error", timeout_s=5
                    )
                    assert store.list_pending_inputs(old.id) == []
                    return
                if rolling is not None:
                    state = json.loads(store.get_labels(old.id, (RESERVATION,))[RESERVATION])
                    boundary = store.transcript_boundary_after_item(old.id, inflight.id)
                    assert boundary is not None and boundary > state["position"]
                    binding_release.set()
                    assert not await rolling
                if phase == "native-incomplete":
                    assert not await rollover.check(old.id, ALICE)
                    assert RESERVATION not in store.get_labels(old.id, (RESERVATION,))
                    assert (
                        factory.identities.get_identity(
                            project_id, LEAD_IDENTITY_UUID
                        ).active_session_id
                        == old.id
                    )
                    return
                if phase in {"native-before-snapshot", "native-busy-before-snapshot"}:
                    if phase == "native-busy-before-snapshot":
                        # T1 completes after X is admitted, but before X's echo arrives.
                        store.set_session_live_status(old.id, "running")
                        [previous_answer] = store.append(
                            old.id,
                            [
                                NewConversationItem(
                                    type="message",
                                    response_id="previous-turn-answer",
                                    data=MessageData(
                                        role="assistant",
                                        agent="claude",
                                        content=[
                                            {
                                                "type": "output_text",
                                                "text": "Previous turn completed",
                                            }
                                        ],
                                    ),
                                )
                            ],
                        )
                    release.set()
                    response = await sending
                    assert response.status_code == 202, response.text
                    await persist_echo()
                    if phase == "native-busy-before-snapshot":
                        assert (
                            store.get_item(old.id, stable_id).position > previous_answer.position
                        )
                    # Native live status can lag an echo; unanswered work still owns the Lead.
                    store.set_session_live_status(old.id, "idle")
                    assert not await rollover.check(old.id, ALICE)
                    assert RESERVATION not in store.get_labels(old.id, (RESERVATION,))
                    assert (
                        factory.identities.get_identity(
                            project_id, LEAD_IDENTITY_UUID
                        ).active_session_id
                        == old.id
                    )
                    store.append(
                        old.id,
                        [
                            NewConversationItem(
                                type="message",
                                response_id="answered-native-work",
                                data=MessageData(
                                    role="assistant",
                                    agent="claude",
                                    content=[
                                        {"type": "output_text", "text": "Native work completed"}
                                    ],
                                ),
                            )
                        ],
                    )
                if phase in {
                    "native-dead-sender",
                    "native-forward-failed",
                    "native-ambiguous",
                    "native-server-error",
                }:
                    release.set()
                    response = await sending
                    assert response.status_code == (
                        202 if phase == "native-dead-sender" else 502
                    ), response.text
                    if phase == "native-forward-failed":
                        assert store.get_item(old.id, stable_id) is None
                        retry = await client.post(
                            f"/v1/sessions/{old.id}/events", json=body, headers=headers
                        )
                        assert retry.status_code == 202, retry.text
                        assert len(seen) == 2
                        assert store.get_item(old.id, stable_id).status == "incomplete"
                        await persist_echo()
                    elif phase in {"native-ambiguous", "native-server-error"}:
                        failed = store.get_item(old.id, stable_id)
                        assert failed is not None
                        assert failed.type == "error" and failed.data.code == "input_unconfirmed"
                        assert "Native work during retirement" in failed.data.model_dump_json()
                        assert failed.created_by == ALICE
                        assert "startup_options" not in failed.data.model_dump_json()
                        assert store.list_pending_inputs(old.id) == []
                        assert not await app.state.session_inputs.retry(old.id)
                        retry = await client.post(
                            f"/v1/sessions/{old.id}/events", json=body, headers=headers
                        )
                        assert retry.status_code == 409, retry.text
                        assert len(seen) == 1
                    else:
                        # A new process must recover a dead sender's receipt deadline.
                        from tests._helpers.polling import poll_until_async

                        await app.state.session_inputs.shutdown()
                        pending_inputs.reset_for_tests()
                        replica = client_for(features)._transport.app
                        rollover = LeadRollover(
                            app,
                            replica.state.session_inputs,
                            writes_enabled=app.state.factory_rollover.writes_enabled,
                        )
                        monkeypatch.setattr(
                            "omnigent.server.startup_inputs._RECEIPT_TIMEOUT_S", 0.02
                        )
                    store.set_session_live_status(old.id, "idle")
                    assert not await rollover.check(old.id, ALICE)
                    active = factory.identities.get_identity(
                        project_id, LEAD_IDENTITY_UUID
                    ).active_session_id
                    app.state.host_sharded = True
                    runner_id = f"runner-{uuid.uuid4().hex}"
                    store.set_runner_id(active, runner_id)
                    store.touch_runner_liveness([runner_id], now_epoch())
                    if phase == "native-dead-sender":
                        from types import SimpleNamespace

                        await replica.state.session_inputs._recover_session(
                            app,
                            old.id,
                            SimpleNamespace(host_id=store.get_conversation(old.id).host_id),
                        )
                        await poll_until_async(
                            lambda: store.get_item(old.id, stable_id).type == "error", timeout_s=5
                        )
                    assert await rollover.check(old.id, ALICE)
                    queued = store.list_pending_inputs(active)
                    assert len(seen) == (2 if phase == "native-forward-failed" else 1)
                    if phase == "native-ambiguous":
                        assert (
                            sum(
                                "at least 0 failed or unconfirmed inputs. More may exist."
                                in str(item.data)
                                for item in queued
                            )
                            == 1
                        )
                    else:
                        assert sum(
                            "1 failed or unconfirmed inputs" in str(item.data) for item in queued
                        ) == (0 if phase == "native-forward-failed" else 1)
                    assert not any(
                        "Native work during retirement" in str(item.data) for item in queued
                    )
                    if phase == "native-forward-failed":
                        assert any(
                            "1 message reached the old Lead" in str(item.data) for item in queued
                        )
                    if phase == "native-dead-sender":
                        await replica.state.session_inputs.shutdown()
                    return
                assert not await rollover.check(old.id, ALICE)
                active = factory.identities.get_identity(
                    project_id, LEAD_IDENTITY_UUID
                ).active_session_id
                app.state.host_sharded = True
                runner_id = f"runner-{uuid.uuid4().hex}"
                store.set_runner_id(active, runner_id)
                store.touch_runner_liveness([runner_id], now_epoch())
                finished = await rollover.check(old.id, ALICE)
                assert finished is (
                    phase in {"native-before-snapshot", "native-busy-before-snapshot"}
                )
                assert store.get_conversation(old.id).archived is (
                    phase in {"native-before-snapshot", "native-busy-before-snapshot"}
                )
                if phase not in {"native-before-snapshot", "native-busy-before-snapshot"}:
                    release.set()
                    response = await sending
                    assert response.status_code == 202, response.text
                    await persist_echo()
                assert await rollover.check(old.id, ALICE)
                assert store.get_conversation(old.id).archived
                assert len(seen) == 1
                assert store.list_pending_inputs(old.id) == []
                copies = [
                    item
                    for item in store.list_pending_inputs(active)
                    if "Native work during retirement" in str(item.data)
                ]
                assert copies == []
                if phase == "native-paused":
                    assert any(
                        "1 message reached the old Lead" in str(item.data)
                        for item in store.list_pending_inputs(active)
                    )
                queued_ids = [item.id for item in store.list_pending_inputs(active)]
                assert await rollover.check(old.id, ALICE)
                assert [item.id for item in store.list_pending_inputs(active)] == queued_ids
            finally:
                release.set()
                routing_release.set()
                admission_release.set()
                if retrying is not None:
                    await asyncio.gather(retrying, return_exceptions=True)
                if phase in {
                    "native-retry-admission",
                    "native-retry-owner-cancelled",
                    "native-retry-borrower-refused",
                }:
                    sa.event.remove(sa.Engine, "before_cursor_execute", hold_admission)
                binding_release.set()
                if rolling is not None:
                    await asyncio.gather(rolling, return_exceptions=True)
                    sa.event.remove(Session, "after_commit", hold_committed_binding)
                await asyncio.gather(sending, return_exceptions=True)
                stream_done.set()
                from omnigent.server.routes.sessions import _runner_relay_tasks

                if handle := _runner_relay_tasks.get(old.id):
                    handle.task.cancel()
                    await asyncio.gather(handle.task, return_exceptions=True)
                app.state.tunnel_registry.deregister(native_runner_id)
                app.state.runner_router._clients.pop(native_runner_id, None)
                await app.state.session_inputs.shutdown()
        return

    if phase in {"writers-off", "writers-paused"}:
        # A mainline writer pauses after its live-row read and resumes only after the check.
        from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

        read, resume = threading.Event(), threading.Event()
        ordinary_read = threading.Event()
        legacy = SqlAlchemyConversationStore(db_uri)
        if phase == "writers-paused":
            legacy.pending_input_closed = factory.pending_input_closed

        def paused_enqueue(ordinary: bool = False) -> Any:
            from omnigent.server.routes.sessions import _build_new_item
            from omnigent.server.schemas import SessionEventInput

            target_store = store if ordinary else legacy
            assert not target_store.get_conversation(old.id).archived
            (ordinary_read if ordinary else read).set()
            assert resume.wait(10)
            if ordinary:
                item = _build_new_item(
                    SessionEventInput.model_validate(_message("Paused ordinary SDK input")),
                    "ordinary-turn",
                    created_by=ALICE,
                )
                try:
                    return target_store.append(old.id, [item])[0]
                except OmnigentError as error:
                    return error
            try:
                return legacy.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=PENDING_INPUT_RESPONSE_ID,
                            status="in_progress",
                            data=MessageData(
                                role="user",
                                content=[{"type": "input_text", "text": "Paused input"}],
                            ),
                        )
                    ],
                )[0]
            except OmnigentError as error:
                return error

        pending_task = asyncio.create_task(asyncio.to_thread(paused_enqueue))
        ordinary_task = asyncio.create_task(asyncio.to_thread(paused_enqueue, True))
        try:
            assert await asyncio.to_thread(read.wait, 5)
            assert await asyncio.to_thread(ordinary_read.wait, 5)
            if phase == "writers-off":
                with recorded_statements(db_uri) as statements:
                    await rollover.check(old, ALICE)
                assert (
                    factory.identities.get_identity(
                        project_id, LEAD_IDENTITY_UUID
                    ).active_session_id
                    == old.id
                )
                assert statements == []
            else:
                assert not await rollover.check(old.id, ALICE)
                active = factory.identities.get_identity(
                    project_id, LEAD_IDENTITY_UUID
                ).active_session_id
                app.state.host_sharded = True
                runner_id = f"runner-{uuid.uuid4().hex}"
                store.set_runner_id(active, runner_id)
                store.touch_runner_liveness([runner_id], now_epoch())
                assert await rollover.check(old.id, ALICE)
                assert store.get_conversation(old.id).archived
        finally:
            resume.set()
            saved = await pending_task
            ordinary_saved = await ordinary_task
        if phase == "writers-paused":
            assert isinstance(ordinary_saved, OmnigentError)
            assert ordinary_saved.code == ErrorCode.CONFLICT
            assert not any(
                "Paused ordinary SDK input" in str(item.data)
                for item in store.list_items(old.id).data
            )
            assert isinstance(saved, OmnigentError) and saved.code == ErrorCode.CONFLICT
            assert legacy.list_pending_inputs(old.id) == []
            from omnigent.server.routes.sessions import _dispatch_skill_slash_command_to_runner
            from omnigent.server.schemas import SessionEventInput

            async def skill_runner(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200, json={"meta_text": "<skill>Do the requested work</skill>"}
                )

            async with httpx.AsyncClient(
                transport=httpx.MockTransport(skill_runner), base_url="http://runner"
            ) as remote:
                with pytest.raises(OmnigentError) as skill_error:
                    await _dispatch_skill_slash_command_to_runner(
                        old.id,
                        store.get_conversation(old.id),
                        SessionEventInput(
                            type="slash_command",
                            data={
                                "kind": "skill",
                                "name": "review",
                                "arguments": "the work",
                            },
                        ),
                        store,
                        remote,
                        agent=app.state.agent_store.get(PROJECT_AGENT_ID),
                        has_mcp_servers=False,
                        created_by=ALICE,
                    )
                assert skill_error.value.code == ErrorCode.CONFLICT
            assert not store.list_items(old.id, type="slash_command").data
        else:
            assert ordinary_saved.id in {item.id for item in store.list_items(old.id).data}
            assert legacy.list_pending_inputs(old.id) == [saved]
            assert not legacy.get_conversation(old.id).archived
        return

    if phase == "placement-joined":
        # A prior ready start must not win after its chosen placement becomes stale.
        from omnigent.planes.api import RoleSessionAuthority

        # Distinct host names avoid the host store's same-machine ID migration.
        app.state.host_store.upsert_on_connect(placement_host, "source-host", ALICE)
        other_host = _online_host(app, monkeypatch)
        await app.state.role_sessions.create(
            RoleSessionRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                identity_id=LEAD_IDENTITY_UUID,
                start_key=f"rollover:{LEAD_IDENTITY_UUID}:{old.id}",
                user_id=ALICE,
                authority=RoleSessionAuthority.capture(),
                title="Lead",
                fields={
                    "agent_id": PROJECT_AGENT_ID,
                    "host_id": other_host,
                    "workspace": "/work/p",
                },
            )
        )
    if phase.startswith("placement-"):
        # Preserve placement or keep the old binding; never repair the candidate in the test.
        await rollover.check(old.id, ALICE)
        active = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
        if phase in {"placement-missing", "placement-joined"}:
            assert active == old.id
            assert not store.get_conversation(old.id).archived
            if phase == "placement-missing":
                # A released reservation must not bypass compaction's threshold reset.
                from omnigent.entities.conversation import CompactionData

                released = store.get_conversation(old.id).labels[RESERVATION]
                assert json.loads(released)["at"] == 0
                [last] = store.list_items(old.id).data
                store.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="compaction",
                            response_id="compacted",
                            data=CompactionData(
                                summary="Initial work summarized",
                                last_item_id=last.id,
                                token_count=1,
                            ),
                        )
                    ],
                )
                reclaim_host = _online_host(app, monkeypatch)
                store.set_host_id(old.id, reclaim_host)
                await rollover.check(old.id, ALICE)
                assert (
                    factory.identities.get_identity(
                        project_id, LEAD_IDENTITY_UUID
                    ).active_session_id
                    == old.id
                )
                assert store.get_conversation(old.id).labels[RESERVATION] == released
                # Once the threshold is reached again, prior handled work is not late input.
                store.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="handled-before-reclaim",
                            data=MessageData(
                                role="user",
                                content=[
                                    {
                                        "type": "input_text",
                                        "text": "Already handled before reclaim",
                                    }
                                ],
                            ),
                            created_by=ALICE,
                        ),
                        NewConversationItem(
                            type="message",
                            response_id="answer-before-reclaim",
                            data=MessageData(
                                role="assistant",
                                agent="claude",
                                content=[
                                    {
                                        "type": "output_text",
                                        "text": "Request completed before reclaim",
                                    }
                                ],
                            ),
                        ),
                    ],
                )
                await rollover.check(old.id, ALICE)
                successor_id = factory.identities.get_identity(
                    project_id, LEAD_IDENTITY_UUID
                ).active_session_id
                assert successor_id != old.id
                app.state.host_registry.deregister(reclaim_host)
                app.state.host_sharded = True
                runner_id = f"runner-{uuid.uuid4().hex}"
                store.set_runner_id(successor_id, runner_id)
                store.touch_runner_liveness([runner_id], now_epoch())
                assert await rollover.check(old.id, ALICE)
                queued = store.list_pending_inputs(successor_id)
                assert len(queued) == 1
                assert "LEAD_HANDOFF" in str(queued[0].data)
                assert "Already handled before reclaim" not in str(queued[0].data)
        else:
            assert active != old.id
            assert store.get_conversation(active).host_id == placement_host
        return
    if phase in {"off", "background-off", "http", "disabled"}:
        if phase == "off":
            # Installing Factory's disabled hooks must not change append's SQL.
            from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

            baseline = SqlAlchemyConversationStore(db_uri)
            for response_id in (PENDING_INPUT_RESPONSE_ID, "ordinary"):
                item = NewConversationItem(
                    type="message",
                    response_id=response_id,
                    stable_id=uuid.uuid4().hex,
                    status="in_progress"
                    if response_id == PENDING_INPUT_RESPONSE_ID
                    else "completed",
                    data=MessageData(role="user", content=[{"type": "input_text", "text": "Off"}]),
                )
                with recorded_statements(db_uri) as expected:
                    baseline.append(old.id, [item])
                with recorded_statements(db_uri) as actual:
                    store.append(old.id, [item.model_copy(update={"stable_id": uuid.uuid4().hex})])
                assert actual == expected
        if phase in {"off", "background-off"}:
            # Real registration must not let capture read before the deployment gates.
            factory.start_beta_hooks()
            rollover.start(lambda: True)
            try:
                with recorded_statements(db_uri) as capture_statements:
                    captured = factory.capture_turn_end(
                        old.id,
                        ALICE,
                        store,
                        before_position=None,
                        last_item_id=None,
                        capture_current=True,
                    )
                    if captured is not None:
                        factory.stored_turn_end(captured, ALICE, "completed", store)
                assert capture_statements == []
            finally:
                await rollover.stop()
                factory.close()
        with recorded_statements(db_uri) as statements:
            assert await factory.before_role_delivery(old)
            assert await rollover.check(old.id, ALICE)
        if phase in {"off", "background-off"}:
            assert statements == []
        assert not [
            sql
            for sql in statements
            if sql.lstrip().lower().startswith(("insert", "update", "delete"))
        ]
        assert (
            factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
            == old.id
        )
        assert store.get_conversation(old.id).labels == old.labels
        return
    # A crash left the snapshot reservation behind; new input arrived before archival.
    if phase not in {"items", "ratio"}:
        store.set_labels(
            old.id, {RESERVATION: json.dumps({"at": 0, "position": 1, "token": "old"})}
        )
    if phase == "ratio":
        store.set_labels(
            old.id, {"omnigent.last_context_tokens": "500", "omnigent.last_context_window": "1000"}
        )
    if phase == "state-worker-recovery":
        import time

        from starlette.datastructures import Headers

        from omnigent.db.query_context import current_query_name
        from omnigent.factory.lead_rollover import DELIVERED_THROUGH
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs
        from omnigent.stores.conversation_store import rollover_file_id
        from tests._helpers.polling import poll_until_async
        from tests.runner.test_routing import _FakeWebSocket, _hello

        inputs = session_inputs(app)
        assert inputs is not None
        attached = factory.file_store.create("context.txt", 7, "text/plain", session_id=old.id)
        factory.artifact_store.put(attached.blob_key or attached.id, b"context")
        event = SessionEventInput.model_validate(_message("Recover this saved request"))
        event.data["content"].append({"type": "input_file", "file_id": attached.id})
        pending = await inputs.enqueue(
            old.id, event, user_id=ALICE, headers=Headers(), first=False
        )
        successor = store.create_conversation(
            project_id=project_id,
            agent_id=NATIVE_AGENT_ID,
            labels={
                PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
                PREDECESSOR: old.id,
                DELIVERED_THROUGH: "0",
                "omnigent.wrapper": CLAUDE_NATIVE_AGENT_NAME,
            },
        )
        permissions.grant(ALICE, successor.id, LEVEL_OWNER)
        assert factory.identities.set_active_session(
            project_id, LEAD_IDENTITY_UUID, successor.id, expected=old.id
        )
        # A crash after takeover and close left no recovery task behind.
        store.set_labels(
            old.id,
            {
                SUCCESSOR: successor.id,
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed": successor.id,
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt": "crashed-pass",
            },
        )
        recovered = LeadRollover(
            app, inputs, writes_enabled=app.state.factory_rollover.writes_enabled
        )
        app.state.factory_rollover = recovered
        recovered.register_delivery()
        assert not recovered._tasks

        # The grid's managed host is detached. Remove its binding so deliver_pending
        # starts the real runner-backed drain instead of waiting for that host.
        store.clear_host_binding(old.id)
        runner_id = token_bound_runner_id(f"runner-{uuid.uuid4().hex}")
        store.set_runner_id(old.id, runner_id)
        store.touch_runner_liveness([runner_id], now_epoch())
        app.state.host_sharded = True
        stream_done = asyncio.Event()
        sent: list[dict[str, Any]] = []

        class WorkerStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"session.heartbeat"}\n\n'
                await stream_done.wait()
                yield b"data: [DONE]\n\n"

        def runner(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/stream"):
                return httpx.Response(200, stream=WorkerStream())
            if request.url.path.endswith("/events"):
                sent.append(json.loads(request.content))
                return httpx.Response(202, json={"queued": True})
            return httpx.Response(200, json={})

        copied_id = rollover_file_id(successor.id, attached.id)
        copy_held, release_copy = threading.Event(), threading.Event()
        claim_transactions: list[Any] = []
        claim_times: list[float] = []
        claim_budget_exceeded = asyncio.Event()
        event_loop = asyncio.get_running_loop()

        def observe(
            conn: Any, _cursor: Any, sql: str, _parameters: Any, context: Any, _many: bool
        ) -> None:
            query = current_query_name() or ""
            values = [value for row in context.compiled_parameters or [] for value in row.values()]
            identifiers = {str(value).replace("-", "") for value in values}
            if (
                query.endswith(".transition_pending_input")
                and old.id in identifiers
                and not release_copy.is_set()
            ):
                transaction = conn.get_transaction()
                if transaction is not None and not any(
                    previous is transaction for previous in claim_transactions
                ):
                    claim_transactions.append(transaction)
                    claim_times.append(time.monotonic())
                    if len(claim_times) > 3:
                        event_loop.call_soon_threadsafe(claim_budget_exceeded.set)
            if (
                not copy_held.is_set()
                and query.endswith(".select_file_by_id")
                and sql.lstrip().upper().startswith("SELECT")
                and copied_id in identifiers
            ):
                # Only the finisher reads the destination copy. Pause before the SELECT
                # executes so a SQLite read lock cannot serialize the claim attempts.
                copy_held.set()
                assert release_copy.wait(10), "The test did not release the file-copy read"

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(runner), base_url="http://runner"
        ) as remote:
            app.state.tunnel_registry.register(
                runner_id,
                _FakeWebSocket(),
                _hello(harnesses=["claude-sdk", "claude-native"]),
                owner=ALICE,
            )
            app.state.runner_router._clients[runner_id] = remote
            sa.event.listen(sa.Engine, "before_cursor_execute", observe)
            try:
                assert await inputs.deliver_pending(app, old.id)
                await poll_until_async(copy_held.is_set, timeout_s=8)
                key = (current_workspace_id(), old.id)
                recovery_task = recovered._tasks[key]
                assert not recovery_task.done()
                # A second refusal must happen while copying is held; the old 0.25 s
                # loop would produce roughly eight attempts in this window.
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(claim_budget_exceeded.wait(), timeout=2.05)
                assert 2 <= len(claim_times) <= 3, claim_times
                assert recovered._tasks[key] is recovery_task
                assert store.get_item(old.id, pending.id).status == "in_progress"
                assert not store.get_conversation(old.id).archived
                assert not sent
                release_copy.set()
                await poll_until_async(
                    lambda: store.get_labels(successor.id, (FINISHED,)).get(FINISHED) == "1",
                    timeout_s=8,
                )
                assert store.get_conversation(old.id).archived
                assert store.list_pending_inputs(old.id) == []
                moved = store.get_item(successor.id, pending.id)
                assert moved is not None and moved.status == "in_progress"
                assert moved.data.startup_options == pending.data.startup_options
                assert moved.data.content[1]["file_id"] == copied_id
                copied = factory.file_store.get(copied_id, session_id=successor.id)
                assert copied is not None
                assert factory.artifact_store.get(copied.blob_key or copied.id) == b"context"
                assert not sent
            finally:
                release_copy.set()
                await recovered.stop()
                await inputs.shutdown()
                sa.event.remove(sa.Engine, "before_cursor_execute", observe)
                stream_done.set()
                from omnigent.server.routes.sessions import _runner_relay_tasks

                if handle := _runner_relay_tasks.get(old.id):
                    handle.task.cancel()
                    await asyncio.gather(handle.task, return_exceptions=True)
                app.state.tunnel_registry.deregister(runner_id)
                app.state.runner_router._clients.pop(runner_id, None)
        return
    if phase.startswith("state-"):
        # Finishing must recover from persisted state without another person's message.
        from fastapi import Request
        from sqlalchemy.orm import Session
        from starlette.datastructures import Headers

        from omnigent.db.query_context import current_query_name
        from omnigent.factory.lead_rollover import ROLLOVER_FINISH_DEADLINE_SECONDS
        from omnigent.native._native_supersession import clear_replacement_create_body
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs
        from omnigent.stores.conversation_store import (
            MAX_PENDING_INPUTS,
            PENDING_INPUT_RESPONSE_ID,
        )
        from tests._helpers.polling import poll_until_async

        successor = store.create_conversation(
            project_id=project_id,
            agent_id=NATIVE_AGENT_ID,
            host_id=old.host_id,
            workspace=old.workspace,
            labels={
                PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
                PREDECESSOR: old.id,
                "omnigent.wrapper": CLAUDE_NATIVE_AGENT_NAME,
            },
        )
        permissions.grant(ALICE, successor.id, LEVEL_OWNER)
        runner_id = f"runner-{uuid.uuid4().hex}"
        app.state.host_sharded = True
        store.set_runner_id(successor.id, runner_id)
        store.touch_runner_liveness([runner_id], now_epoch())
        inputs = session_inputs(app)
        pending = await inputs.enqueue(
            old.id,
            SessionEventInput.model_validate(_message("Accepted before finishing")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
        orphan = phase == "state-orphan-candidate"
        if not orphan:
            assert factory.identities.set_active_session(
                project_id, LEAD_IDENTITY_UUID, successor.id, expected=old.id
            )
        clock = [0.0]
        recovered = LeadRollover(
            app,
            inputs,
            writes_enabled=app.state.factory_rollover.writes_enabled,
            monotonic=lambda: clock[0],
        )
        app.state.factory_rollover = recovered
        predecessor_before = store.get_conversation(old.id)
        if phase == "state-owner-archive-during-rollback":
            store.set_labels(
                old.id,
                {
                    SUCCESSOR: successor.id,
                    PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed": successor.id,
                    PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt": "crashed-pass",
                },
            )
            store.set_labels(
                successor.id, {PROJECT_IDENTITY_ROLLOVER_PREFIX + "delivered_through": "0"}
            )
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            archived = []

            def archive_after_reopen(_session: Any) -> None:
                if not archived and (current_query_name() or "").endswith(
                    ".reopen_pending_inputs"
                ):
                    archived.append(True)
                    store.update_conversation(old.id, archived=True)

            sa.event.listen(Session, "after_commit", archive_after_reopen)
            try:
                assert not await recovered.check(old.id, ALICE)
                assert archived and store.get_conversation(old.id).archived
                assert store.get_item(old.id, pending.id) == pending
                assert not store.get_labels(successor.id, (FINISHED,)).get(FINISHED)
            finally:
                sa.event.remove(Session, "after_commit", archive_after_reopen)
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
            assert await recovered.check(old.id, ALICE)
            assert store.get_item(old.id, pending.id) is None
            assert store.get_item(successor.id, pending.id).data == pending.data
            assert store.get_labels(successor.id, (FINISHED,))[FINISHED] == "1"
            await recovered.stop()
            await inputs.shutdown()
            return
        if phase.startswith("state-abandoned-") or orphan:
            if not orphan:
                store.set_labels(
                    old.id,
                    {
                        SUCCESSOR: successor.id,
                        PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed": successor.id,
                        PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt": "crashed-pass",
                    },
                )
            if phase == "state-abandoned-deleted":
                assert await store.delete_conversation(successor.id)
            elif phase == "state-abandoned-identity":
                elsewhere = store.create_conversation(project_id=project_id)
                assert factory.identities.set_active_session(
                    project_id, LEAD_IDENTITY_UUID, elsewhere.id, expected=successor.id
                )
            elif phase == "state-abandoned-closed":
                store.set_labels(successor.id, {"omnigent.closed": "true"})
            else:
                await app.state.session_archive(
                    Request({"type": "http", "app": app, "headers": []}), ALICE, successor.id
                )
            if phase in {"state-abandoned-archived", "state-abandoned-closed"}:
                assert not await recovered.before_delivery(store.get_conversation(successor.id))
            else:
                assert await recovered._finish(
                    factory.project(project_id), store.get_conversation(old.id), successor.id
                )
            if orphan:
                assert store.get_conversation(old.id).archived is False
                assert store.get_conversation(old.id).labels == predecessor_before.labels
                assert store.get_item(old.id, pending.id) == pending
            else:
                assert store.get_conversation(old.id).archived
                assert store.get_item(old.id, pending.id) == pending
                if phase != "state-abandoned-deleted":
                    assert store.get_labels(successor.id, (FINISHED,))[FINISHED] == "abandoned"
                assert store.get_item(successor.id, pending.id) is None
            await recovered.stop()
            await inputs.shutdown()
            return
        if phase == "state-unknown-reservation":
            store.set_labels(old.id, {RESERVATION: "not valid JSON"})
            store.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="earlier-work",
                        data=MessageData(
                            role="assistant",
                            agent="claude",
                            content=[{"type": "output_text", "text": "Earlier work finished"}],
                        ),
                    )
                    for _ in range(4 * MAX_PENDING_INPUTS + 2)
                ],
            )
        if phase == "state-owner-archived-pending":
            store.set_labels(
                old.id,
                {
                    SUCCESSOR: successor.id,
                    PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed": successor.id,
                    PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt": "crashed-pass",
                },
            )
            await app.state.session_archive(
                Request({"type": "http", "app": app, "headers": []}), ALICE, old.id
            )
            assert store.get_item(old.id, pending.id) == pending
        expired = []

        def after_close(_session: Any) -> None:
            if (
                not expired
                and (current_query_name() or "").endswith(".transfer_pending_inputs")
                and store.get_labels(
                    old.id, (PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed",)
                ).get(PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed")
            ):
                expired.append(True)
                clock[0] = ROLLOVER_FINISH_DEADLINE_SECONDS + 1

        def after_archive(_session: Any) -> None:
            if (
                not expired
                and (current_query_name() or "").endswith(".update_conversation")
                and store.get_conversation(old.id, label_keys=()).archived
            ):
                expired.append(True)
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
                raise TimeoutError("Restart after predecessor archive")

        admitted_after_transfer = []

        def archive_with_new_input(_session: Any) -> None:
            if (
                not admitted_after_transfer
                and (current_query_name() or "").endswith(".transfer_pending_inputs")
                and store.get_item(successor.id, pending.id) is not None
            ):
                # A deployment with Factory off can admit despite retained closure labels.
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
                admitted_after_transfer.extend(
                    store.append(
                        old.id,
                        [
                            NewConversationItem(
                                type="message",
                                response_id=PENDING_INPUT_RESPONSE_ID,
                                status="in_progress",
                                data=MessageData(
                                    role="user",
                                    content=[
                                        {"type": "input_text", "text": "Accepted on rollback"}
                                    ],
                                ),
                                created_by=ALICE,
                            )
                        ],
                    )
                )
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
                store.update_conversation(old.id, archived=True)

        observer = (
            after_close
            if phase == "state-background-deadline"
            else archive_with_new_input
            if phase == "state-owner-archive-after-transfer"
            else after_archive
        )
        observed = phase in {
            "state-background-deadline",
            "state-retired-gate-off",
            "state-owner-archive-after-transfer",
        }
        if observed:
            sa.event.listen(Session, "after_commit", observer)
        try:
            if phase == "state-background-deadline":
                recovered.start(enabled=lambda: True)
                factory.turn_end(store.get_conversation(old.id), ALICE, "completed")
                await poll_until_async(
                    lambda: bool(store.get_labels(successor.id, (FINISHED,)).get(FINISHED)),
                    timeout_s=8,
                )
                assert expired
            else:
                if phase == "state-retired-gate-off":
                    await recovered.check(old.id, ALICE)
                    assert not store.get_labels(successor.id, (FINISHED,)).get(FINISHED)
                elif phase == "state-owner-archive-after-transfer":
                    assert not await recovered.check(old.id, ALICE)
                    [admitted] = admitted_after_transfer
                    assert store.get_item(old.id, admitted.id) == admitted
                    assert not store.get_labels(successor.id, (FINISHED,)).get(FINISHED)
                assert await recovered.check(old.id, ALICE)
            assert store.get_conversation(old.id).archived
            assert store.list_pending_inputs(old.id) == []
            assert store.get_item(successor.id, pending.id).data == pending.data
            assert store.get_labels(successor.id, (FINISHED,))[FINISHED] == "1"
            if admitted_after_transfer:
                assert store.get_item(successor.id, admitted_after_transfer[0].id) is not None
            if phase == "state-unknown-reservation":
                notices = str(store.list_pending_inputs(successor.id))
                assert "unconfirmed-input counts are unknown" in notices
                assert "at least 0" not in notices
            if phase == "state-retired-gate-off":
                assert expired and not recovered.writes_enabled()
            if phase == "state-background-deadline":
                snapshot = (
                    await client.get(f"/v1/sessions/{successor.id}", headers=HEADERS)
                ).json()
                cleared = await client.post(
                    "/v1/sessions",
                    json=clear_replacement_create_body(
                        snapshot,
                        agent_id=snapshot["agent_id"],
                        labels=dict(snapshot["labels"]),
                    ),
                    headers=HEADERS,
                )
                assert cleared.status_code == 201, cleared.text
        finally:
            if observed:
                sa.event.remove(Session, "after_commit", observer)
            await recovered.stop()
            await inputs.shutdown()
        return
    if phase == "finish-source-echo":
        # A native source-ID echo must not let interrupted completion execute takeover twice.
        from omnigent.server.routes.sessions import _persist_external_conversation_item
        from omnigent.server.schemas import SessionEventInput
        from tests._helpers.polling import poll_until_async
        from tests.runner.test_routing import _FakeWebSocket, _hello

        native_token = f"runner-{uuid.uuid4().hex}"
        native_runner_id = token_bound_runner_id(native_token)
        successor = store.create_conversation(
            project_id=project_id,
            agent_id=NATIVE_AGENT_ID,
            runner_id=native_runner_id,
            labels={
                PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
                PREDECESSOR: old.id,
                "omnigent.wrapper": CLAUDE_NATIVE_AGENT_NAME,
            },
        )
        permissions.grant(ALICE, successor.id, LEVEL_OWNER)
        assert factory.identities.set_active_session(
            project_id, LEAD_IDENTITY_UUID, successor.id, expected=old.id
        )
        store.touch_runner_liveness([native_runner_id], now_epoch())
        accepted: set[str] = set()
        executions: list[str] = []
        stream_done = asyncio.Event()

        class FinishStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b'data: {"type":"session.heartbeat"}\n\n'
                await stream_done.wait()
                yield b"data: [DONE]\n\n"

        async def finish_runner(request: httpx.Request) -> httpx.Response:
            if request.method == "GET" and request.url.path.endswith("/stream"):
                return httpx.Response(200, stream=FinishStream())
            if request.url.path.endswith("/events"):
                event = json.loads(request.content)
                if "active Lead" in str(event):
                    text = json.dumps(event["content"], sort_keys=True)
                    if text not in accepted:
                        accepted.add(text)
                        executions.append(text)
                        await _persist_external_conversation_item(
                            successor.id,
                            store.get_conversation(successor.id),
                            SessionEventInput(
                                type="external_conversation_item",
                                data={
                                    "item_type": "message",
                                    "response_id": "takeover-echo",
                                    "source_id": f"native-takeover:{len(executions)}",
                                    "item_data": {"role": "user", "content": event["content"]},
                                },
                            ),
                            store,
                            created_by=ALICE,
                        )
            return httpx.Response(200, json={})

        interrupted = []

        def interrupt_finished(
            _conn: Any, _cursor: Any, sql: str, _params: Any, context: Any, _many: bool
        ) -> None:
            if (
                sql.lstrip().upper().startswith(("INSERT", "UPDATE"))
                and "conversation_labels" in sql
                and any(FINISHED in row.values() for row in context.compiled_parameters or [])
            ):
                interrupted.append(True)
                raise RuntimeError("Interrupted rollover completion")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(finish_runner), base_url="http://runner"
        ) as remote:
            app.state.tunnel_registry.register(
                native_runner_id,
                _FakeWebSocket(),
                _hello(harnesses=["claude-sdk", "claude-native"]),
                owner=ALICE,
            )
            app.state.runner_router._clients[native_runner_id] = remote
            try:
                sa.event.listen(sa.Engine, "before_cursor_execute", interrupt_finished)
                try:
                    with pytest.raises(RuntimeError, match="Interrupted rollover completion"):
                        await rollover.check(old.id, ALICE)
                finally:
                    sa.event.remove(sa.Engine, "before_cursor_execute", interrupt_finished)
                await poll_until_async(
                    lambda: (
                        len(executions) == 1
                        and not store.list_pending_inputs(successor.id)
                        and not app.state.session_inputs._deliveries
                    ),
                    timeout_s=10,
                )
                assert interrupted
                assert FINISHED not in store.get_conversation(successor.id).labels
                takeover_id = uuid.uuid5(
                    uuid.NAMESPACE_URL, f"lead-rollover:{old.id}:take-over"
                ).hex
                assert store.get_item(successor.id, takeover_id) is None
                labels = store.get_conversation(successor.id).labels
                assert labels.get(PROJECT_IDENTITY_ROLLOVER_PREFIX + "delivered_through") == "0"
                accepted.clear()
                assert await rollover.check(old.id, ALICE)
                await poll_until_async(
                    lambda: (
                        not app.state.session_inputs._deliveries
                        and not store.list_pending_inputs(successor.id)
                    ),
                    timeout_s=10,
                )
                assert len(executions) == 1
                labels = store.get_conversation(successor.id).labels
                assert labels[FINISHED] == "1"
                assert not labels.get(PROJECT_IDENTITY_ROLLOVER_PREFIX + "delivered_through")
                assert await rollover.check(old.id, ALICE)
                assert len(executions) == 1
            finally:
                await app.state.session_inputs.shutdown()
                stream_done.set()
                from omnigent.server.routes.sessions import _runner_relay_tasks

                if handle := _runner_relay_tasks.get(successor.id):
                    handle.task.cancel()
                    await asyncio.gather(handle.task, return_exceptions=True)
                app.state.tunnel_registry.deregister(native_runner_id)
                app.state.runner_router._clients.pop(native_runner_id, None)
        return
    late_input = NewConversationItem(
        type="message",
        response_id="late",
        data=MessageData(
            role="user", content=[{"type": "input_text", "text": "Preserve this late request"}]
        ),
        created_by=ALICE,
    )
    # Fresh triggers already include this handled message in their snapshot.
    if phase in {"items", "ratio"}:
        store.append(
            old.id,
            [
                late_input,
                NewConversationItem(
                    type="message",
                    response_id="answer-before-snapshot",
                    data=MessageData(
                        role="assistant",
                        agent="claude",
                        content=[
                            {
                                "type": "output_text",
                                "text": "Request completed before the snapshot",
                            }
                        ],
                    ),
                ),
            ],
        )
    pending = None
    if phase in {
        "pending",
        "retried-before-transfer",
        "submitted",
        "submitted-gate-off",
        "submitted-project-off",
        "archive-gate-pulse",
        "archive-replica-reopen",
        "archive-running",
        "archive-foreign-attempt",
        "archive-stale-attempt",
        "unconfirmed-timeout",
        "attachment",
        "attachment-reopened",
        "attachment-retried",
        "finish-writers-off",
        "resume-writers-on",
        "archive-flag",
    }:
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        event = SessionEventInput.model_validate(_message("Durably accepted request"))
        if phase in {
            "attachment",
            "attachment-reopened",
            "attachment-retried",
            "archive-replica-reopen",
        }:
            attached = factory.file_store.create("context.txt", 7, "text/plain", session_id=old.id)
            factory.artifact_store.put(attached.blob_key or attached.id, b"context")
            event.data["content"].append({"type": "input_file", "file_id": attached.id})
        pending = await session_inputs(app).enqueue(
            old.id,
            event,
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
        if phase in {"submitted", "submitted-gate-off", "submitted-project-off"}:
            waiting = await session_inputs(app).enqueue(
                old.id,
                SessionEventInput.model_validate(_message("Wait behind the receipt")),
                user_id=ALICE,
                headers=Headers(),
                first=False,
            )
        if phase in {
            "submitted",
            "submitted-gate-off",
            "submitted-project-off",
            "unconfirmed-timeout",
        }:
            assert store.transition_pending_input(
                old.id, pending.id, expected="in_progress", status="incomplete"
            )
    if phase in {
        "swapped",
        "submitted",
        "submitted-gate-off",
        "submitted-project-off",
        "unconfirmed-timeout",
        "next-touch",
        "next-touch-http",
        "next-touch-routed",
        "finish-writers-off",
        "resume-writers-on",
        "archive-deadline",
        "archive-flag",
        "deleted-predecessor",
        "retried-before-transfer",
    }:
        candidate = await app.state.role_sessions.create(
            RoleSessionRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                identity_id=LEAD_IDENTITY_UUID,
                start_key=f"rollover:{LEAD_IDENTITY_UUID}:{old.id}",
                user_id=ALICE,
                title="Lead",
                fields={
                    "agent_id": NATIVE_AGENT_ID
                    if phase == "submitted-project-off"
                    else PROJECT_AGENT_ID
                },
            )
        )
        store.set_labels(candidate.session_id, {PREDECESSOR: old.id})
        assert factory.identities.set_active_session(
            project_id, LEAD_IDENTITY_UUID, candidate.session_id, expected=old.id
        )
    if phase == "two-replicas":
        await asyncio.gather(
            rollover.check(old.id, ALICE),
            LeadRollover(
                app,
                app.state.session_inputs,
                writes_enabled=app.state.factory_rollover.writes_enabled,
            ).check(old.id, ALICE),
        )
    elif phase not in {
        "next-touch",
        "next-touch-http",
        "next-touch-routed",
        "finish-writers-off",
        "resume-writers-on",
        "archive-deadline",
        "archive-flag",
        "deleted-predecessor",
        "retried-before-transfer",
    }:
        if phase == "items":
            # Unrelated labels must not turn a lifecycle snapshot into an unbounded read.
            store.set_labels(old.id, {f"extra-{index}": "unrelated" for index in range(32)})
            labels_read = []

            def record_labels(
                _conn: Any,
                _cursor: Any,
                sql: str,
                _parameters: Any,
                context: Any,
                _executemany: bool,
            ) -> None:
                normalized = sql.replace('"', "").replace("`", "")
                # Compiled parameters precede driver wrappers such as psycopg.Binary.
                bound = context.compiled_parameters
                if (
                    normalized.startswith("SELECT")
                    and "FROM conversation_labels" in normalized
                    and any(old.id in row.values() for row in bound)
                ):
                    labels_read.append(normalized)

            sa.event.listen(sa.Engine, "before_cursor_execute", record_labels)
            try:
                assert not await rollover.check(old.id, ALICE)
            finally:
                sa.event.remove(sa.Engine, "before_cursor_execute", record_labels)
            assert labels_read
            assert "conversation_labels.key IN (" in labels_read[0]
        else:
            assert not await rollover.check(old.id, ALICE)  # No runner can receive a turn yet.
    active = factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID).active_session_id
    assert active != old.id
    # These messages arrive after the swap; a reclaimed trigger now takes a fresh snapshot.
    if phase not in {"items", "ratio"}:
        store.append(old.id, [late_input])
    if phase == "late-origin-not-replayed":
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        # A server-capped forward loses no less protection than a person's late input.
        forwarded = await session_inputs(app).enqueue(
            old.id,
            SessionEventInput.model_validate(_message("Private Slack request after snapshot")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
            factory_level_cap=2,
        )
        assert forwarded.data.startup_options.factory_level_cap == 2
        assert store.transition_pending_input(
            old.id, forwarded.id, expected="in_progress", status="incomplete"
        )
        store.append(
            old.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="confirmed-forward",
                    stable_id=forwarded.id,
                    replaces_pending_id=forwarded.id,
                    data=forwarded.data,
                    created_by=ALICE,
                )
            ],
        )
    if phase == "overflow":
        store.append(
            old.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="late",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": f"Late request {index}"}],
                    ),
                    created_by=ALICE,
                )
                for index in range(40)
            ],
        )
    if phase == "confirmed":
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        pending = await session_inputs(app).enqueue(
            old.id,
            SessionEventInput.model_validate(_message("Durably accepted request")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
        )
        assert store.transition_pending_input(
            old.id, pending.id, expected="in_progress", status="incomplete"
        )
        store.append(
            old.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="receipt",
                    stable_id=pending.id,
                    replaces_pending_id=pending.id,
                    data=pending.data,
                    created_by=ALICE,
                )
            ],
        )
    assert not store.get_conversation(old.id).archived
    # The predecessor link is deferred until the takeover has been durably accepted.
    assert store.get_conversation(old.id).labels.get(SUCCESSOR) is None
    assert store.get_conversation(active).labels[PREDECESSOR] == old.id
    assert store.list_items(active).data == []
    assert store.list_pending_inputs(active) == []
    # A remote session heartbeat makes the real durable turn queue available without a runner.
    app.state.host_sharded = True
    runner_id = f"runner-{uuid.uuid4().hex}"
    store.set_runner_id(active, runner_id)
    store.touch_runner_liveness([runner_id], now_epoch())
    recovered = LeadRollover(
        app, app.state.session_inputs, writes_enabled=app.state.factory_rollover.writes_enabled
    )

    async def finish_after_retry() -> None:
        from tests._helpers.polling import poll_until_async

        if not await recovered.check(old.id, ALICE):
            # A refused claim can have scheduled another pass that now owns the closure.
            await poll_until_async(
                lambda: bool(store.get_labels(active, (FINISHED,)).get(FINISHED)), timeout_s=8
            )

    clock = [0.0]
    if phase == "archive-deadline":
        recovered = LeadRollover(
            app,
            app.state.session_inputs,
            writes_enabled=app.state.factory_rollover.writes_enabled,
            monotonic=lambda: clock[0],
        )
        recovered.register_delivery()
    if phase in {"finish-writers-off", "resume-writers-on"}:
        # Closing activation after the CAS must still deliver the successor's handoff.
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    if phase == "next-touch-routed":
        # A real remote host and fresh service expose lost archive routing after a crash.
        from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
        from omnigent.planes.api import TurnDeliveryRequest
        from omnigent.planes.http_client import HttpTurnDelivery
        from tests.server.integration.test_sessions_permissions import _register_online_host

        takeover_id = uuid.uuid5(uuid.NAMESPACE_URL, f"lead-rollover:{old.id}:take-over").hex
        assert await app.state.turn_delivery.deliver(
            active,
            TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                stable_id=takeover_id,
                user_id=ALICE,
                text="Previously accepted takeover",
                automatic="lead_rollover",
            ),
        )
        assert not store.get_conversation(old.id).archived
        store.set_runner_id(old.id, f"runner-{uuid.uuid4().hex}")
        app.state.host_registry.deregister(placement_host)
        other = client_for(features)._transport.app
        other.state.host_sharded = True
        _register_online_host(other, placement_host, ALICE)
        monkeypatch.setattr("omnigent.server.routes._host_launch._host_sharded", True)
        recovered.register_delivery()
        replicas = [
            create_session_plane_app(replica, auth=SharedTokenAuth("rollover-touch-token"))
            for replica in (app, other)
        ]
        routed: list[str | None] = []
        notification_id = uuid.uuid4().hex

        class RoutedPlane(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
                routed.append(key)
                replica = replicas[1] if key == placement_host else replicas[0]
                response = await httpx.ASGITransport(
                    app=replica, raise_app_exceptions=False
                ).handle_async_request(request)
                if len(routed) == 1:
                    assert not store.get_conversation(old.id).archived
                    assert store.get_item(active, notification_id) is None
                    assert response.status_code == 400
                    assert json.loads(await response.aread())["code"] == ErrorCode.WRONG_REPLICA
                return response

        async with HttpTurnDelivery(
            token="rollover-touch-token", transport=RoutedPlane()
        ) as delivery:
            request = TurnDeliveryRequest(
                workspace_id=current_workspace_id(),
                project_id=project_id,
                stable_id=notification_id,
                user_id=ALICE,
                text="A ticket needs attention",
                automatic="ticket_update",
            )
            assert await delivery.deliver(active, request)
            assert routed == [None, placement_host]
            assert await delivery.deliver(active, request)
        assert store.get_conversation(old.id).archived
        assert store.get_conversation(active).labels[FINISHED] == "1"
        queued = store.list_pending_inputs(active)
        assert sum(item.id == takeover_id for item in queued) == 1
        assert sum(item.id == notification_id for item in queued) == 1
        return
    if phase == "next-touch-http":
        from omnigent.planes.http_client import HttpTurnDelivery

        internal = create_session_plane_app(app, auth=SharedTokenAuth("rollover-touch-token"))
        app.state.turn_delivery = HttpTurnDelivery(
            token="rollover-touch-token", transport=httpx.ASGITransport(app=internal)
        )
    if phase == "retried-before-transfer":
        from omnigent.db.db_models import SqlConversationItem

        retry = SessionEventInput.model_validate(_message("Durably accepted request"))
        retry.data["stable_id"] = pending.id
        await session_inputs(app).enqueue(
            active, retry, user_id=ALICE, headers=Headers(), first=False
        )
        # A retry accepted a second later has the same stable id but a different partition key.
        with store._conv_engine.begin() as connection:
            connection.execute(
                sa.update(SqlConversationItem)
                .where(
                    SqlConversationItem.workspace_id == current_workspace_id(),
                    SqlConversationItem.conversation_id == active,
                    SqlConversationItem.id == pending.id,
                )
                .values(created_at=pending.created_at + 1)
            )
    if phase == "deleted-predecessor":
        assert await store.delete_conversation(old.id)
    if phase in {
        "submitted",
        "submitted-gate-off",
        "submitted-project-off",
        "unconfirmed-timeout",
    }:
        if phase == "unconfirmed-timeout":
            from omnigent.server import startup_inputs

            monkeypatch.setattr(startup_inputs, "_RECEIPT_TIMEOUT_S", 1.0)
        assert not await recovered.check(old.id, ALICE)
        assert not store.get_conversation(old.id).archived
        assert store.get_item(old.id, pending.id).status == "incomplete"
        if phase == "submitted-project-off":
            # Opting out must finish a committed swap, preserving claims and continuation.
            from omnigent.native._native_supersession import clear_replacement_create_body
            from omnigent.server.startup_inputs import StartupInputContext

            factory.settings.update(
                project_id,
                actor_user_id=ALICE,
                changes={"orchestrator_rollover": {"enabled": False}},
            )
            try:
                assert store.get_conversation(old.id).labels.get(
                    PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed"
                )
                blocked = [
                    await recovered.check(old.id, ALICE),
                    await factory.before_role_delivery(store.get_conversation(active)),
                ]
                assert blocked == [False, False]

                async def clear() -> httpx.Response:
                    snapshot_response = await client.get(f"/v1/sessions/{active}", headers=HEADERS)
                    assert snapshot_response.status_code == 200, snapshot_response.text
                    snapshot = snapshot_response.json()
                    return await client.post(
                        "/v1/sessions",
                        json=clear_replacement_create_body(
                            snapshot,
                            agent_id=snapshot["agent_id"],
                            labels=dict(snapshot["labels"]),
                        ),
                        headers=HEADERS,
                    )

                refused = await clear()
                assert refused.status_code == 409, refused.text
                assert not store.transition_pending_input(
                    old.id, waiting.id, expected="in_progress", status="incomplete"
                )
                store.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="receipt",
                            stable_id=pending.id,
                            replaces_pending_id=pending.id,
                            data=pending.data,
                            created_by=ALICE,
                        )
                    ],
                )
                await finish_after_retry()
                assert store.get_conversation(old.id).archived
                assert store.list_pending_inputs(old.id) == []
                assert store.get_conversation(active).labels[FINISHED] == "1"
                claim = StartupInputContext(app, Headers(), ALICE, waiting.id)
                assert await claim.claim(store, active)
                assert store.get_item(active, waiting.id).status == "incomplete"
                store.append(
                    active,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="claimed",
                            stable_id=waiting.id,
                            replaces_pending_id=waiting.id,
                            data=waiting.data,
                            created_by=ALICE,
                        )
                    ],
                )
                cleared = await clear()
                assert cleared.status_code == 201, cleared.text
                assert (
                    factory.identities.get_identity(
                        project_id, LEAD_IDENTITY_UUID
                    ).active_session_id
                    == cleared.json()["id"]
                )
            finally:
                await session_inputs(app).shutdown()
            return
        if phase == "submitted-gate-off":
            # A gate flip during a receipt wait must reopen admission without clearing recovery.
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            assert await recovered.check(old.id, ALICE)
            assert not store.get_conversation(old.id).archived
            assert not store.get_conversation(old.id).labels.get(
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed"
            )
            assert store.transition_pending_input(
                old.id, waiting.id, expected="in_progress", status="incomplete"
            )
            later = await session_inputs(app).enqueue(
                old.id,
                SessionEventInput.model_validate(_message("Accepted during rollback")),
                user_id=ALICE,
                headers=Headers(),
                first=False,
            )
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
            assert not await recovered.check(old.id, ALICE)
            assert not store.transition_pending_input(
                old.id, later.id, expected="in_progress", status="incomplete"
            )
            for submitted in (pending, waiting):
                store.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id="receipt",
                            stable_id=submitted.id,
                            replaces_pending_id=submitted.id,
                            data=submitted.data,
                            created_by=ALICE,
                        )
                    ],
                )
            await finish_after_retry()
            assert store.get_conversation(old.id).archived
            assert store.list_pending_inputs(old.id) == []
            queued = store.list_pending_inputs(active)
            assert sum(item.id == later.id for item in queued) == 1
            assert await recovered.check(old.id, ALICE)
            assert store.list_pending_inputs(active) == queued
            # A crash after archive must not block successor delivery while the gate is off.
            store.delete_label(active, FINISHED)
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            assert await recovered.check(old.id, ALICE)
            assert await factory.before_role_delivery(store.get_conversation(active))
            await session_inputs(app).shutdown()
            return
        if phase == "submitted":
            # A closed transfer waiting on one receipt must fence the next claim too.
            assert not store.transition_pending_input(
                old.id, waiting.id, expected="in_progress", status="incomplete"
            )
        assert not any(
            "Durably accepted request" in str(item.data)
            for item in store.list_pending_inputs(active)
        )
        if phase == "unconfirmed-timeout":
            from tests._helpers.polling import poll_until_async

            await poll_until_async(
                lambda: store.get_item(old.id, pending.id).status == "failed", timeout_s=5
            )
        else:
            store.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="receipt",
                        stable_id=pending.id,
                        replaces_pending_id=pending.id,
                        data=pending.data,
                        created_by=ALICE,
                    )
                ],
            )
    if phase in {"attachment-reopened", "attachment-retried"}:
        # Reopening after the file-copy snapshot must retry before moving a new attachment.
        from sqlalchemy.orm import Session

        from omnigent.db.query_context import current_query_name
        from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

        replica = client_for("factory")._transport.app
        writer = replica.state.factory.conversation_store
        late_file = factory.file_store.create("late.txt", 4, "text/plain", session_id=old.id)
        factory.artifact_store.put(late_file.blob_key or late_file.id, b"late")
        admitted = []
        retried = None
        if phase == "attachment-retried":
            [retried] = writer.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="failed",
                        data=MessageData(
                            role="user",
                            content=[
                                {
                                    "type": "input_text",
                                    "text": "Retry after the file-copy snapshot",
                                },
                                {"type": "input_file", "file_id": late_file.id},
                            ],
                        ),
                        created_by=ALICE,
                    )
                ],
            )

        def reopen_during_file_copy(_session: Any) -> None:
            if admitted or not (current_query_name() or "").endswith(".insert_file"):
                return
            marker = store.get_labels(
                old.id, (PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt",)
            ).get(PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt")
            assert not replica.state.factory_rollover.writes_enabled()
            assert writer.reopen_pending_inputs(old.id, attempt_id=marker)
            if retried is not None:
                assert writer.transition_pending_input(
                    old.id, retried.id, expected="failed", status="in_progress"
                )
                admitted.append(retried)
                return
            admitted.extend(
                writer.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=PENDING_INPUT_RESPONSE_ID,
                            status="in_progress",
                            data=MessageData(
                                role="user",
                                content=[
                                    {"type": "input_text", "text": "New attachment during reopen"},
                                    {"type": "input_file", "file_id": late_file.id},
                                ],
                            ),
                            created_by=ALICE,
                        )
                    ],
                )
            )

        sa.event.listen(Session, "after_commit", reopen_during_file_copy)
        try:
            assert not await recovered.check(old.id, ALICE)
        finally:
            sa.event.remove(Session, "after_commit", reopen_during_file_copy)
        assert len(admitted) == 1
        assert not store.get_conversation(old.id).archived
        assert store.get_item(active, admitted[0].id) is None
        assert await recovered.check(old.id, ALICE)
        moved = store.get_item(active, admitted[0].id)
        copied_id = moved.data.content[1]["file_id"]
        assert copied_id != late_file.id
        copied = factory.file_store.get(copied_id, session_id=active)
        assert copied is not None
        assert factory.artifact_store.get(copied.blob_key) == b"late"
        assert store.get_conversation(old.id).archived
        return
    if phase in {
        "archive-gate-pulse",
        "archive-replica-reopen",
        "archive-running",
        "archive-foreign-attempt",
        "archive-stale-attempt",
        "archive-flag",
    }:
        # A transfer/commit boundary exposes replica skew, running inputs and stale attempts.
        from sqlalchemy.orm import Session

        from omnigent.db.query_context import current_query_name
        from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

        replica = (
            client_for("factory")._transport.app if phase == "archive-replica-reopen" else None
        )
        writer = replica.state.factory.conversation_store if replica is not None else store
        if phase == "archive-running":
            writer = SqlAlchemyConversationStore(db_uri)
        admitted = []
        intervened = []
        marker_key = PROJECT_IDENTITY_ROLLOVER_PREFIX + "transfer_attempt"

        def intervene_after_transfer(_session: Any) -> None:
            if intervened or not (current_query_name() or "").endswith(".transfer_pending_inputs"):
                return
            if store.get_item(active, pending.id) is None:
                return
            intervened.append(True)
            marker = store.get_labels(old.id, (marker_key,)).get(marker_key)
            if phase == "archive-foreign-attempt":
                store.set_labels(old.id, {marker_key: uuid.uuid4().hex})
                return
            if phase == "archive-flag":
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
                return
            if phase != "archive-running":
                assert writer.reopen_pending_inputs(old.id, attempt_id=marker)
            if phase == "archive-stale-attempt":
                other_attempt = uuid.uuid4().hex
                assert store.transfer_pending_inputs(
                    old.id, active, close_only=True, attempt_id=other_attempt
                )
                assert store.transfer_pending_inputs(
                    old.id, active, attempt_id=other_attempt, expected_input_generations=set()
                )
                return
            # Another replica sees the gate off, reopens and admits under the source lock.
            if replica is None:
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
            else:
                assert not replica.state.factory_rollover.writes_enabled()
                assert app.state.factory_rollover.writes_enabled()
            admitted.extend(
                writer.append(
                    old.id,
                    [
                        NewConversationItem(
                            type="message",
                            response_id=PENDING_INPUT_RESPONSE_ID,
                            status="in_progress",
                            data=MessageData(
                                role="user",
                                content=[
                                    {
                                        "type": "input_text",
                                        "text": "Admitted after the final transfer",
                                    }
                                ],
                            ),
                            created_by=ALICE,
                        )
                    ],
                )
            )
            if phase == "archive-running":
                assert writer.transition_pending_input(
                    old.id, admitted[0].id, expected="in_progress", status="incomplete"
                )
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})

        sa.event.listen(Session, "after_commit", intervene_after_transfer)
        try:
            assert await recovered.check(old.id, ALICE) is (phase == "archive-flag")
        finally:
            sa.event.remove(Session, "after_commit", intervene_after_transfer)
        assert intervened
        assert not store.get_conversation(old.id).archived
        assert FINISHED not in store.get_conversation(active).labels
        if phase == "archive-replica-reopen":
            # A writes-off replica can retry hours later; the successor owns the input.
            assert store.get_item(old.id, pending.id) is None
            retry = event.model_copy(deep=True)
            retry.data["stable_id"] = pending.id
            from omnigent.db.db_models import SqlConversationItem

            with store._conv_engine.begin() as connection:
                connection.execute(
                    sa.update(SqlConversationItem)
                    .where(
                        SqlConversationItem.conversation_id == active,
                        SqlConversationItem.id == pending.id,
                    )
                    .values(created_at=pending.created_at - 24 * 60 * 60)
                )
            for submitted in (False, True):
                saved = await session_inputs(replica).enqueue(
                    old.id,
                    retry,
                    user_id=ALICE,
                    headers=Headers(),
                    first=False,
                    submitted=submitted,
                )
                assert saved.deduplicated and saved.moved and saved.id == pending.id
                assert not writer.transition_pending_input(
                    old.id, pending.id, expected="in_progress", status="incomplete"
                )
            third = store.create_conversation()
            store.set_labels(active, {SUCCESSOR: third.id})
            store.set_labels(
                third.id,
                {
                    PROJECT_IDENTITY_LABEL_KEY: LEAD_IDENTITY_UUID,
                    PREDECESSOR: active,
                },
            )
            next_attempt = uuid.uuid4().hex
            assert store.transfer_pending_inputs(
                active, third.id, close_only=True, attempt_id=next_attempt
            )
            file_ids, generations = await recovered._copy_pending_files(active, third.id)
            assert store.transfer_pending_inputs(
                active,
                third.id,
                attempt_id=next_attempt,
                file_id_map=file_ids,
                expected_input_generations=generations,
            )
            saved = await session_inputs(replica).enqueue(
                old.id,
                retry,
                user_id=ALICE,
                headers=Headers(),
                first=False,
            )
            assert saved.deduplicated and saved.moved and saved.id == pending.id
            assert store.get_item(active, pending.id) is None
            assert sum(item.id == pending.id for item in store.list_pending_inputs(third.id)) == 1
            from omnigent.server.routes._sessions.orchestration import _forward_event_to_runner

            # A moved SDK retry succeeds even when the old runner refuses every send.
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        409, json={"error": "Old runner must stay idle"}
                    )
                ),
                base_url="http://runner.test",
            ) as runner:
                assert (
                    await _forward_event_to_runner(
                        old.id,
                        store.get_conversation(old.id),
                        retry,
                        store,
                        runner,
                        created_by=ALICE,
                    )
                    == pending.id
                )
            for author, change in ((BOB, "author"), (ALICE, "body"), (ALICE, "file")):
                changed = retry.model_copy(deep=True)
                if change == "body":
                    changed.data["content"][0]["text"] = "Changed body"
                elif change == "file":
                    changed.data["content"][1]["file_id"] = uuid.uuid4().hex
                with pytest.raises(OmnigentError) as refused:
                    await session_inputs(replica).enqueue(
                        old.id,
                        changed,
                        user_id=author,
                        headers=Headers(),
                        first=False,
                    )
                assert refused.value.code == ErrorCode.CONFLICT
            return
        if phase == "archive-flag":
            # Reopening admission must not replay successor-owned input in cold history.
            assert store.get_item(old.id, pending.id) is None
            assert store.get_item(active, pending.id).data == pending.data
            for order in ("asc", "desc"):
                assert pending.id not in {
                    item.id for item in store.list_items(old.id, order=order).data
                }
            assert not store.get_conversation(old.id).labels.get(
                PROJECT_IDENTITY_ROLLOVER_PREFIX + "inputs_closed"
            )
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
        if phase == "archive-running":
            assert not await recovered.check(old.id, ALICE)
            assert not store.get_conversation(old.id).archived
            [running] = admitted
            store.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id="receipt",
                        stable_id=running.id,
                        replaces_pending_id=running.id,
                        data=running.data,
                        created_by=ALICE,
                    )
                ],
            )
        assert await recovered.check(old.id, ALICE)
        assert store.get_conversation(old.id).archived
        if phase == "archive-gate-pulse":
            assert (
                sum(item.id == admitted[0].id for item in store.list_pending_inputs(active)) == 1
            )
        marker = store.get_labels(old.id, (marker_key,)).get(marker_key)
        assert not store.reopen_pending_inputs(old.id, attempt_id=marker)
        with pytest.raises(OmnigentError):
            store.append(
                old.id,
                [
                    NewConversationItem(
                        type="message",
                        response_id=PENDING_INPUT_RESPONSE_ID,
                        status="in_progress",
                        data=MessageData(
                            role="user", content=[{"type": "input_text", "text": "Stale enqueue"}]
                        ),
                    )
                ],
            )
        return
    if phase == "archive-deadline":
        # Expire after the archive row read; no late thread may execute its archive UPDATE.
        from omnigent.db.query_context import current_query_name
        from omnigent.factory.lead_rollover import ROLLOVER_FINISH_DEADLINE_SECONDS
        from omnigent.factory.notifications import TurnActor

        expired = []

        def expire_archive(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
            if (
                not expired
                and (current_query_name() or "").endswith(".update_conversation")
                and sql.startswith("SELECT")
                and "FROM conversations" in sql
            ):
                expired.append(True)
                clock[0] = ROLLOVER_FINISH_DEADLINE_SECONDS + 1

        notification_id = uuid.uuid4().hex
        sa.event.listen(store._conv_engine, "after_cursor_execute", expire_archive)
        try:
            with recorded_statements(db_uri) as statements:
                assert (
                    await app.state.deliver_factory_turn(
                        store.get_conversation(active),
                        "A ticket needs attention",
                        actor=TurnActor(ALICE),
                        stable_id=notification_id,
                        automatic="ticket_update",
                    )
                    is None
                )
        finally:
            sa.event.remove(store._conv_engine, "after_cursor_execute", expire_archive)
        assert expired
        assert not store.get_conversation(old.id).archived
        assert FINISHED not in store.get_conversation(active).labels
        assert not any(
            sql.startswith("UPDATE conversations") and "archived" in sql for sql in statements
        )
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
        assert await app.state.deliver_factory_turn(
            store.get_conversation(active),
            "A ticket needs attention",
            actor=TurnActor(ALICE),
            stable_id=notification_id,
            automatic="ticket_update",
        )
        assert store.get_conversation(old.id).archived
        assert store.get_conversation(active).labels[FINISHED] == "1"
        assert (
            sum("active Lead" in str(item.data) for item in store.list_pending_inputs(active)) == 1
        )
        return
    if phase in {"finish-writers-off", "resume-writers-on"}:
        from starlette.datastructures import Headers

        from omnigent.factory.notifications import TurnActor
        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs
        from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

        before_labels = store.get_conversation(old.id).labels
        notification_id = uuid.uuid4().hex
        target = store.get_conversation(active)
        assert await app.state.deliver_factory_turn(
            target,
            "A ticket needs attention",
            actor=TurnActor(ALICE),
            stable_id=notification_id,
            automatic="ticket_update",
        )
        assert not store.get_conversation(old.id).archived
        assert store.get_conversation(old.id).labels == before_labels
        assert store.get_item(old.id, pending.id).response_id == PENDING_INPUT_RESPONSE_ID
        legacy = SqlAlchemyConversationStore(db_uri)
        [later] = legacy.append(
            old.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    status="in_progress",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "Rollback input"}]
                    ),
                )
            ],
        )
        assert {item.id for item in legacy.list_pending_inputs(old.id)} == {pending.id, later.id}
        assert not store.get_conversation(old.id).archived
        assert (
            len(
                [
                    item
                    for item in store.list_pending_inputs(active)
                    if "active Lead" in str(item.data)
                ]
            )
            == 1
        )
        assert FINISHED not in store.get_conversation(active).labels
        if phase == "resume-writers-on":
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": features})
            assert await app.state.deliver_factory_turn(
                store.get_conversation(active),
                "A ticket needs attention",
                actor=TurnActor(ALICE),
                stable_id=notification_id,
                automatic="ticket_update",
            )
            assert store.get_conversation(old.id).archived
            assert store.list_pending_inputs(old.id) == []
            queued = store.list_pending_inputs(active)
            assert sum(item.id == pending.id for item in queued) == 1
            assert sum(item.id == later.id for item in queued) == 1
            assert sum("active Lead" in str(item.data) for item in queued) == 1
            assert await factory.before_role_delivery(store.get_conversation(active))
            assert store.list_pending_inputs(active) == queued
        await session_inputs(app).shutdown()
        return
    if phase in {"next-touch", "next-touch-http", "finish-writers-off", "deleted-predecessor"}:
        # A real notification delivery is the first touch after the CAS and service recreation.
        from omnigent.factory.notifications import TurnActor

        session = store.get_conversation(active)
        if phase in {"next-touch", "next-touch-http"}:
            from omnigent.planes.api import TurnDeliveryRequest

            assert await app.state.turn_delivery.deliver(
                active,
                TurnDeliveryRequest(
                    workspace_id=current_workspace_id(),
                    project_id=project_id,
                    stable_id=uuid.uuid4().hex,
                    user_id=ALICE,
                    text="A ticket needs attention",
                    automatic="ticket_update",
                    label_keys=(),
                ),
            )
        else:
            assert await app.state.deliver_factory_turn(
                session,
                "A ticket needs attention",
                actor=TurnActor(ALICE),
                stable_id=uuid.uuid4().hex,
                automatic="ticket_update",
            )
        with recorded_statements(db_uri) as statements:
            assert await factory.before_role_delivery(session)
        reads = [sql for sql in statements if not sql.lstrip().upper().startswith("PRAGMA")]
        assert len(reads) == 1 and "conversation_labels" in reads[0]
    else:
        await finish_after_retry()
    if phase != "deleted-predecessor":
        assert store.get_conversation(old.id).archived
    # Simulate a crash after the inputs committed but before completion was recorded.
    store.delete_label(active, FINISHED)
    assert await recovered.check(active if phase == "deleted-predecessor" else old.id, ALICE)
    queued = store.list_pending_inputs(active)
    if phase == "late-origin-not-replayed":
        assert len(queued) == 2
        notice = str(queued[-1].data)
        assert "2 messages reached the old Lead after the handover snapshot" in notice
        assert "weren't re-run" in notice and old.id in notice
        all_successor_inputs = str(queued) + str(store.list_items(active).data)
        assert "Preserve this late request" not in all_successor_inputs
        assert "Private Slack request after snapshot" not in all_successor_inputs
        assert store.get_item(active, forwarded.id) is None
    elif phase == "overflow":
        assert len(queued) == 3
        assert "41 transcript items" in str(queued[1].data)
        assert "At least 30 messages" in str(queued[-1].data)
    elif phase in {"items", "ratio"}:
        assert len(queued) == 1
    elif phase in {"pending", "retried-before-transfer", "submitted", "attachment", "confirmed"}:
        assert len(queued) == (2 if phase == "confirmed" else 3)
        if phase == "submitted":
            # Only the unsent input moves; the predecessor's confirmed echo is counted.
            assert store.get_item(active, waiting.id).status == "in_progress"
        assert sum("Durably accepted request" in str(item.data) for item in queued) == (
            0 if phase in {"submitted", "confirmed"} else 1
        )
        assert store.list_pending_inputs(old.id) == []
        if phase == "attachment":
            moved = store.get_item(active, pending.id)
            copied_id = moved.data.content[1]["file_id"]
            assert copied_id != attached.id
            copied = factory.file_store.get(copied_id, session_id=active)
            assert copied is not None
            factory.file_store.delete(attached.id, session_id=old.id)
            assert not factory.file_store.is_blob_key_orphaned(copied.blob_key)
            assert factory.artifact_store.get(copied.blob_key) == b"context"
        if phase == "pending":
            from starlette.datastructures import Headers

            from omnigent.server.schemas import SessionEventInput
            from omnigent.server.startup_inputs import session_inputs

            retry_event = SessionEventInput.model_validate(_message("Durably accepted request"))
            retry_event.data["stable_id"] = pending.id
            original = await session_inputs(app).enqueue(
                old.id, retry_event, user_id=ALICE, headers=Headers(), first=False
            )
            assert original.deduplicated and original.id == pending.id
            replay = await session_inputs(app).enqueue(
                active, retry_event, user_id=ALICE, headers=Headers(), first=False
            )
            assert replay.deduplicated and replay.id == pending.id
            assert not store.transition_pending_input(
                old.id, pending.id, expected="in_progress", status="incomplete"
            )
            with pytest.raises(OmnigentError) as closed:
                await session_inputs(app).enqueue(
                    old.id,
                    SessionEventInput.model_validate(_message("Too late")),
                    user_id=ALICE,
                    headers=Headers(),
                    first=False,
                )
            assert closed.value.code == ErrorCode.CONFLICT
    elif phase == "unconfirmed-timeout":
        assert len(queued) == 2
        assert store.get_item(old.id, pending.id).status == "failed"
        assert "verify whether they ran" in str(queued[-1].data)
        assert not any("Durably accepted request" in str(item.data) for item in queued)
    elif phase == "deleted-predecessor":
        assert len(queued) == 2
        assert "A ticket needs attention" in str(queued[-1].data)
    elif phase in {"next-touch", "next-touch-http", "finish-writers-off"}:
        assert len(queued) == 3
        assert "A ticket needs attention" in str(queued[-1].data)
    else:
        assert len(queued) == 2
        assert not any("Preserve this late request" in str(item.data) for item in queued)
        assert "1 message reached the old Lead" in str(queued[-1].data)
    takeover = [item for item in queued if "active Lead" in str(item.data)]
    assert len(takeover) == 1
    assert "LEAD_HANDOFF" in str(takeover[0].data)
    assert "ticket board" in str(takeover[0].data)
    assert len(str(takeover[0].data.content[0]["text"]).encode()) <= 24 * 1024
    assert store.get_conversation(active).labels[FINISHED] == "1"
    if phase == "dispatch-failed":
        # A dispatch failure after completion must visibly retain takeover and late work.
        from starlette.datastructures import Headers

        from omnigent.server.schemas import SessionEventInput
        from omnigent.server.startup_inputs import session_inputs

        inputs = session_inputs(app)
        assert inputs.dispatch is not None
        # The real dispatcher cannot reach the detached host, before claiming either input.
        for item in queued:
            await inputs._deliver(app, active, item)
            saved = store.get_item(active, item.id)
            assert saved is not None and saved.status == "failed"
        errors = store.list_items(active, type="error").data
        assert len(errors) == 2
        assert all(item.data.code == "startup_input_failed" for item in errors)
        assert all("saved but could not be delivered" in item.data.message for item in errors)
        ordinary = await inputs.enqueue(
            active,
            SessionEventInput.model_validate(_message("Ordinary ticket notice")),
            user_id=ALICE,
            headers=Headers(),
            first=False,
            automatic="ticket_update",
        )
        await inputs._deliver(app, active, store.get_item(active, ordinary.id))
        assert store.get_item(active, ordinary.id) is None
        assert len(store.list_items(active, type="error").data) == 2
        await inputs.shutdown()
    assert len(
        [
            session
            for session in store.list_conversations(include_archived=True).data
            if session.project_id == project_id
        ]
    ) == (1 if phase == "deleted-predecessor" else 2)
    if phase in {
        "submitted",
        "submitted-gate-off",
        "submitted-project-off",
        "unconfirmed-timeout",
    }:
        from omnigent.server.startup_inputs import session_inputs

        await session_inputs(app).shutdown()
    if phase == "next-touch-http":
        await app.state.turn_delivery.aclose()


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
    enabled = await client.put(
        f"/v1/projects/{pid}/factory", json={"enabled": True}, headers=HEADERS
    )
    assert enabled.status_code == 200, enabled.text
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
    config = {"agent_id": PROJECT_AGENT_ID} if project_default else {}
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
