"""Factory's identity routes: who may do what, agents, renames, retiring and the router."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import threading
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa

from omnigent.db.db_models import SqlProjectIdentity, current_workspace_id
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import identity_routes, notifications, project_settings
from omnigent.factory.access import LEVEL_NAMES, FactoryCaller
from omnigent.factory.agent_rules import PROJECT_OR_SERVER_AGENT
from omnigent.factory.identity_store import (
    EXTRA_REVIEWERS_SETTING,
    LEAD_IDENTITY_UUID,
    OWNER_ONLY_OVERRIDE_KEYS,
    REVIEWER_IDENTITY_MAX,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    SESSION_OVERRIDE_KEYS,
    SqlAlchemyProjectIdentityStore,
)
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import IDENTITY_START_TIMEOUT_SECONDS
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.team import FactoryTeam
from omnigent.factory.ticket_store import (
    NOTIFICATION_DIGEST_PENDING,
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_SKIPPED,
)
from omnigent.host.frames import (
    HOST_CAPABILITIES,
    HostCreateWorktreeFrame,
    HostHelloFrame,
    HostLaunchRunnerFrame,
    HostRemoveWorktreeFrame,
    HostRunnerStatusFrame,
    HostStatFrame,
    HostStopRunnerFrame,
    decode_host_frame,
)
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ, SharingMode
from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY
from omnigent.server.routes._session_create_validation import resolve_project_session_create
from omnigent.server.schemas import ProjectSessionCreateRequest
from omnigent.session_level_cap import TURN_LEVEL_CAP_LABEL
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    FACTORY_STOPPED_BY_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    PROJECT_IDENTITY_LABEL_KEY,
    PROJECT_IDENTITY_PENDING_LABEL_KEY,
    STARTUP_LABEL,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE
from tests._helpers.factory_team import team_hook
from tests._helpers.polling import poll_until_async
from tests._helpers.session import bundle_files
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.factory._beta_helpers import record_project_team
from tests.server.helpers import create_test_agent
from tests.server.routes.test_factory_identity_sessions import _agent_in
from tests.server.routes.test_factory_routes import (
    ALICE,
    AS_ALICE,
    AS_BOB,
    BOB,
    _from_agent,
    _project,
    _share,
    _token_only,
)
from tests.server.test_factory_access import _app
from tests.server.test_factory_tools import _as, _call, _with_tools

pytestmark = pytest.mark.asyncio
LEAD = "orchestrator"
TEAM = FactoryTeam("team-a", "team-principal@example.test", "host-team")


@pytest_asyncio.fixture
async def board(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    """A client, the app, and Alice's project with Factory on."""
    app, _provider = _app(db_uri, tmp_path, "factory")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, app, await _project(client, db_uri)
    app.state.factory.close()


def _url(project_id: str, suffix: str = "") -> str:
    return f"/v1/projects/{project_id}/identities{suffix}"


def _router_url(project_id: str) -> str:
    return f"/v1/projects/{project_id}/factory/router"


def _offer_sandbox(app: Any) -> None:
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from tests.server.helpers import FakeSandboxLauncher

    app.state.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            "https://sandbox.example.test", lambda: FakeSandboxLauncher(), 3600, provider="modal"
        )
    )


#: Overrides that pick where and how a session runs with the owner's credentials, which
#: joined the owner-only set, each with two values it accepts.
LAUNCH_OVERRIDES: dict[str, tuple[Any, Any]] = {
    "host_id": ("host-1", "host-2"),
    "workspace": ("/work/pm", "/work/qa"),
    "base_branch": ("main", "release"),
    "use_worktree": (True, False),
    "mcp_services": (["docs"], ["search"]),
}
#: Overrides a Manager still sets.
MANAGER_OVERRIDES: dict[str, Any] = {
    "model": "m2",
    "effort": "low",
    "cost_control": {"max_usd": 5},
    "subagent_routing": {"default": "m1"},
    "auto_compact_window": 180_000,
}


async def _remove_creation_session(client: httpx.AsyncClient, identity: dict[str, Any]) -> None:
    if session_id := identity["active_session_id"]:
        factory = client._transport.app.state.factory
        assert await factory.conversation_store.delete_conversation(session_id)
        stored = factory.identities.get_identity(identity["project_id"], identity["id"])
        assert stored is not None and stored.active_session_id is None


async def _create(client: httpx.AsyncClient, project_id: str, name: str, **body: Any) -> str:
    created = await client.post(_url(project_id), json={"name": name, **body}, headers=AS_ALICE)
    assert created.status_code == 200, created.text
    await _remove_creation_session(client, created.json())
    return created.json()["id"]


@pytest.mark.parametrize(
    "ended,lead",
    [
        pytest.param(ended, lead, id=f"{ended}-{'lead' if lead else 'role'}")
        for ended in ("archived", "closed", "legacy-closed", "deleted")
        for lead in (False, True)
        if not lead or ended not in ("closed", "legacy-closed")
    ]
    + [pytest.param("unarchived", False, id="unarchived-role")],
)
async def test_listing_clears_stale_role_sessions_and_keeps_router_events(
    board: Any, db_uri: str, ended: str, lead: bool
) -> None:
    """An unavailable router's work waits for an owner-started replacement session."""
    client, app, project_id = board
    factory = app.state.factory
    role = (
        factory.identities.get_identity(project_id, LEAD)
        if lead
        else factory.identities.create_identity(
            project_id, actor_user_id=ALICE, name="Coordinator"
        )
    )
    role_id = LEAD if lead else role.id
    factory.settings.update(project_id, actor_user_id=ALICE, changes={ROUTER_SETTING: role.id})
    # An independent store models a session ending in another server process.
    conversations = SqlAlchemyConversationStore(db_uri)
    old_id = _agent_in(db_uri, project_id)[ORCHESTRATION_SOURCE_HEADER]
    conversations.set_labels(old_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    assert factory.identities.set_active_session(project_id, role.id, old_id)
    initial = await client.get(_url(project_id), headers=AS_ALICE)
    assert initial.status_code == 200, initial.text
    assert {row["id"]: row for row in initial.json()["data"]}[role_id]["active_session_id"] == (
        old_id
    )

    if lead and ended != "deleted":
        conversations.set_labels(old_id, {FACTORY_STOPPED_BY_LABEL_KEY: ALICE})
    if ended in ("archived", "unarchived"):
        conversations.update_conversation(old_id, archived=True)
    elif ended == "closed":
        conversations.set_labels(old_id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    elif ended == "legacy-closed":
        conversations.update_conversation(old_id, title=f"Coordinator:closed:{old_id}")
    else:
        assert await conversations.delete_conversation(old_id)
    assert factory.identities.get_identity(project_id, role.id).active_session_id == old_id
    with recorded_statements(db_uri) as statements:
        listed = await client.get(_url(project_id), headers=AS_ALICE)
    assert listed.status_code == 200, listed.text
    row = {row["id"]: row for row in listed.json()["data"]}[role_id]
    assert row["active_session_id"] is None
    if lead and ended != "deleted":
        assert row["session_stopped_by"] == ALICE
    expected_id = None if ended == "deleted" else old_id
    assert factory.identities.get_identity(project_id, role.id).active_session_id == expected_id
    assert sum(is_write_statement(sql) for sql in statements) == int(ended == "deleted")

    delivered: list[str] = []

    async def deliver(session: Any, _text: str, **_options: Any) -> bool:
        delivered.append(session.id)
        return True

    created = await client.post(
        f"/v1/projects/{project_id}/tickets",
        json={"title": "Wait for Coordinator"},
        headers=AS_ALICE,
    )
    assert created.status_code == 200, created.text
    ticket_id = created.json()["id"]
    event = factory.tickets.latest_event(project_id, ticket_id, "created")
    now = event.created_at
    worker = notifications.FactoryNotifications(
        factory, deliver, clock=lambda: now, batch_writes_enabled=lambda: True
    )
    await worker.run_pass()
    assert delivered == []
    assert factory.tickets.latest_event(project_id, ticket_id, "created").notification_state == (
        NOTIFICATION_DIGEST_PENDING
    )
    assert factory.identities.get_identity(project_id, role.id).active_session_id == expected_id

    if ended == "unarchived":
        restored = await client.patch(
            f"/v1/sessions/{old_id}", json={"archived": False}, headers=AS_ALICE
        )
        assert restored.status_code == 200, restored.text
        assert factory.identities.get_identity(project_id, role.id).active_session_id == old_id
        new_id = old_id
    else:
        new_id = _agent_in(db_uri, project_id)[ORCHESTRATION_SOURCE_HEADER]
        conversations.set_labels(new_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
        assert factory.identities.set_active_session(
            project_id, role.id, new_id, expected=expected_id
        )
    now += notifications.RETRY_SECONDS
    await worker.run_pass()
    assert delivered == [new_id]
    assert factory.tickets.latest_event(project_id, ticket_id, "created").notification_state == (
        NOTIFICATION_QUEUED
    )


@pytest.mark.parametrize("lead", [False], ids=["role"])
async def test_listing_cannot_clear_a_concurrent_role_relaunch(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, lead: bool
) -> None:
    client, app, project_id = board
    factory = app.state.factory
    role = (
        factory.identities.get_identity(project_id, LEAD)
        if lead
        else factory.identities.create_identity(project_id, actor_user_id=ALICE, name="Builder")
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    old_id, new_id = [_agent_in(db_uri, project_id)[ORCHESTRATION_SOURCE_HEADER] for _ in range(2)]
    for session_id in (old_id, new_id):
        conversations.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    assert factory.identities.set_active_session(project_id, role.id, old_id)
    assert await conversations.delete_conversation(old_id)
    assert factory.identities.get_identity(project_id, role.id).active_session_id == old_id
    release = factory.identities.release_active_session
    released = []

    def relaunch_then_release(project: str, identity: str, expected: str) -> bool:
        assert expected == old_id
        assert factory.identities.set_active_session(project, identity, new_id, expected=old_id)
        result = release(project, identity, expected)
        released.append(result)
        return result

    monkeypatch.setattr(factory.identities, "release_active_session", relaunch_then_release)
    listed = await client.get(_url(project_id), headers=AS_ALICE)
    assert listed.status_code == 200, listed.text
    assert released == [False]
    assert factory.identities.get_identity(project_id, role.id).active_session_id == new_id


async def test_roster_sessions_are_opt_in_readable_and_batched(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch, record_property: Any
) -> None:
    # Project readers see prompt waits without per-session grants, with batched reads
    # and bounded label reads.
    client, app, project_id = board
    url = _url(project_id)
    assert (await client.get(url, headers=AS_ALICE)).status_code == 200
    assert (
        await client.get(url, params={"include_sessions": True}, headers=AS_BOB)
    ).status_code == 404
    _share(db_uri, project_id, LEVEL_READ)
    identities = app.state.factory.identities
    conversations = SqlAlchemyConversationStore(db_uri)

    def bind(
        identity_id: str, home: str = project_id, *, snapshot: dict[str, str] | None = None
    ) -> str:
        session_id = (
            conversations.create_conversation(
                harness_override="auto", inference_snapshot=snapshot
            ).id
            if snapshot
            else _from_agent(db_uri, ALICE)[ORCHESTRATION_SOURCE_HEADER]
        )
        if snapshot:
            app.state.permission_store.grant(ALICE, session_id, LEVEL_OWNER)
        conversations.set_conversation_project(session_id, home)
        conversations.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
        assert identities.set_active_session(project_id, identity_id, session_id)
        return session_id

    lead_session = bind(LEAD_IDENTITY_UUID, snapshot={"harness": "goose"})
    conversations.set_labels(lead_session, {LATEST_ACTIVITY_ERROR_LABEL_KEY: "error"})
    role = identities.create_identity(project_id, actor_user_id=ALICE, name="Builder")
    role_session = bind(role.id)
    host_id = uuid.uuid4().hex
    HostStore(db_uri).upsert_on_connect(host_id, "Build host", ALICE)
    conversations.set_host_id(role_session, host_id, workspace="/work/project")
    conversations.update_conversation_with_changes(role_session, harness_override="codex")
    conversations.set_pending_elicitation_count(role_session, 2)
    conversations.set_blocked_on(role_session, "permission prompt")
    conversations.set_session_live_status(role_session, "waiting")
    idle = identities.create_identity(project_id, actor_user_id=ALICE, name="Idle")
    idle_session = bind(idle.id)
    conversations.set_session_live_status(idle_session, "idle")
    busy = identities.create_identity(project_id, actor_user_id=ALICE, name="Busy")
    busy_session = bind(busy.id)
    conversations.set_session_live_status(busy_session, "running")
    foreign = identities.create_identity(project_id, actor_user_id=ALICE, name="Other")
    bind(foreign.id, await _project(client, db_uri))
    closed = identities.create_identity(project_id, actor_user_id=ALICE, name="Closed")
    closed_session = bind(closed.id)
    conversations.set_labels(closed_session, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    failed = identities.create_identity(project_id, actor_user_id=ALICE, name="Failed")
    failed_session = bind(failed.id)
    conversations.set_labels(failed_session, {LATEST_ACTIVITY_ERROR_LABEL_KEY: "error"})
    starting = identities.create_identity(project_id, actor_user_id=ALICE, name="Starting")
    starting_session = bind(starting.id)
    conversations.set_labels(starting_session, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"})

    extra_counts = []
    poll_counts = []
    for roster_size in (0, 4):
        for index in range(roster_size):
            extra = identities.create_identity(
                project_id, actor_user_id=ALICE, name=f"Helper {index}"
            )
            bind(extra.id)
        for headers in (AS_ALICE, AS_BOB):
            with recorded_statements(engines=[sa.engine.Engine], own_work_only=True) as plain_sql:
                plain = await client.get(url, headers=headers)
            assert plain.status_code == 200, plain.text
            assert len(plain.json()["data"]) == 8 + roster_size
            assert all("active_session" not in row for row in plain.json()["data"])
            with recorded_statements(engines=[sa.engine.Engine], own_work_only=True) as rich_sql:
                rich = await client.get(url, params={"include_sessions": True}, headers=headers)
            assert rich.status_code == 200, rich.text
            for statements in (plain_sql, rich_sql):
                session_reads = [sql for sql in statements if "FROM conversations " in sql]
                assert len(session_reads) == 1
                assert "conversations.id IN (" in session_reads[0]
                assert "conversations.workspace_id =" in session_reads[0]
                assert len([sql for sql in statements if "FROM conversation_labels" in sql]) == 1
                metadata_reads = [
                    sql
                    for sql in statements
                    if re.search(r"FROM omnigent_conversation_metadata\s+WHERE", sql)
                ]
                assert len(metadata_reads) == 1, metadata_reads
                assert not any(is_write_statement(sql) for sql in statements)
            label_reads = [sql for sql in rich_sql if "conversation_labels" in sql]
            key_filter = re.compile(r"conversation_labels\.[\"`]?key[\"`]? IN \(")
            assert label_reads and all(key_filter.search(sql) for sql in label_reads)
            rows = {row["id"]: row for row in rich.json()["data"]}
            session = conversations.get_conversation(role_session)
            assert session is not None
            assert rows[role.id]["active_session"] == {
                "id": role_session,
                "title": session.title,
                "state": "waiting for approval",
                "pending_elicitations_count": 2,
                "blocked_on": "permission prompt",
                "updated_at": session.updated_at,
                "host_id": host_id,
                "harness": "codex",
                "sandbox_status": None,
                "is_sandbox": False,
            }
            assert rows[LEAD]["active_session"]["harness"] == "goose"
            assert rows[LEAD]["active_session"]["id"] == lead_session
            assert rows[LEAD]["active_session"]["pending_elicitations_count"] == 0
            assert rows[LEAD]["active_session"]["state"] == "error"
            assert rows[LEAD]["active_session"]["blocked_on"] is None
            assert rows[foreign.id]["active_session"] is None
            assert rows[closed.id]["active_session"] is None
            assert (
                identities.get_identity(project_id, closed.id).active_session_id == closed_session
            )
            for identity, session_id in ((idle, idle_session), (busy, busy_session)):
                assert rows[identity.id]["active_session_id"] == session_id
                assert identities.get_identity(project_id, identity.id).active_session_id == (
                    session_id
                )
            assert rows[failed.id]["active_session"]["id"] == failed_session
            assert rows[failed.id]["active_session"]["state"] == "error"
            assert rows[failed.id]["active_session"]["blocked_on"] is None
            assert rows[starting.id]["active_session"]["id"] == starting_session
            extra_counts.append(len(rich_sql) - len(plain_sql))
            poll_counts.append((len(plain_sql), len(rich_sql)))
    assert extra_counts[0] > 0
    assert extra_counts[0] == extra_counts[2]
    assert extra_counts[1] == extra_counts[3]
    assert poll_counts[:2] == poll_counts[2:]
    record_property("list_poll_statement_counts", json.dumps(poll_counts))

    # Restricted sharing keeps the project visible but hides sessions in unknown directories.
    conversations.clear_host_binding(role_session)
    app.state.factory_sharing_mode = lambda: SharingMode.RESTRICTED_READ_ONLY
    restricted = await client.get(url, params={"include_sessions": True}, headers=AS_BOB)
    assert restricted.status_code == 200, restricted.text
    restricted_rows = {row["id"]: row for row in restricted.json()["data"]}
    assert restricted_rows[role.id]["active_session"] is None
    assert restricted_rows[LEAD]["active_session"] is None
    app.state.factory_sharing_mode = lambda: SharingMode.OFF
    denied = await client.get(url, params={"include_sessions": True}, headers=AS_BOB)
    assert denied.status_code == 404, denied.text
    app.state.factory_sharing_mode = lambda: SharingMode.ON

    # A start older than the timeout is no longer live, though its label still says pending.
    stalled = identities.create_identity(project_id, actor_user_id=ALICE, name="Stalled")
    stalled_session = bind(stalled.id)
    conversations.set_labels(stalled_session, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"})
    listed = await client.get(url, params={"include_sessions": True}, headers=AS_ALICE)
    assert listed.status_code == 200, listed.text
    listed_row = {row["id"]: row for row in listed.json()["data"]}[stalled.id]
    assert listed_row["active_session"]["id"] == stalled_session
    started_at = conversations.get_conversation(stalled_session).created_at
    monkeypatch.setattr(
        identity_routes,
        "now_epoch",
        lambda: started_at + IDENTITY_START_TIMEOUT_SECONDS + 1,
    )
    aged = await client.get(url, params={"include_sessions": True}, headers=AS_ALICE)
    assert aged.status_code == 200, aged.text
    assert {row["id"]: row for row in aged.json()["data"]}[stalled.id]["active_session"] is None


@pytest.mark.parametrize(
    ("startup", "requested_host", "sandbox_placement", "providers"),
    [
        ("pending", False, True, True),
        ("failed", False, True, True),
        ("pending", True, False, False),
        ("pending", False, False, True),
        ("pending", False, True, False),
    ],
)
async def test_roster_identifies_a_sandbox_before_its_host_binds(
    board: Any,
    db_uri: str,
    startup: str,
    requested_host: bool,
    sandbox_placement: bool,
    providers: bool,
) -> None:
    client, app, project_id = board
    if providers:
        _offer_sandbox(app)
    role = app.state.factory.identities.create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Builder",
        session_overrides={} if sandbox_placement else {"host_id": uuid.uuid4().hex},
    )
    session_id = _from_agent(db_uri, ALICE)[ORCHESTRATION_SOURCE_HEADER]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(session_id, project_id)
    conversations.clear_host_binding(session_id)
    labels = {PROJECT_IDENTITY_LABEL_KEY: role.id, STARTUP_LABEL: startup}
    if requested_host:
        labels[REQUESTED_HOST_ID_LABEL_KEY] = uuid.uuid4().hex
    conversations.set_labels(session_id, labels)
    assert app.state.factory.identities.set_active_session(project_id, role.id, session_id)
    response = await client.get(
        _url(project_id), params={"include_sessions": True}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    summary = next(row for row in response.json()["data"] if row["id"] == role.id)[
        "active_session"
    ]
    assert summary["host_id"] is None
    expected_sandbox = (sandbox_placement and providers) or requested_host
    assert summary["is_sandbox"] is expected_sandbox
    assert summary["sandbox_status"] == (
        ("failed" if startup == "failed" else "starting") if expected_sandbox else None
    )


@pytest.mark.parametrize("sandbox", [False, True])
async def test_shared_roster_reports_the_owner_session_environment(
    board: Any, db_uri: str, sandbox: bool
) -> None:
    client, app, project_id = board
    _offer_sandbox(app)
    _share(db_uri, project_id, LEVEL_READ)
    host_id = uuid.uuid4().hex
    hosts = HostStore(db_uri)
    app.state.host_store = hosts
    if sandbox:
        hosts.register_managed_host(
            host_id=host_id,
            name="Build sandbox",
            user_id=ALICE,
            token="test-token",
            provider="modal",
            sandbox_id="sandbox-1",
            token_expires_at=2**31 - 1,
        )
    else:
        hosts.upsert_on_connect(host_id, "Build host", ALICE)
    role = app.state.factory.identities.create_identity(
        project_id,
        actor_user_id=ALICE,
        name="Builder",
        session_overrides={} if sandbox else {"host_id": host_id},
    )
    session_id = _from_agent(db_uri, ALICE)[ORCHESTRATION_SOURCE_HEADER]
    conversations = SqlAlchemyConversationStore(db_uri)
    conversations.set_conversation_project(session_id, project_id)
    conversations.set_host_id(session_id, host_id, workspace="/work/project")
    conversations.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: role.id})
    assert app.state.factory.identities.set_active_session(project_id, role.id, session_id)
    peer = app.state.factory.identities.create_identity(
        project_id, actor_user_id=ALICE, name="Reviewer"
    )
    peer_session = conversations.create_conversation(
        project_id=project_id,
        host_id=host_id,
        workspace="/work/review",
        labels={PROJECT_IDENTITY_LABEL_KEY: peer.id},
    )
    assert app.state.factory.identities.set_active_session(project_id, peer.id, peer_session.id)
    for placement_changed in (False, True):
        if placement_changed:
            app.state.factory.identities.update_identity(
                project_id,
                role.id,
                actor_user_id=ALICE,
                session_overrides={"host_id": uuid.uuid4().hex} if sandbox else {},
            )
        with recorded_statements(engines=[sa.engine.Engine], own_work_only=True) as plain_sql:
            plain = await client.get(_url(project_id), headers=AS_BOB)
        assert plain.status_code == 200, plain.text
        with recorded_statements(engines=[sa.engine.Engine], own_work_only=True) as rich_sql:
            response = await client.get(
                _url(project_id), params={"include_sessions": True}, headers=AS_BOB
            )
        assert response.status_code == 200, response.text
        plain_hosts = [sql for sql in plain_sql if "FROM hosts" in sql]
        rich_hosts = [sql for sql in rich_sql if "FROM hosts" in sql]
        missing_host_read = sandbox or placement_changed
        assert len(rich_hosts) == len(plain_hosts) + int(missing_host_read)
        assert any(re.search(r'hosts\.["`]?host_id["`]? IN \(', sql) for sql in rich_hosts)
        peer_row = next(row for row in response.json()["data"] if row["id"] == peer.id)
        assert peer_row["active_session"]["is_sandbox"] is sandbox
        row = next(row for row in response.json()["data"] if row["id"] == role.id)
        assert "host_id" not in row["session_overrides"]
        assert row["active_session"]["host_id"] == host_id
        assert row["active_session"]["is_sandbox"] is sandbox
        assert row["active_session"]["sandbox_status"] is None


@pytest.mark.parametrize("level", [None, LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE])
async def test_each_identity_action_takes_its_level_and_owner_rules_take_the_owner(
    board: Any, db_uri: str, level: int | None
) -> None:
    client, _, project_id = board
    if level is None:
        assert (await client.get(_url(project_id), headers=AS_BOB)).status_code == 404
        return
    _share(db_uri, project_id, level)
    listing = (await client.get(_url(project_id), headers=AS_BOB)).json()
    assert [entry["id"] for entry in listing["data"]] == [LEAD]
    assert listing["router_identity_id"] == LEAD and listing["data"][0]["is_lead"]
    manager = level == LEVEL_MANAGE
    body = {"name": "PM", "session_overrides": {"model": "m1", "effort": "high"}}
    created = await client.post(_url(project_id), json=body, headers=AS_BOB)
    assert created.status_code == (200 if manager else 403), created.text
    pm = created.json()["id"] if manager else await _create(client, project_id, **body)
    edited = await client.patch(
        _url(project_id, f"/{pm}"),
        json={"instructions": "Own the roadmap.", "session_overrides": {"model": "m2"}},
        headers=AS_BOB,
    )
    assert edited.status_code == (200 if manager else 403), edited.text
    # Owner-only rules check projects.user_id, so they hold at every level, MANAGE too.
    for method, suffix, payload in (
        ("PATCH", f"/{pm}", {"agent_id": uuid.uuid4().hex, "session_overrides": {"model": "m2"}}),
        ("PATCH", f"/{pm}", {"session_overrides": {"permission_mode": "plan"}}),
    ):
        refused = await client.request(
            method, _url(project_id, suffix), json=payload, headers=AS_BOB
        )
        assert refused.status_code == 403, (method, suffix, refused.text)
    for method, suffix, payload in (
        ("PATCH", f"/{LEAD}", {"instructions": "Run the board."}),
        ("POST", f"/{pm}/retire", {"reason": "Done"}),
        ("POST", f"/{pm}/restore", None),
        ("POST", f"/{LEAD}/restore", None),
    ):
        response = await client.request(
            method, _url(project_id, suffix), json=payload, headers=AS_BOB
        )
        assert response.status_code == (200 if manager else 403), (method, suffix, response.text)
    routed = await client.put(_router_url(project_id), json={"identity_id": pm}, headers=AS_BOB)
    assert routed.status_code == (200 if manager else 403), routed.text
    viewed = (await client.get(_url(project_id, f"/{pm}"), headers=AS_BOB)).json()
    assert viewed["retired"] is None and viewed["router"] == manager
    deleted = await client.delete(_url(project_id, f"/{pm}"), headers=AS_BOB)
    assert deleted.status_code == (200 if manager else 403), deleted.text


def _server_agent(db_uri: str, tmp_path: Path) -> str:
    """A server agent with a real bundle, which any identity may run."""
    agent_id = uuid.uuid4().hex
    spec = (
        b"spec_version: 1\nname: role-agent\nexecutor:\n"
        b"  config:\n    harness: claude-native\n    permission_mode: default\n"
    )
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        f"{agent_id}/bundle", bundle_files({"config.yaml": spec})
    )
    SqlAlchemyAgentStore(db_uri).create(agent_id, "role-agent", f"{agent_id}/bundle")
    return agent_id


async def test_a_rename_keeps_the_id_and_names_stay_unique(board: Any, db_uri: str) -> None:
    client, _, project_id = board
    pm, qa = await _create(client, project_id, "PM"), await _create(client, project_id, "QA")
    renamed = await client.patch(
        _url(project_id, f"/{pm}"), json={"name": "Product"}, headers=AS_ALICE
    )
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["id"], renamed.json()["name"]) == (pm, "Product")
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, pm)
    assert stored is not None and stored.name == "Product"
    taken = await client.patch(
        _url(project_id, f"/{qa}"), json={"name": "  product "}, headers=AS_ALICE
    )
    assert taken.status_code == 409
    again = await client.post(_url(project_id), json={"name": "PRODUCT"}, headers=AS_ALICE)
    assert again.status_code == 409
    lead = await client.patch(
        _url(project_id, f"/{LEAD}"), json={"name": "Boss"}, headers=AS_ALICE
    )
    assert lead.status_code == 400

    # The owner writes the Lead's charter.
    charter = await client.patch(
        _url(project_id, f"/{LEAD}"), json={"instructions": "Run the board."}, headers=AS_ALICE
    )
    assert charter.status_code == 200 and charter.json()["instructions"] == "Run the board."
    oversized = await client.post(
        _url(project_id), json={"name": "Docs", "instructions": "é" * 4_001}, headers=AS_ALICE
    )
    assert oversized.status_code == 400
    assert "project-specific instructions" in oversized.json()["error"]["message"]


async def test_owner_can_repair_incompatible_role_launch_settings(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    from unittest.mock import patch

    client, app, project_id = board
    role_id = await _create(client, project_id, "Reviewer")
    url = _url(project_id, f"/{role_id}")
    chosen_agent = _server_agent(db_uri, tmp_path)
    picked = {
        "harness": "claude-native",
        "permission_mode": "plan",
    }
    with recorded_statements(db_uri) as statements:
        owned = await client.patch(
            url,
            json={"agent_id": chosen_agent, "session_overrides": picked},
            headers=AS_ALICE,
        )
    assert len([sql for sql in statements if "FROM agents" in sql]) == 1
    assert owned.status_code == 200 and owned.json()["session_overrides"] == picked
    assert owned.json()["agent_id"] == chosen_agent

    # The role kept its Codex mode when its agent switched to Claude.
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id,
        role_id,
        actor_user_id=ALICE,
        session_overrides={"permission_mode": "read-only"},
    )
    stale = (await client.get(url, headers=AS_ALICE)).json()
    assert stale["saved_permission_mode"] == "read-only"
    assert stale["effective_harness"] == "claude-native"
    assert stale["effective_permission_mode"] is None
    assert set(stale["available_permission_modes"]) == {"default", "plan", "acceptEdits", "auto"}
    blocked = await client.post(f"{url}/session", headers=AS_ALICE)
    assert blocked.status_code == 400 and "read-only" in blocked.text, blocked.text
    repaired = await client.patch(
        url, json={"session_overrides": {"permission_mode": "acceptEdits"}}, headers=AS_ALICE
    )
    assert repaired.status_code == 200, repaired.text
    assert repaired.json()["effective_permission_mode"] == "acceptEdits"
    stored = (await client.get(url, headers=AS_ALICE)).json()
    assert stored["saved_permission_mode"] == "acceptEdits"

    bypass = {"permission_mode": "bypassPermissions"}
    refused = await client.patch(url, json={"session_overrides": bypass}, headers=AS_ALICE)
    assert refused.status_code == 400

    # A legacy SDK executor cannot run a native override, even with a valid Codex mode.
    sdk_id = uuid.uuid4().hex
    location = f"{sdk_id}/bundle"
    spec = (
        b"spec_version: 1\nname: sdk-agent\nexecutor:\n  type: claude_sdk\n"
        b"  config:\n    harness: claude-sdk\n    permission_mode: default\n"
    )
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        location, bundle_files({"config.yaml": spec})
    )
    SqlAlchemyAgentStore(db_uri).create_user_agent(sdk_id, "sdk-agent", location, owner=ALICE)
    overrides = {"harness": "codex-native", "permission_mode": "read-only"}
    cache = app.state.factory.agent_cache
    with (
        patch.object(cache, "load", wraps=cache.load) as load,
        recorded_statements(db_uri) as reads,
    ):
        rejected = await client.patch(
            url, json={"agent_id": sdk_id, "session_overrides": overrides}, headers=AS_ALICE
        )
    assert rejected.status_code == 400 and "claude_sdk" in rejected.text, rejected.text
    assert load.call_count == 1
    assert len([sql for sql in reads if "FROM agents" in sql]) == 1

    # The rejected edits left the repaired Claude role ready to start.
    session_id = await _start(client, project_id, role_id)
    conversations = app.state.factory.conversation_store
    session = conversations.get_conversation(session_id)
    assert session.agent_id == chosen_agent
    assert session.terminal_launch_args == ["--permission-mode", "acceptEdits"]
    assert await conversations.delete_conversation(session_id)

    # Switching harnesses can leave the role without a default mode.
    cursor = {"harness": "cursor-native"}
    switched = await client.patch(url, json={"session_overrides": cursor}, headers=AS_ALICE)
    assert switched.status_code == 200, switched.text
    assert switched.json()["effective_permission_mode"] is None
    assert "ask" in switched.json()["available_permission_modes"]
    blocked = await client.post(f"{url}/session", headers=AS_ALICE)
    assert blocked.status_code == 400 and "no explicit approval-asking default" in blocked.text
    saved = await client.patch(
        url, json={"session_overrides": {**cursor, "permission_mode": "ask"}}, headers=AS_ALICE
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective_permission_mode"] == "ask"
    assert (await client.get(url, headers=AS_ALICE)).json()["saved_permission_mode"] == "ask"

    # Older servers could persist this combination.
    SqlAlchemyProjectIdentityStore(db_uri).update_identity(
        project_id, role_id, actor_user_id=ALICE, agent_id=sdk_id, session_overrides=overrides
    )
    with patch.object(cache, "load", wraps=cache.load) as load:
        unavailable = (await client.get(url, headers=AS_ALICE)).json()
        cache.evict(sdk_id)
        cold = (await client.get(url, headers=AS_ALICE)).json()
        load.assert_not_called()
    assert unavailable["saved_permission_mode"] == "read-only"
    assert unavailable["effective_harness"] is None
    assert unavailable["effective_permission_mode"] is None
    assert unavailable["available_permission_modes"] == []
    assert cold == unavailable
    with (
        patch.object(cache, "load", wraps=cache.load) as load,
        recorded_statements(db_uri) as reads,
    ):
        harness_only = await client.patch(
            url, json={"session_overrides": {"harness": "claude-native"}}, headers=AS_ALICE
        )
    assert harness_only.status_code == 400 and "claude_sdk" in harness_only.text, harness_only.text
    assert load.call_count == 1
    assert len([sql for sql in reads if "FROM agents" in sql]) == 1
    assert (await client.get(url, headers=AS_ALICE)).json()["session_overrides"] == overrides
    blocked = await client.post(f"{url}/session", headers=AS_ALICE)
    assert blocked.status_code == 400 and "claude_sdk" in blocked.text, blocked.text
    inherited = await client.patch(url, json={"session_overrides": {}}, headers=AS_ALICE)
    assert inherited.status_code == 200, inherited.text
    assert inherited.json()["effective_harness"] == "claude-sdk"
    assert inherited.json()["effective_permission_mode"] == "default"
    inherited_id = await _start(client, project_id, role_id)
    assert conversations.get_conversation(inherited_id).agent_id == sdk_id


async def test_agents_edit_unprotected_roles_and_never_act_for_the_owner_in_person(
    board: Any, db_uri: str
) -> None:
    client, _, project_id = board
    owners = await _create(client, project_id, "Reviewer")
    agent = _from_agent(db_uri, ALICE)
    made = await client.post(_url(project_id), json={"name": "Helper"}, headers=agent)
    assert made.status_code == 200, made.text
    helper = made.json()
    assert helper["created_by_session_id"] == agent[ORCHESTRATION_SOURCE_HEADER]
    edited = await client.patch(
        _url(project_id, f"/{helper['id']}"), json={"instructions": "Help."}, headers=agent
    )
    assert edited.status_code == 200, edited.text
    # A role a person created is the agent's to edit too, unless it's protected.
    edited = await client.patch(
        _url(project_id, f"/{owners}"), json={"instructions": "Review."}, headers=agent
    )
    assert edited.status_code == 200 and edited.json()["instructions"] == "Review.", edited.text
    # The charter and owner-only overrides refuse a verified agent and an unnamed one.
    token_only = _token_only(ALICE)
    picked = {"name": "Picked", "session_overrides": {"harness": "codex"}}
    spoofed = {**AS_ALICE, ORCHESTRATION_SOURCE_HEADER: uuid.uuid4().hex}
    for headers in (agent, token_only):
        for suffix, payload in (
            (f"/{LEAD}", {"instructions": "x"}),
            (f"/{helper['id']}", {"session_overrides": {"permission_mode": "plan"}}),
        ):
            refused = await client.patch(_url(project_id, suffix), json=payload, headers=headers)
            assert refused.status_code == 403, (suffix, refused.text)
    for headers in (agent, token_only, spoofed):
        refused = await client.post(_url(project_id), json=picked, headers=headers)
        assert refused.status_code == 403, refused.text

    # Retiring, restoring and the router require a person, never an agent.
    for headers in (agent, token_only):
        for method, url, payload in (
            ("POST", _url(project_id, f"/{helper['id']}/retire"), {"reason": "Done"}),
            ("POST", _url(project_id, f"/{helper['id']}/restore"), None),
            ("PUT", _router_url(project_id), {"identity_id": helper["id"]}),
        ):
            refused = await client.request(method, url, json=payload, headers=headers)
            assert refused.status_code == 403, (url, refused.text)
    # Deleting does too, even an identity an agent made.
    for headers in (agent, token_only, spoofed):
        for identity_id in (owners, helper["id"]):
            deleted = await client.delete(_url(project_id, f"/{identity_id}"), headers=headers)
            assert deleted.status_code == 403, (identity_id, deleted.text)
    deleted = await client.delete(_url(project_id, f"/{helper['id']}"), headers=AS_ALICE)
    assert deleted.status_code == 200 and deleted.json()["deleted"] is True


def _choose_reviewer(
    db_uri: str, project_id: str, identity_id: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Name the project's Reviewer, or none, as a server that has one stores it."""
    with monkeypatch.context() as patch:
        known = project_settings.SETTINGS_KEYS | {REVIEWER_SETTING}
        patch.setattr(project_settings, "SETTINGS_KEYS", known)
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={REVIEWER_SETTING: identity_id}
        )


def _edits(name: str) -> list[dict[str, Any]]:
    """One edit of each field a Manager may change, renaming the identity to *name*."""
    overrides = [{"session_overrides": {key: value}} for key, value in MANAGER_OVERRIDES.items()]
    return [{"name": name}, {"instructions": f"{name}'s job."}, *overrides]


def _launch_edits() -> list[dict[str, Any]]:
    """One edit of each owner-only launch override."""
    return [{"session_overrides": {key: value}} for key, (value, _) in LAUNCH_OVERRIDES.items()]


@pytest.mark.parametrize(
    ("as_router", "replace_router", "as_child"),
    [(False, False, False), (True, False, False), (True, True, False), (True, False, True)],
    ids=["non-lead-agent", "lead-agent", "replaced-lead-agent", "lead-child-worker"],
)
async def test_managers_in_person_edit_the_lead_router_and_reviewer(
    board: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    as_router: bool,
    replace_router: bool,
    as_child: bool,
) -> None:
    client, app, project_id = board
    assert set(MANAGER_OVERRIDES) == SESSION_OVERRIDE_KEYS - OWNER_ONLY_OVERRIDE_KEYS
    assert set(LAUNCH_OVERRIDES) <= OWNER_ONLY_OVERRIDE_KEYS
    _share(db_uri, project_id, LEVEL_MANAGE)
    agent = _from_agent(db_uri, ALICE)
    router, plain = [
        (await client.post(_url(project_id), json={"name": name}, headers=agent)).json()["id"]
        for name in ("Router", "Plain")
    ]
    reviewer = await _create(client, project_id, "Reviewer")
    chosen = await client.put(
        _router_url(project_id), json={"identity_id": router}, headers=AS_ALICE
    )
    assert chosen.status_code == 200, chosen.text
    _choose_reviewer(db_uri, project_id, reviewer, monkeypatch)
    if as_router:
        source_id = agent[ORCHESTRATION_SOURCE_HEADER]
        conversations = SqlAlchemyConversationStore(db_uri)
        conversations.set_conversation_project(source_id, project_id)
        conversations.set_labels(source_id, {PROJECT_IDENTITY_LABEL_KEY: router})
        assert SqlAlchemyProjectIdentityStore(db_uri).set_active_session(
            project_id, router, source_id
        )
        if as_child:
            agent = _agent_in(db_uri, project_id, parent_session_id=source_id)
            child_id = agent[ORCHESTRATION_SOURCE_HEADER]
            conversations.set_labels(child_id, {PROJECT_IDENTITY_LABEL_KEY: plain})
            assert app.state.factory.identities.set_active_session(project_id, plain, child_id)
    if replace_router:
        store = app.state.factory.identities
        update_identity = store.update_identity
        replacement = _from_agent(db_uri, ALICE)[ORCHESTRATION_SOURCE_HEADER]

        def replace_before_write(*args: Any, **kwargs: Any) -> Any:
            # Replace the router after route authorization but before the store locks.
            assert store.set_active_session(project_id, router, replacement)
            try:
                return update_identity(*args, **kwargs)
            finally:
                assert store.set_active_session(project_id, router, source_id)

        monkeypatch.setattr(store, "update_identity", replace_before_write)

    for identity_id in (reviewer, LEAD, router):
        for edit in _edits(f"Renamed {identity_id[:8]}"):
            edited = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=agent
            )
            expected = 403
            if (
                as_router
                and not replace_router
                and not as_child
                and ("name" in edit or "instructions" in edit)
            ):
                expected = 400 if identity_id == LEAD and "name" in edit else 200
            assert edited.status_code == expected, (identity_id, edit, edited.text)
            if expected == 403:
                assert "Only a Manager in person can edit" in edited.text
            elif expected == 200:
                assert all(edited.json()[key] == value for key, value in edit.items())
            managed = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=AS_BOB
            )
            expected = 400 if identity_id == LEAD and "name" in edit else 200
            assert managed.status_code == expected, (identity_id, edit, managed.text)
        for edit in _launch_edits():
            for headers in (AS_BOB, agent):
                refused = await client.patch(
                    _url(project_id, f"/{identity_id}"), json=edit, headers=headers
                )
                assert refused.status_code == 403, (identity_id, edit, refused.text)
            owned = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=AS_ALICE
            )
            assert owned.status_code == 200, (identity_id, edit, owned.text)
        for edit in ({"agent_id": None}, {"session_overrides": {"permission_mode": "plan"}}):
            refused = await client.patch(
                _url(project_id, f"/{identity_id}"), json=edit, headers=agent
            )
            assert refused.status_code == 403, refused.text

    # Any other identity keeps the usual levels: a Manager and an agent edit its name and
    # instructions, and owner-only overrides stay the owner's.
    for headers, name in ((AS_BOB, "Plain by Bob"), (agent, "Plain by an agent")):
        for edit in _edits(name):
            edited = await client.patch(_url(project_id, f"/{plain}"), json=edit, headers=headers)
            assert edited.status_code == 200, (edit, edited.text)
        owner_only = {"session_overrides": {"permission_mode": "plan"}}
        refused = await client.patch(
            _url(project_id, f"/{plain}"), json=owner_only, headers=headers
        )
        assert refused.status_code == 403, refused.text

    # Agent protection follows the settings: once no longer chosen, agents edit them again.
    unset = await client.put(_router_url(project_id), json={"identity_id": None}, headers=AS_ALICE)
    assert unset.status_code == 200, unset.text
    _choose_reviewer(db_uri, project_id, None, monkeypatch)
    for identity_id in (router, reviewer):
        edited = await client.patch(
            _url(project_id, f"/{identity_id}"), json={"instructions": "Again."}, headers=agent
        )
        assert edited.status_code == 200, edited.text

    deleted_lead = await client.delete(_url(project_id, f"/{LEAD}"), headers=AS_ALICE)
    assert deleted_lead.status_code == 409, deleted_lead.text
    listing = await client.get(_url(project_id), headers=AS_ALICE)
    assert listing.status_code == 200, listing.text
    assert listing.json()["router_identity_id"] == LEAD

    # A Manager deletes, but an agent cannot.
    refused = await client.delete(_url(project_id, f"/{plain}"), headers=agent)
    assert refused.status_code == 403, refused.text
    deleted = await client.delete(_url(project_id, f"/{plain}"), headers=AS_BOB)
    assert deleted.status_code == 200, deleted.text
    if as_child:
        # Removing the worker's role also removes its authority to edit other roles.
        refused = await client.patch(
            _url(project_id, f"/{reviewer}"), json={"instructions": "Again."}, headers=agent
        )
        assert refused.status_code == 403, refused.text
        assert "source role binding is no longer current" in refused.text


async def test_a_role_from_another_project_keeps_its_home_binding(board: Any, db_uri: str) -> None:
    # A role filed in its own project edits another board it may edit, checked against the
    # binding in its home project, and loses that once its home role moves on.
    client, app, target = board
    home = await _project(client, db_uri)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        target, actor_user_id=ALICE, changes={"board_readers": [home]}
    )
    worker = await _create(client, home, "Worker")
    plain = await _create(client, target, "Plain")
    agent = _agent_in(db_uri, home)
    source_id = agent[ORCHESTRATION_SOURCE_HEADER]
    SqlAlchemyConversationStore(db_uri).set_labels(source_id, {PROJECT_IDENTITY_LABEL_KEY: worker})
    identities = app.state.factory.identities
    assert identities.set_active_session(home, worker, source_id)

    edited = await client.patch(
        _url(target, f"/{plain}"), json={"instructions": "From a neighbour."}, headers=agent
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["instructions"] == "From a neighbour."

    replacement = _agent_in(db_uri, home)[ORCHESTRATION_SOURCE_HEADER]
    assert identities.set_active_session(home, worker, replacement)
    refused = await client.patch(
        _url(target, f"/{plain}"), json={"instructions": "Stale."}, headers=agent
    )
    assert refused.status_code == 403, refused.text
    assert "source role binding is no longer current" in refused.text


async def test_retired_identities_start_no_sessions_and_the_router_has_a_default(
    board: Any, db_uri: str
) -> None:
    client, app, project_id = board
    pm, qa = await _create(client, project_id, "PM"), await _create(client, project_id, "QA")
    routed = await client.put(_router_url(project_id), json={"identity_id": qa}, headers=AS_ALICE)
    assert routed.status_code == 200 and routed.json() == {
        "object": "project.router",
        "identity_id": qa,
        "chosen": True,
    }
    retire = {"reason": "Shipped"}
    busy = await client.post(_url(project_id, f"/{qa}/retire"), json=retire, headers=AS_ALICE)
    assert busy.status_code == 409
    lead = await client.post(_url(project_id, f"/{LEAD}/retire"), json=retire, headers=AS_ALICE)
    assert lead.status_code == 400
    retired = await client.post(_url(project_id, f"/{pm}/retire"), json=retire, headers=AS_ALICE)
    assert retired.status_code == 200 and retired.json()["retired"]["reason"] == "Shipped"
    to_retired = await client.put(
        _router_url(project_id), json={"identity_id": pm}, headers=AS_ALICE
    )
    assert to_retired.status_code == 400
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    with pytest.raises(OmnigentError) as caught:
        app.state.factory.identity_session_fields(project, pm, explicit=())
    assert caught.value.code == ErrorCode.INVALID_INPUT
    restored = await client.post(_url(project_id, f"/{pm}/restore"), headers=AS_ALICE)
    assert restored.status_code == 200 and restored.json()["retired"] is None

    # Deleting the router returns routing to the retained Lead.
    assert (await client.delete(_url(project_id, f"/{qa}"), headers=AS_ALICE)).status_code == 200
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["router_identity_id"] == LEAD
    refused = await client.delete(_url(project_id, f"/{LEAD}"), headers=AS_ALICE)
    assert refused.status_code == 409, refused.text
    listing = await client.get(_url(project_id), headers=AS_ALICE)
    assert listing.status_code == 200, listing.text
    assert listing.json()["router_identity_id"] == LEAD
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None and app.state.factory.project_active(project)
    default = await client.put(
        _router_url(project_id), json={"identity_id": None}, headers=AS_ALICE
    )
    assert default.status_code == 200 and default.json()["identity_id"] == LEAD
    unknown = {"identity_id": uuid.uuid4().hex}
    assert (
        await client.put(_router_url(project_id), json=unknown, headers=AS_ALICE)
    ).status_code == 404
    pages = await client.get(_url(project_id), params={"limit": 1}, headers=AS_ALICE)
    assert pages.json()["next_cursor"] and pages.json()["router_identity_id"] == LEAD


async def test_an_owner_or_manager_in_person_chooses_the_reviewer(board: Any, db_uri: str) -> None:
    client, _app, project_id = board
    url = f"/v1/projects/{project_id}/factory/reviewer"
    checker = await _create(client, project_id, "Checker")
    other = await _create(client, project_id, "Other")
    _share(db_uri, project_id, LEVEL_MANAGE)
    for headers in (_from_agent(db_uri, ALICE), _token_only(ALICE)):
        refused = await client.put(url, json={"identity_id": checker}, headers=headers)
        assert refused.status_code == 403, refused.text
    chosen = await client.put(url, json={"identity_id": checker}, headers=AS_BOB)
    assert chosen.status_code == 200
    assert chosen.json() == {
        "object": "project.reviewer",
        "identity_id": checker,
        "identity_ids": [checker],
    }
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_id"] == checker
    assert listing["reviewer_identity_ids"] == [checker]
    assert [entry["reviewer"] for entry in listing["data"] if entry["id"] == checker] == [True]
    # It must be an identity of the project that isn't retired, and it can't be retired.
    unknown = await client.put(url, json={"identity_id": uuid.uuid4().hex}, headers=AS_ALICE)
    assert unknown.status_code == 404
    retire = {"reason": "Done"}
    busy = await client.post(_url(project_id, f"/{checker}/retire"), json=retire, headers=AS_ALICE)
    assert busy.status_code == 409
    retired = await client.post(
        _url(project_id, f"/{other}/retire"), json=retire, headers=AS_ALICE
    )
    assert retired.status_code == 200
    to_retired = await client.put(url, json={"identity_id": other}, headers=AS_ALICE)
    assert to_retired.status_code == 400
    # A Manager in person may rename it, but an agent may not. Deleting it, or
    # choosing none, clears the choice.
    renamed = await client.patch(
        _url(project_id, f"/{checker}"), json={"name": "Approver"}, headers=AS_BOB
    )
    assert renamed.status_code == 200, renamed.text
    by_agent = await client.patch(
        _url(project_id, f"/{checker}"), json={"name": "Taken"}, headers=_from_agent(db_uri, BOB)
    )
    assert by_agent.status_code == 403, by_agent.text
    assert (
        await client.delete(_url(project_id, f"/{checker}"), headers=AS_ALICE)
    ).status_code == 200
    assert (await client.get(_url(project_id), headers=AS_ALICE)).json()[
        "reviewer_identity_id"
    ] is None
    cleared = await client.put(url, json={"identity_id": None}, headers=AS_ALICE)
    assert cleared.status_code == 200 and cleared.json()["identity_id"] is None


async def test_reviewer_repair_restores_review_relay_and_approval_authority(
    board: Any, db_uri: str
) -> None:
    """A Reviewer-named role stays digest-only and unauthorized until the owner binds it."""
    client, app, project_id = board
    reviewer_id, other_id, engineer_id = [
        await _create(client, project_id, name) for name in ("Reviewer", "Other", "Engineer")
    ]
    conversations = SqlAlchemyConversationStore(db_uri)
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)

    def role_session(identity_id: str) -> tuple[dict[str, str], str]:
        headers = _from_agent(db_uri, ALICE)
        session_id = headers[ORCHESTRATION_SOURCE_HEADER]
        conversations.set_conversation_project(session_id, project_id)
        conversations.set_labels(session_id, {PROJECT_IDENTITY_LABEL_KEY: identity_id})
        assert identity_store.set_active_session(project_id, identity_id, session_id)
        return headers, session_id

    reviewer, reviewer_session = role_session(reviewer_id)
    other, _other_session = role_session(other_id)
    engineer, engineer_session = role_session(engineer_id)
    tickets_url = f"/v1/projects/{project_id}/tickets"
    created = await client.post(tickets_url, json={"title": "Review the repair"}, headers=AS_ALICE)
    assert created.status_code == 200, created.text
    ticket_id = created.json()["id"]
    linked = await client.put(
        f"{tickets_url}/{ticket_id}/sessions/{engineer_session}", json={}, headers=AS_ALICE
    )
    assert linked.status_code == 200, linked.text
    for event in app.state.factory.tickets.list_events(project_id, ticket_id, limit=100).items:
        app.state.factory.tickets.set_notification_state(
            event, NOTIFICATION_QUEUED, expected=NOTIFICATION_PENDING
        )

    delivered: list[tuple[str, str | None, str]] = []

    async def deliver(session: Any, text: str, **options: Any) -> bool:
        delivered.append((session.id, options["automatic"], text))
        return True

    worker = notifications.FactoryNotifications(app.state.factory, deliver)
    ticket_url = f"{tickets_url}/{ticket_id}"
    moved = await client.patch(ticket_url, json={"stage_id": "review"}, headers=engineer)
    assert moved.status_code == 200, moved.text
    await worker.run_pass()
    move_event = app.state.factory.tickets.latest_event(project_id, ticket_id, "updated")
    assert move_event is not None
    assert move_event.notification_state == NOTIFICATION_SKIPPED
    assert delivered == []

    verdict = await client.post(
        f"{ticket_url}/comments", json={"text": "Looks good."}, headers=reviewer
    )
    assert verdict.status_code == 200, verdict.text
    await worker.run_pass()
    verdict_event = app.state.factory.tickets.latest_event(project_id, ticket_id, "comment")
    assert verdict_event is not None
    assert verdict_event.notification_state == NOTIFICATION_SKIPPED
    refused = await client.patch(
        ticket_url,
        json={"add_labels": [{"key": "approved", "value": "a" * 40}]},
        headers=reviewer,
    )
    assert refused.status_code == 403, refused.text

    reviewer_url = f"/v1/projects/{project_id}/factory/reviewer"
    chosen = await client.put(reviewer_url, json={"identity_ids": [reviewer_id]}, headers=AS_ALICE)
    assert chosen.status_code == 200, chosen.text
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_ids"] == [reviewer_id]
    assert {item["id"] for item in listing["data"] if item["reviewer"]} == {reviewer_id}

    delivered.clear()
    assert (
        await client.patch(ticket_url, json={"stage_id": "open"}, headers=engineer)
    ).status_code == 200
    assert (
        await client.patch(ticket_url, json={"stage_id": "review"}, headers=engineer)
    ).status_code == 200
    await worker.run_pass()
    assert len(delivered) == 1
    assert delivered[0][:2] == (reviewer_session, "ticket_update")

    delivered.clear()
    verdict = await client.post(
        f"{ticket_url}/comments", json={"text": "Approved after repair."}, headers=reviewer
    )
    assert verdict.status_code == 200, verdict.text
    await worker.run_pass()
    assert len(delivered) == 1
    assert delivered[0][0] == engineer_session
    assert "Approved after repair." in delivered[0][2]
    approved = await client.patch(
        ticket_url,
        json={"add_labels": [{"key": "approved", "value": "b" * 40}]},
        headers=reviewer,
    )
    assert approved.status_code == 200, approved.text
    still_refused = await client.patch(
        ticket_url,
        json={"add_labels": [{"key": "approved", "value": "c" * 40}]},
        headers=other,
    )
    assert still_refused.status_code == 403, still_refused.text
    kept = await client.get(ticket_url, headers=AS_ALICE)
    assert kept.status_code == 200, kept.text
    assert {label["key"]: label["value"] for label in kept.json()["labels"]}["approved"] == (
        "b" * 40
    )

    disabled = await client.put(
        f"/v1/projects/{project_id}/factory", json={"enabled": False}, headers=AS_ALICE
    )
    assert disabled.status_code == 200, disabled.text
    assert (await client.get(_url(project_id), headers=AS_ALICE)).status_code == 404
    assert (
        await client.put(reviewer_url, json={"identity_ids": [other_id]}, headers=AS_ALICE)
    ).status_code == 404


def _reviewer_url(project_id: str) -> str:
    return f"/v1/projects/{project_id}/factory/reviewer"


def _stored_reviewers(db_uri: str, project_id: str) -> object:
    """The reviewer setting as the project's config stores it."""
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    return project_settings.factory_settings(project.config).get(REVIEWER_SETTING)


async def test_an_owner_or_manager_lists_up_to_five_current_identities_as_reviewers(
    board: Any, db_uri: str
) -> None:
    client, _app, project_id = board
    url = _reviewer_url(project_id)
    ids = [
        await _create(client, project_id, f"Reviewer {n}")
        for n in range(REVIEWER_IDENTITY_MAX + 1)
    ]
    first, second = ids[:2]
    both = {"identity_ids": [first, second]}
    for level in (LEVEL_READ, LEVEL_EDIT):
        _share(db_uri, project_id, level)
        refused = await client.put(url, json=both, headers=AS_BOB)
        assert refused.status_code == 403, refused.text
    for headers in (_from_agent(db_uri, ALICE), _token_only(ALICE)):
        refused = await client.put(url, json=both, headers=headers)
        assert refused.status_code == 403, refused.text
    assert _stored_reviewers(db_uri, project_id) is None
    _share(db_uri, project_id, LEVEL_MANAGE)
    chosen = await client.put(url, json=both, headers=AS_BOB)
    assert chosen.status_code == 200, chosen.text
    assert chosen.json() == {
        "object": "project.reviewer",
        "identity_id": first,
        "identity_ids": [first, second],
    }
    listing = (await client.get(_url(project_id), headers=AS_BOB)).json()
    assert listing["reviewer_identity_id"] == first
    assert listing["reviewer_identity_ids"] == [first, second]
    assert {entry["id"] for entry in listing["data"] if entry["reviewer"]} == {first, second}
    shown = await client.get(_url(project_id, f"/{second}"), headers=AS_BOB)
    assert shown.json()["reviewer"] is True
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
    revoked = await client.put(url, json={"identity_ids": [first]}, headers=AS_BOB)
    assert revoked.status_code == 404, revoked.text
    assert (await client.get(_url(project_id), headers=AS_ALICE)).json()[
        "reviewer_identity_ids"
    ] == [first, second]
    # Each list is checked as a whole, and a refused one leaves the stored list alone.
    retired = await _create(client, project_id, "Retired")
    retire = {"reason": "Done"}
    assert (
        await client.post(_url(project_id, f"/{retired}/retire"), json=retire, headers=AS_ALICE)
    ).status_code == 200
    for body, status, message in (
        ({"identity_ids": ids}, 400, f"at most {REVIEWER_IDENTITY_MAX} reviewers"),
        ({"identity_ids": [first, first]}, 400, "the same identity twice"),
        # The Lead's id in the API and its stored id name the same identity.
        ({"identity_ids": [LEAD, LEAD_IDENTITY_UUID]}, 400, "the same identity twice"),
        ({"identity_ids": [first, uuid.uuid4().hex]}, 404, "Identity not found"),
        ({"identity_ids": [first, "not-an-id"]}, 404, "Identity not found"),
        ({"identity_ids": [first, retired]}, 400, "A retired identity can't review changes"),
        ({"identity_ids": [*ids, retired]}, 422, ""),
        ({"identity_id": first, "identity_ids": [first]}, 422, ""),
        ({}, 422, ""),
    ):
        refused = await client.put(url, json=body, headers=AS_ALICE)
        assert refused.status_code == status, (body, refused.text)
        assert message in refused.text, (body, refused.text)
        listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
        assert listing["reviewer_identity_ids"] == [first, second]
    # A listed reviewer can't be retired until it's off the list.
    busy = await client.post(_url(project_id, f"/{second}/retire"), json=retire, headers=AS_ALICE)
    assert busy.status_code == 409, busy.text
    # The locked settings write applies the same narrow Manager rule as the route.
    _share(db_uri, project_id, LEVEL_MANAGE)
    managed = SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id,
        actor_user_id=BOB,
        actor_level=LEVEL_MANAGE,
        changes={
            REVIEWER_SETTING: first,
            EXTRA_REVIEWERS_SETTING: {"first": first, "ids": [ids[2]]},
        },
    )
    assert managed is not None
    # An empty list leaves approving to the owner alone.
    cleared = await client.put(url, json={"identity_ids": []}, headers=AS_ALICE)
    assert cleared.json() == {
        "object": "project.reviewer",
        "identity_id": None,
        "identity_ids": [],
    }
    assert _stored_reviewers(db_uri, project_id) is None


async def test_people_choose_agent_created_reviewers_and_keep_live_access(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, app, project_id = board
    url = _reviewer_url(project_id)
    person_created = await _create(client, project_id, "Person-created reviewer")
    agent_headers = _from_agent(db_uri, ALICE)
    created = await client.post(
        _url(project_id), json={"name": "Agent-created reviewer"}, headers=agent_headers
    )
    assert created.status_code == 200, created.text
    await _remove_creation_session(client, created.json())
    agent_created = created.json()["id"]
    _share(db_uri, project_id, LEVEL_MANAGE)

    chosen = await client.put(
        url,
        json={"identity_ids": [person_created, agent_created]},
        headers=AS_ALICE,
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["identity_ids"] == [person_created, agent_created]
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_ids"] == [person_created, agent_created]
    listed_extra = next(entry for entry in listing["data"] if entry["id"] == agent_created)
    assert listed_extra["created_by_session_id"] == agent_headers[ORCHESTRATION_SOURCE_HEADER]
    refused = await client.patch(
        _url(project_id, f"/{agent_created}"),
        json={"instructions": "Changed"},
        headers=agent_headers,
    )
    assert refused.status_code == 403, refused.text
    assert "Only a Manager in person can edit one of the project's reviewers" in refused.text

    unrelated = await _create(client, project_id, "Unrelated role")
    routed = await client.put(
        _router_url(project_id), json={"identity_id": person_created}, headers=AS_ALICE
    )
    assert routed.status_code == 200, routed.text
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_ids"] == [person_created, agent_created]
    for action, payload in (("retire", {"reason": "Done"}), ("restore", {})):
        changed = await client.post(
            _url(project_id, f"/{unrelated}/{action}"), json=payload, headers=AS_ALICE
        )
        assert changed.status_code == 200, changed.text
        listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
        assert listing["reviewer_identity_ids"] == [person_created, agent_created]

    chosen = await client.put(
        url,
        json={"identity_ids": [agent_created, person_created]},
        headers=AS_BOB,
    )
    assert chosen.status_code == 200, chosen.text
    assert chosen.json()["identity_ids"] == [agent_created, person_created]

    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    original_update = app.state.factory.settings.update

    def revoke_then_update(*args: Any, **kwargs: Any) -> Any:
        SqlProjectShareProvider(db_uri).revoke(project, BOB, actor=ALICE)
        return original_update(*args, **kwargs)

    monkeypatch.setattr(app.state.factory.settings, "update", revoke_then_update)
    revoked = await client.put(url, json={"identity_ids": [person_created]}, headers=AS_BOB)
    assert revoked.status_code == 404, revoked.text
    assert _stored_reviewers(db_uri, project_id) == agent_created


async def test_a_single_stored_reviewer_reads_as_a_list_of_one(
    board: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _app, project_id = board
    url = _reviewer_url(project_id)
    checker = await _create(client, project_id, "Checker")
    other = await _create(client, project_id, "Other")
    _choose_reviewer(db_uri, project_id, checker, monkeypatch)
    assert _stored_reviewers(db_uri, project_id) == checker
    listing = (await client.get(_url(project_id), headers=AS_ALICE)).json()
    assert listing["reviewer_identity_id"] == checker
    assert listing["reviewer_identity_ids"] == [checker]
    assert [entry["id"] for entry in listing["data"] if entry["reviewer"]] == [checker]
    # One reviewer, however it's sent, is stored as a plain id, which servers that
    # allow only one reviewer still read.
    for body in ({"identity_id": other}, {"identity_ids": [other]}):
        chosen = await client.put(url, json=body, headers=AS_ALICE)
        assert chosen.json() == {
            "object": "project.reviewer",
            "identity_id": other,
            "identity_ids": [other],
        }
        assert _stored_reviewers(db_uri, project_id) == other
    listed = await client.put(url, json={"identity_ids": [other, checker]}, headers=AS_ALICE)
    assert listed.status_code == 200, listed.text
    assert _stored_reviewers(db_uri, project_id) == other
    # Deleting reviewers takes them off the list, back to a plain id, then to none.
    for identity_id, left in ((other, checker), (checker, None)):
        deleted = await client.delete(_url(project_id, f"/{identity_id}"), headers=AS_ALICE)
        assert deleted.status_code == 200, deleted.text
        assert _stored_reviewers(db_uri, project_id) == left


def _claude_native_agent(app: Any, tmp_path: Path) -> str:
    """A stored agent named "role" that runs on claude-native."""
    agent_id = uuid.uuid4().hex
    bundle = f"{agent_id}/bundle"
    LocalArtifactStore(str(tmp_path / "artifacts")).put(
        bundle,
        bundle_files(
            {
                "config.yaml": (
                    b"spec_version: 1\nname: role\n"
                    b"executor:\n  config:\n    harness: claude-native\n"
                )
            }
        ),
    )
    app.state.factory.agent_store.create(agent_id, "role", bundle)
    return agent_id


def _resolved_role_creates(
    app: Any, db_uri: str, project_id: str, monkeypatch: pytest.MonkeyPatch
) -> list[ProjectSessionCreateRequest]:
    """Each role start's create request as the server resolves it, recorded without a host."""
    resolved: list[ProjectSessionCreateRequest] = []

    async def create_on_host(request: Any, user_id: str, body: Any, **kwargs: Any) -> Any:
        # Exercise real default validation without introducing a host transport fixture.
        result = await resolve_project_session_create(
            body=body,
            user_id=user_id,
            project_store=SqlAlchemyProjectStore(db_uri),
            factory=app.state.factory,
            source_session_id=kwargs.get("identity_source"),
        )
        resolved.append(result.body)
        return SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=result.body.agent_id,
            project_id=project_id,
            workspace=result.body.workspace,
            labels={PROJECT_IDENTITY_LABEL_KEY: kwargs["role_session"].identity_id},
        )

    monkeypatch.setattr(app.state, "session_create", create_on_host)
    return resolved


async def test_a_project_created_with_launch_settings_starts_its_lead_on_them(
    board: Any, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Create, opt in and start the Lead, as the web's new-project helper does."""
    client, app, _board_project = board
    agent_id = _claude_native_agent(app, tmp_path)
    created = await client.post(
        "/v1/projects",
        json={
            "name": "Garden",
            "config": {
                "host_id": "saved-host",
                "workspace": "/work/garden",
                "agent_id": agent_id,
                "harness": "claude-native",
                "model": "project-model",
                "effort": "high",
                "permission_mode": "plan",
            },
            "factory_enabled": True,
        },
        headers=AS_ALICE,
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    enabled = await client.put(
        f"/v1/projects/{project_id}/factory", json={"enabled": True}, headers=AS_ALICE
    )
    assert enabled.status_code == 200, enabled.text
    resolved = _resolved_role_creates(app, db_uri, project_id, monkeypatch)

    started = await client.post(_url(project_id, f"/{LEAD}/session"), headers=AS_ALICE)
    assert started.status_code == 200, started.text
    lead = app.state.factory.identities.get_identity(project_id, LEAD_IDENTITY_UUID)
    assert lead is not None and lead.agent_id not in (None, agent_id)
    [body] = resolved
    assert body.agent_id == lead.agent_id
    assert (body.host_id, body.workspace) == ("saved-host", "/work/garden")
    assert (body.model_override, body.reasoning_effort) == ("project-model", "high")
    assert (body.harness_override, body.permission_mode) == ("claude-native", "plan")


async def test_identity_start_inherits_project_launch_defaults(
    board: Any, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, app, project_id = board
    agent_id = _claude_native_agent(app, tmp_path)
    projects = SqlAlchemyProjectStore(db_uri)
    projects.update(
        project_id,
        user_id=ALICE,
        config={
            "agent_id": agent_id,
            "host_id": "saved-host",
            "workspace": "/work/project",
            "base_branch": "release",
            "use_worktree": False,
            "model": "project-model",
            "effort": "high",
        },
    )
    identity_id = await _create(
        client,
        project_id,
        "Reviewer",
        session_overrides={"use_worktree": True, "model": "identity-model"},
    )
    resolved = _resolved_role_creates(app, db_uri, project_id, monkeypatch)
    started = await client.post(_url(project_id, f"/{identity_id}/session"), headers=AS_ALICE)
    assert started.status_code == 200, started.text
    assert started.json()["created"] is True
    inherited = resolved[0]
    # The role got its own agent at creation, a copy of the project's default.
    stored = app.state.factory.identities.get_identity(project_id, identity_id)
    assert stored is not None and stored.agent_id is not None and stored.agent_id != agent_id
    minted = app.state.factory.agent_store.get_for_factory(stored.agent_id)
    assert minted is not None and minted.name == "role"
    assert (inherited.agent_id, inherited.host_id, inherited.workspace) == (
        stored.agent_id,
        "saved-host",
        "/work/project",
    )
    assert inherited.git is not None and inherited.git.base_branch == "release"
    assert inherited.git.branch_name.startswith("worktree-")
    assert len(bytes.fromhex(inherited.git.branch_name.removeprefix("worktree-"))) == 6
    assert (inherited.model_override, inherited.reasoning_effort) == ("identity-model", "high")

    # The create fake persists a different id, so release its claim before checking defaults.
    assert app.state.factory.identities.set_active_session(project_id, identity_id, None)
    explicit = await resolve_project_session_create(
        body=ProjectSessionCreateRequest(
            project_id=project_id,
            project_identity_id=identity_id,
            host_id="request-host",
            workspace="/work/request",
            git=None,
            model_override="request-model",
        ),
        user_id=ALICE,
        project_store=projects,
        factory=app.state.factory,
    )
    assert (explicit.body.host_id, explicit.body.workspace, explicit.body.git) == (
        "request-host",
        "/work/request",
        None,
    )
    assert explicit.body.model_override == "request-model"

    project = projects.get(project_id, user_id=ALICE)
    assert project is not None
    projects.update(
        project_id, user_id=ALICE, config={**project.config, "permission_mode": ["default"]}
    )
    started = await client.post(_url(project_id, f"/{identity_id}/session"), headers=AS_ALICE)
    assert started.status_code == 200, started.text
    assert resolved[-1].permission_mode is None

    assert app.state.factory.identities.set_active_session(project_id, identity_id, None)
    projects.update(
        project_id,
        user_id=ALICE,
        config={**project.config, "harness": "claude-native", "permission_mode": ["default"]},
    )
    refused = await client.post(_url(project_id, f"/{identity_id}/session"), headers=AS_ALICE)
    assert refused.status_code == 400, refused.text
    assert "permission_mode must be a string or null" in refused.json()["error"]["message"]


async def test_the_service_rechecks_levels_for_callers_that_skip_the_routes(
    board: Any, db_uri: str
) -> None:
    from omnigent.factory import identities

    _client, app, project_id = board
    factory = app.state.factory
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    # The owner holds MANAGE, like a Manager; only projects.user_id tells them apart.
    agent_of_owner = FactoryCaller(ALICE, project, LEVEL_MANAGE, uuid.uuid4().hex)
    for caller, call in (
        (FactoryCaller("bob@example.com", project, LEVEL_EDIT), identities.create_identity),
        (FactoryCaller(None, project, LEVEL_MANAGE), identities.create_identity),
        (FactoryCaller(BOB, project, LEVEL_EDIT), identities.delete_identity),
        (FactoryCaller(None, project, LEVEL_MANAGE), identities.restore_identity),
        (agent_of_owner, identities.restore_identity),
        (agent_of_owner, identities.set_router),
        (
            FactoryCaller(
                ALICE,
                project,
                LEVEL_MANAGE,
                uuid.uuid4().hex,
                level_cap=LEVEL_MANAGE,
            ),
            identities.set_reviewer,
        ),
        (
            FactoryCaller(ALICE, project, LEVEL_MANAGE, level_cap=LEVEL_MANAGE),
            identities.set_reviewer,
        ),
    ):
        argument = {"name": "X"} if call is identities.create_identity else {}
        positional = () if argument else (LEAD,)
        with pytest.raises(OmnigentError) as caught:
            call(factory, caller, *positional, **argument)
        assert caught.value.code == ErrorCode.FORBIDDEN, (caller, call)


async def test_a_manager_in_person_takes_identity_lifecycle_actions(
    board: Any, db_uri: str
) -> None:
    """Managers can manage lifecycle and routing, without changing the Lead witness."""
    from omnigent.factory import identities

    _client, app, project_id = board
    factory = app.state.factory
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    _share(db_uri, project_id, LEVEL_MANAGE)
    manager = FactoryCaller(BOB, project, LEVEL_MANAGE)
    owner = FactoryCaller(ALICE, project, LEVEL_MANAGE)
    assert factory.project_level(project, BOB) == factory.project_level(project, ALICE)
    qa = identities.create_identity(factory, manager, name="QA")["id"]
    for call, kwargs in (
        (identities.retire_identity, {"reason": "Done"}),
        (identities.restore_identity, {}),
        (identities.set_router, {}),
        (identities.delete_identity, {}),
    ):
        call(factory, manager, qa, **kwargs)
    assert identities.get_identity(factory, owner, LEAD)["is_lead"]


@pytest.mark.parametrize("key", list(LAUNCH_OVERRIDES))
async def test_a_manager_is_refused_each_launch_override_the_owner_sets(
    board: Any, db_uri: str, key: str
) -> None:
    """The launch overrides are owner-only by projects.user_id, so a Manager's MANAGE
    never sets, changes or clears one, on a new identity or an existing one."""
    client, _, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    value, other = LAUNCH_OVERRIDES[key]
    overrides = {key: value}
    created = await client.post(
        _url(project_id), json={"name": "PM", "session_overrides": overrides}, headers=AS_BOB
    )
    assert created.status_code == 403, created.text
    pm = await _create(client, project_id, "PM")
    url = _url(project_id, f"/{pm}")
    edited = await client.patch(url, json={"session_overrides": overrides}, headers=AS_BOB)
    assert edited.status_code == 403, edited.text

    owned = await client.patch(url, json={"session_overrides": overrides}, headers=AS_ALICE)
    assert owned.status_code == 200, owned.text
    assert owned.json()["session_overrides"] == overrides
    assert owned.json()["owner_set"] == [key]
    refused = await client.patch(url, json={"session_overrides": {key: other}}, headers=AS_BOB)
    assert refused.status_code == 403, refused.text
    # The Manager's own keys still change alongside it, leaving it as the owner set it.
    # The Manager never sees the owner's value, only that it is set.
    kept = {**overrides, **MANAGER_OVERRIDES}
    managed = await client.patch(url, json={"session_overrides": kept}, headers=AS_BOB)
    assert managed.status_code == 200, managed.text
    assert managed.json()["session_overrides"] == MANAGER_OVERRIDES
    assert managed.json()["owner_set"] == [key]
    owner_view = await client.get(url, headers=AS_ALICE)
    assert owner_view.json()["session_overrides"] == kept
    omitted = await client.patch(url, json={"session_overrides": {}}, headers=AS_BOB)
    assert omitted.status_code == 200 and omitted.json()["session_overrides"] == {}
    owner_view = await client.get(url, headers=AS_ALICE)
    assert owner_view.json()["session_overrides"] == overrides
    cleared = await client.patch(url, json={"session_overrides": {}}, headers=AS_ALICE)
    assert cleared.status_code == 200 and cleared.json()["owner_set"] == []


@pytest.mark.parametrize("own_copies", [False, True], ids=["shared", "copies"])
async def test_listing_roles_reads_agents_once(
    board: Any, db_uri: str, tmp_path: Path, own_copies: bool
) -> None:
    """The Lead inherits the project agent. Each role chooses it or gets its own copy."""
    client, _app, project_id = board
    agent_id = _server_agent(db_uri, tmp_path)
    SqlAlchemyProjectStore(db_uri).update(project_id, user_id=ALICE, config={"agent_id": agent_id})
    selection = {} if own_copies else {"agent_id": agent_id}
    for name in ("First", "Second"):
        created = await client.post(
            _url(project_id), json={"name": name, **selection}, headers=AS_ALICE
        )
        assert created.status_code == 200, created.text

    with recorded_statements(db_uri) as captured:
        listed = await client.get(_url(project_id), headers=AS_ALICE)

    assert listed.status_code == 200, listed.text
    lead, *roles = listed.json()["data"]
    assert lead["is_lead"]
    assert {role["name"] for role in roles} == {"First", "Second"}
    assert all(role["agent_is_role_copy"] is own_copies for role in roles)
    assert len({role["agent_id"] for role in roles}) == (2 if own_copies else 1)
    assert len([statement for statement in captured if "FROM agents" in statement]) == 1
    assert not any("conversations.agent_id =" in sql for sql in captured)
    assert all(role["effective_harness"] == "claude-native" for role in roles)
    # The Lead follows the same project default as the roles.
    assert lead["effective_harness"] == "claude-native"


async def test_only_the_owner_and_the_owners_agents_see_owner_only_settings(
    board: Any, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anyone but the owner and the owner's agents gets no owner-only overrides and no
    agent reference, whatever their level, from the routes and the tools alike, and no
    option shows them. ``owner_set`` still names them for everyone."""
    client, _, project_id = board
    _with_tools(client, db_uri)
    agent_id = _server_agent(db_uri, tmp_path)
    overrides = {"permission_mode": "plan", "workspace": "/work/pm", "model": "m1"}
    created = await client.post(
        _url(project_id),
        json={"name": "Helper", "agent_id": agent_id, "session_overrides": overrides},
        headers=AS_ALICE,
    )
    assert created.status_code == 200, created.text
    owner_view = created.json()
    assert owner_view["agent_id"] == agent_id and owner_view["session_overrides"] == overrides
    assert owner_view["owner_set"] == ["agent_id", "permission_mode", "workspace"]
    # A chosen agent is the owner's pick, not the role's own copy.
    assert owner_view["agent_is_role_copy"] is False
    hidden = {key: value for key, value in owner_view.items() if key != "agent_id"}
    hidden["session_overrides"] = {"model": "m1"}
    url = _url(project_id, f"/{owner_view['id']}")
    session = _agent_in(db_uri, project_id, agent_id=agent_id)

    async def views(headers: dict[str, str], turn_user: str) -> list[dict[str, Any]]:
        """The role as *headers* reads it, and as a turn from *turn_user* lists it."""
        single = await client.get(url, headers=headers)
        assert single.status_code == 200, single.text
        listing = await client.get(_url(project_id), headers=headers)
        assert listing.status_code == 200, listing.text
        _as(db_uri, session, turn_user)
        failed, page = await _call(client, session, "identity_list")
        assert not failed, page
        assert next(item for item in page["data"] if item["id"] == owner_view["id"]) == owner_view
        return [
            single.json(),
            *(item for item in listing.json()["data"] if item["id"] == owner_view["id"]),
        ]

    for shown in await views(AS_ALICE, ALICE) + await views(_from_agent(db_uri, ALICE), ALICE):
        assert shown == owner_view
    for level in (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE):
        _share(db_uri, project_id, level)
        for shown in await views(AS_BOB, BOB) + await views(_from_agent(db_uri, BOB), BOB):
            assert shown == hidden, LEVEL_NAMES[level]
            assert shown["saved_permission_mode"] == "plan"
        asked = await client.get(url, params={"redact_owner_settings": False}, headers=AS_BOB)
        assert asked.status_code == 200 and asked.json() == hidden
        failed, output = await _call(client, session, "identity_list", redact_owner_settings=False)
        assert failed and "redact_owner_settings" in output, output

    # A Manager's writes answer without them too, and keep what the owner set.
    edited = await client.patch(url, json={"session_overrides": {"model": "m2"}}, headers=AS_BOB)
    assert edited.status_code == 200, edited.text
    assert "agent_id" not in edited.json()
    assert edited.json()["session_overrides"] == {"model": "m2"}
    for action, body in (("retire", {"reason": "Done"}), ("restore", {})):
        response = await client.post(url + "/" + action, json=body, headers=AS_BOB)
        assert response.status_code == 200, response.text
        assert "agent_id" not in response.json()
        assert response.json()["session_overrides"] == {"model": "m2"}
    owned = (await client.get(url, headers=AS_ALICE)).json()
    assert owned["agent_id"] == agent_id
    assert owned["session_overrides"] == {**overrides, "model": "m2"}

    local_headers = _from_agent(db_uri, ALICE)
    local_headers.pop("X-Forwarded-Email")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    local_app, _provider = _app(db_uri, tmp_path, "factory")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=local_app), base_url="http://test"
        ) as local_client:
            local_project = await local_client.post("/v1/projects", json={"name": "Local"})
            assert local_project.status_code == 200, local_project.text
            local_project_id = local_project.json()["id"]
            local_app.state.factory.settings.update(
                local_project_id, actor_user_id="local", changes={"enabled": True}
            )
            project = SqlAlchemyProjectStore(db_uri).get(local_project_id, user_id="local")
            assert project is not None
            SqlProjectShareProvider(db_uri).grant(project, ALICE, LEVEL_READ, actor="local")
            local_role = await local_client.post(
                _url(local_project_id),
                json={"name": "Helper", "session_overrides": {"workspace": "/work/local"}},
            )
            assert local_role.status_code == 200, local_role.text
            assert local_role.json()["session_overrides"] == {"workspace": "/work/local"}
            local_view = await local_client.get(
                _url(local_project_id, f"/{local_role.json()['id']}"), headers=local_headers
            )
            assert local_view.status_code == 200, local_view.text
            assert local_view.json()["session_overrides"] == {}
    finally:
        local_app.state.factory.close()


@pytest.mark.parametrize(
    "who",
    [
        "owner",
        "owner_agent",
        "manager",
        "manager_agent",
        "capped",
        "editor",
        "personal_manager",
        "unreadable",
    ],
)
async def test_a_team_projects_manager_in_person_reads_owner_only_settings_for_one_team_read(
    board: Any, db_uri: str, tmp_path: Path, who: str
) -> None:
    """Reads show the owner-only settings to the owner, the owner's agents and a team
    project's Manager in person, who reads the team once a request, never once a role.
    A team that can't be read still answers the read, as though the project were personal."""
    client, app, project_id = board
    agent_id = _server_agent(db_uri, tmp_path)
    overrides = {"workspace": "/work/pm", "model": "m1"}
    roles = [
        await _create(client, project_id, name, agent_id=agent_id, session_overrides=overrides)
        for name in ("PM", "QA")
    ]
    _share(db_uri, project_id, LEVEL_EDIT if who == "editor" else LEVEL_MANAGE)
    manager_agent, capped = _from_agent(db_uri, BOB), _from_agent(db_uri, BOB)
    SqlAlchemyConversationStore(db_uri).set_labels(
        capped[ORCHESTRATION_SOURCE_HEADER], {TURN_LEVEL_CAP_LABEL: str(LEVEL_EDIT)}
    )
    headers = {
        "owner": AS_ALICE,
        "owner_agent": _from_agent(db_uri, ALICE),
        "manager": AS_BOB,
        "manager_agent": manager_agent,
        "capped": capped,
        "editor": AS_BOB,
        "personal_manager": AS_BOB,
        "unreadable": AS_BOB,
    }[who]
    calls = team_hook(
        app.state.factory,
        None if who == "personal_manager" else TEAM,
        error=RuntimeError("teams unavailable") if who == "unreadable" else None,
    )
    record_project_team(db_uri, project_id, None if who == "personal_manager" else "team-a")
    single = await client.get(_url(project_id, f"/{roles[0]}"), headers=headers)
    got = len(calls)
    listed = await client.get(_url(project_id), headers=headers)
    reads = (got, len(calls) - got)
    assert single.status_code == listed.status_code == 200, (single.text, listed.text)
    shown = who in ("owner", "owner_agent", "manager")
    views = [single.json(), *(row for row in listed.json()["data"] if row["id"] in roles)]
    assert len(views) == 3
    for view in views:
        assert view["session_overrides"] == (overrides if shown else {"model": "m1"})
        assert view.get("agent_id") == (agent_id if shown else None)
    # Team reads by the get, then by the list. A personal project's row answers without one.
    assert (
        reads
        == {
            "owner": (0, 0),
            "owner_agent": (0, 0),
            "manager": (1, 1),
            "manager_agent": (0, 0),
            "capped": (0, 0),
            "editor": (0, 0),
            "personal_manager": (0, 0),
            "unreadable": (1, 1),
        }[who]
    )


async def test_a_team_projects_manager_in_person_sets_and_clears_a_launch_override(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    """A team project's Manager in person sets, changes and clears a launch override and
    the agent, reading the team once for each write that names one, and never for an edit
    that doesn't. Their mode is checked against the owner's harness, which their write keeps.
    Their agent is refused, and a team that can't be read refuses the write."""
    client, app, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    calls = team_hook(app.state.factory, TEAM)
    record_project_team(db_uri, project_id, "team-a")
    key, (value, other) = "host_id", LAUNCH_OVERRIDES["host_id"]
    agent_id = _server_agent(db_uri, tmp_path)
    created = await client.post(
        _url(project_id),
        json={"name": "PM", "agent_id": agent_id, "session_overrides": {key: value}},
        headers=AS_BOB,
    )
    assert created.status_code == 200, created.text
    assert (created.json()["agent_id"], created.json()["session_overrides"]) == (
        agent_id,
        {key: value},
    )
    reads, url = {"create": len(calls)}, _url(project_id, f"/{created.json()['id']}")
    stored = app.state.factory.identities.get_identity

    async def patch(step: str, body: dict[str, Any], headers: dict[str, str] = AS_BOB) -> Any:
        calls.clear()
        response = await client.patch(url, json=body, headers=headers)
        reads[step] = len(calls)
        return response

    changed = await patch("change", {"session_overrides": {key: other}})
    assert changed.status_code == 200 and changed.json()["session_overrides"] == {key: other}
    tuned = await patch("tune", {"session_overrides": MANAGER_OVERRIDES})
    assert tuned.status_code == 200, tuned.text
    assert stored(project_id, created.json()["id"]).session_overrides == {
        key: other,
        **MANAGER_OVERRIDES,
    }
    agent = await patch("agent", {"session_overrides": {key: value}}, _from_agent(db_uri, BOB))
    assert agent.status_code == 403, agent.text
    # The agent runs Claude; the owner's Codex harness stays through a mode-only write.
    codex = {key: other, "harness": "codex-native"}
    owner = await client.patch(url, json={"session_overrides": codex}, headers=AS_ALICE)
    assert owner.status_code == 200, owner.text
    codex["permission_mode"] = "read-only"
    mode = await patch("mode", {"session_overrides": {"permission_mode": "read-only"}})
    assert mode.status_code == 200 and mode.json()["session_overrides"] == codex, mode.text
    plan = await patch("plan", {"session_overrides": {"permission_mode": "plan"}})
    assert plan.status_code == 400 and "'codex-native'" in plan.text, plan.text
    unset = await patch("unset", {"session_overrides": {"harness": None}})
    assert unset.status_code == 400 and "'claude-native'" in unset.text, unset.text
    assert stored(project_id, created.json()["id"]).session_overrides == codex
    cleared = await patch("clear", {"agent_id": None, "session_overrides": dict.fromkeys(codex)})
    assert cleared.status_code == 200, cleared.text
    assert (cleared.json()["agent_id"], cleared.json()["owner_set"]) == (None, [])
    calls = team_hook(app.state.factory, None, error=RuntimeError("teams unavailable"))
    unread = await patch("unreadable", {"session_overrides": {key: value}})
    assert unread.status_code == 503, unread.text
    assert stored(project_id, created.json()["id"]).session_overrides == {}
    # The store's test runs every owner-only key; the routes need only one.
    assert reads == {
        "create": 1,
        "change": 1,
        "tune": 0,
        "agent": 0,
        "mode": 1,
        "plan": 1,
        "unset": 1,
        "clear": 1,
        "unreadable": 1,
    }


async def test_a_team_projects_manager_chooses_a_project_or_server_agent_not_the_owners_own(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    """Only the owner gives a role one of the owner's personal agents, whether a Manager
    names it or copies it from another role. An echo of the owner's choice still saves, and
    a Manager's copy reads the team once where the owner's reads none."""
    client, app, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    calls = team_hook(app.state.factory, TEAM)
    record_project_team(db_uri, project_id, "team-a")
    executor = {
        "type": "omnigent",
        "config": {"harness": "claude-native", "permission_mode": "default"},
    }
    personal = (await create_test_agent(client, user=ALICE, executor=executor))["id"]
    server = _server_agent(db_uri, tmp_path)
    chosen, plain = (
        await _create(client, project_id, "PM", agent_id=personal),
        await _create(client, project_id, "QA"),
    )
    echoed = await client.patch(
        _url(project_id, f"/{chosen}"), json={"agent_id": personal}, headers=AS_BOB
    )
    assert echoed.status_code == 200, echoed.text
    refused = await client.patch(
        _url(project_id, f"/{plain}"), json={"agent_id": personal}, headers=AS_BOB
    )
    assert refused.status_code == 400 and PROJECT_OR_SERVER_AGENT in refused.text
    served = await client.patch(
        _url(project_id, f"/{plain}"), json={"agent_id": server}, headers=AS_BOB
    )
    assert served.status_code == 200, served.text
    placement = f"/v1/projects/{project_id}/factory/identities/{plain}/placement"
    copy = {
        "agent": {"from": "identity", "identity_id": chosen},
        "expected": dict.fromkeys(("host_id", "workspace", "use_worktree", "base_branch"))
        | {"agent_id": server},
    }
    calls.clear()
    copied = await client.put(placement, json=copy, headers=AS_BOB)
    reads = {"manager": len(calls)}
    assert copied.status_code == 422 and PROJECT_OR_SERVER_AGENT in copied.text
    assert app.state.factory.identities.get_identity(project_id, plain).agent_id == server
    calls.clear()
    owned = await client.put(placement, json=copy, headers=AS_ALICE)
    reads["owner"] = len(calls)
    assert owned.status_code == 200, owned.text
    assert app.state.factory.identities.get_identity(project_id, plain).agent_id == personal
    assert reads == {"manager": 1, "owner": 0}


async def test_a_manager_still_sets_model_effort_cost_control_and_subagent_routing(
    board: Any, db_uri: str
) -> None:
    client, _, project_id = board
    _share(db_uri, project_id, LEVEL_MANAGE)
    body = {"name": "PM", "session_overrides": MANAGER_OVERRIDES}
    created = await client.post(_url(project_id), json=body, headers=AS_BOB)
    assert created.status_code == 200, created.text
    assert created.json()["session_overrides"] == MANAGER_OVERRIDES


@pytest.mark.parametrize("legacy", [False, True])
async def test_agent_reference_patch_preserves_omitted_and_clears_explicit_null(
    board: Any, db_uri: str, tmp_path: Path, legacy: bool
) -> None:
    client, app, project_id = board
    agent_id = _server_agent(db_uri, tmp_path)
    selection = {"session_overrides": {"agent_id": agent_id}} if legacy else {"agent_id": agent_id}
    response = await client.post(
        _url(project_id), json={"name": "Builder", **selection}, headers=AS_ALICE
    )
    assert response.status_code == 200, response.text
    role = response.json()
    await _remove_creation_session(client, role)
    assert role["agent_id"] == agent_id and role["session_overrides"] == {}
    if legacy:
        store = SqlAlchemyProjectIdentityStore(db_uri)
        identity_key = (
            SqlProjectIdentity.workspace_id == current_workspace_id(),
            SqlProjectIdentity.project_id == project_id,
            SqlProjectIdentity.id == role["id"],
        )
        with store._engine.begin() as connection:
            connection.execute(
                sa.update(SqlProjectIdentity)
                .where(*identity_key)
                .values(agent_id=None, session_overrides=json.dumps({"agent_id": agent_id}))
            )
            stored_agent, overrides = connection.execute(
                sa.select(SqlProjectIdentity.agent_id, SqlProjectIdentity.session_overrides).where(
                    *identity_key
                )
            ).one()
            assert stored_agent is None
            assert json.loads(overrides) == {"agent_id": agent_id}
    project = app.state.factory.project(project_id)
    start = app.state.factory.identity_session_fields(project, role["id"], explicit=set())
    assert start.fields["agent_id"] == agent_id
    url = _url(project_id, f"/{role['id']}")
    _share(db_uri, project_id, LEVEL_MANAGE)
    preserved = await client.patch(url, json={"instructions": "Build carefully."}, headers=AS_BOB)
    assert preserved.status_code == 200 and "agent_id" not in preserved.json()
    assert preserved.json()["owner_set"] == ["agent_id"]
    assert (await client.get(url, headers=AS_ALICE)).json()["agent_id"] == agent_id
    for headers in (AS_BOB, _from_agent(db_uri, ALICE)):
        for selection in ({"agent_id": None}, {"session_overrides": {"agent_id": None}}):
            refused = await client.patch(url, json=selection, headers=headers)
            assert refused.status_code == 403, refused.text
    legacy_update = await client.patch(
        url, json={"session_overrides": {"agent_id": agent_id}}, headers=AS_ALICE
    )
    assert legacy_update.status_code == 200, legacy_update.text
    assert legacy_update.json()["agent_id"] == agent_id
    unsafe = await create_test_agent(
        client,
        user=ALICE,
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk", "permission_mode": "bypassPermissions"},
        },
    )
    refused = await client.patch(
        url, json={"session_overrides": {"agent_id": unsafe["id"]}}, headers=AS_ALICE
    )
    assert refused.status_code == 400, refused.text
    for method, target, body in (
        ("POST", _url(project_id), {"name": "Retired reference", "agent": agent_id}),
        ("PATCH", url, {"agent": agent_id}),
    ):
        rejected = await client.request(method, target, json=body, headers=AS_ALICE)
        assert rejected.status_code == 422, rejected.text
        assert any(
            error["loc"] == ["body", "agent"] and error["type"] == "extra_forbidden"
            for error in rejected.json()["detail"]
        )
    cleared = await client.patch(
        url, json={"agent_id": None, "session_overrides": {"agent_id": agent_id}}, headers=AS_ALICE
    )
    assert cleared.status_code == 200 and cleared.json()["agent_id"] is None
    assert cleared.json()["session_overrides"] == {}
    assert cleared.json()["instructions"] == "Build carefully."
    stored = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, role["id"])
    assert stored is not None and stored.agent_id is None


@pytest.mark.parametrize("actor", ["manager", "owner_agent"])
async def test_legacy_agent_echo_preserves_hidden_owner_settings(
    board: Any, db_uri: str, tmp_path: Path, actor: str
) -> None:
    client, app, project_id = board
    agent_id = _server_agent(db_uri, tmp_path)
    agent_headers = _from_agent(db_uri, ALICE)
    created = await client.post(_url(project_id), json={"name": "Helper"}, headers=agent_headers)
    assert created.status_code == 200, created.text
    role_id = created.json()["id"]
    store = app.state.factory.identities
    with store._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProjectIdentity)
            .where(
                SqlProjectIdentity.workspace_id == current_workspace_id(),
                SqlProjectIdentity.project_id == project_id,
                SqlProjectIdentity.id == role_id,
            )
            .values(
                agent_id=None,
                session_overrides=json.dumps({"agent_id": agent_id, "permission_mode": "plan"}),
            )
        )
    _share(db_uri, project_id, LEVEL_MANAGE)
    headers = AS_BOB if actor == "manager" else agent_headers
    url = _url(project_id, f"/{role_id}")
    owner = (await client.get(url, headers=AS_ALICE)).json()
    assert owner["agent_id"] == agent_id
    assert owner["session_overrides"] == {"agent_id": agent_id, "permission_mode": "plan"}
    assert owner["owner_set"] == ["agent_id", "permission_mode"]
    viewed = (await client.get(url, headers=headers)).json()
    assert viewed["owner_set"] == ["agent_id", "permission_mode"]
    if actor == "manager":
        assert "agent_id" not in viewed and viewed["session_overrides"] == {}
    else:
        assert viewed["agent_id"] == agent_id
        assert viewed["session_overrides"] == {"agent_id": agent_id, "permission_mode": "plan"}
    for overrides in (
        viewed["session_overrides"],
        {"agent_id": str(uuid.UUID(agent_id)), "model": "m1"},
    ):
        response = await client.patch(url, json={"session_overrides": overrides}, headers=headers)
        assert response.status_code == 200, response.text
        stored = store.get_identity(project_id, role_id)
        assert stored is not None and stored.agent_id == agent_id
        assert stored.session_overrides["permission_mode"] == "plan"
        assert stored.session_overrides.get("model") == overrides.get("model")
        assert "agent_id" not in stored.session_overrides
        with store._engine.connect() as connection:
            saved_agent, saved_overrides = connection.execute(
                sa.select(SqlProjectIdentity.agent_id, SqlProjectIdentity.session_overrides).where(
                    SqlProjectIdentity.workspace_id == current_workspace_id(),
                    SqlProjectIdentity.project_id == project_id,
                    SqlProjectIdentity.id == role_id,
                )
            ).one()
        assert saved_agent == agent_id
        assert "agent_id" not in json.loads(saved_overrides)
    for value, status in ((None, 403), (uuid.uuid4().hex, 403), ("invalid", 400)):
        refused = await client.patch(
            url, json={"session_overrides": {"agent_id": value}}, headers=headers
        )
        assert refused.status_code == status, refused.text
        assert store.get_identity(project_id, role_id).agent_id == agent_id


class _NoSocket:
    async def send_text(self, data: str) -> None:
        """Unused: the host connection's frames go through its outbound queue."""


def _check_host_owners(app: Any, db_uri: str) -> None:
    """Give the create's host checks the host store, as a deployed server does, so they
    look up each host and its owner instead of only its connection."""
    app.state.host_store = HostStore(db_uri)


@contextlib.asynccontextmanager
async def _alice_host(
    app: Any,
    db_uri: str,
    *,
    host_id: str | None = None,
    fail_worktrees: int = 0,
    release_worktrees: asyncio.Event | None = None,
    removed_worktrees: list[Any] | None = None,
    cleanup_sessions: tuple[set[str], list[set[str]]] | None = None,
    received_frames: list[Any] | None = None,
    unconfirmed_runner_status: str | None = None,
) -> AsyncIterator[tuple[str, list[Any]]]:
    """A connected host of Alice's that answers stats, worktree changes and launches.

    :returns: The host's id and the worktree-create frames it receives.
    """
    host_id = host_id or uuid.uuid4().hex
    _check_host_owners(app, db_uri)
    HostStore(db_uri).upsert_on_connect(host_id, "alice-host", ALICE)
    hello = HostHelloFrame(
        version="0.1.0-test",
        frame_protocol_version=1,
        name="alice-host",
        capabilities=HOST_CAPABILITIES,
    )
    conn = app.state.host_registry.register(
        host_id=host_id, ws=_NoSocket(), hello=hello, owner=ALICE
    )
    worktrees: list[Any] = []

    async def answer() -> None:
        nonlocal fail_worktrees
        while (queued := await conn.outbound_queue.get()) is not None:
            frame = decode_host_frame(queued.data)
            if received_frames is not None:
                received_frames.append(frame)
            if isinstance(frame, HostStatFrame):
                pending, reply = conn.pending_stats, {"status": "ok", "exists": True}
                reply |= {"type": "directory", "canonical_path": frame.path, "error": None}
            elif isinstance(frame, HostCreateWorktreeFrame):
                worktrees.append(frame)
                if release_worktrees is not None:
                    await release_worktrees.wait()
                pending, reply = conn.pending_create_worktrees, {"status": "ok", "error": None}
                path = f"{frame.repo_path}-worktrees/{frame.branch_name.replace('/', '-')}"
                reply |= {"worktree_path": path, "workspace": None, "branch": frame.branch_name}
                if fail_worktrees:
                    fail_worktrees -= 1
                    reply = {"status": "error", "error": "Host worktree creation failed"}
            elif isinstance(frame, HostRemoveWorktreeFrame):
                if cleanup_sessions is not None:
                    live, snapshots = cleanup_sessions
                    snapshots.append(set(live))
                if removed_worktrees is not None:
                    removed_worktrees.append(frame)
                pending, reply = conn.pending_remove_worktrees, {"status": "ok", "error": None}
            elif isinstance(frame, HostStopRunnerFrame):
                pending, reply = (
                    conn.pending_stops,
                    {
                        "status": "stopped" if unconfirmed_runner_status is None else "failed",
                        "error": None
                        if unconfirmed_runner_status is None
                        else "Runner not tracked",
                    },
                )
            elif (
                isinstance(frame, HostRunnerStatusFrame) and unconfirmed_runner_status is not None
            ):
                pending, reply = conn.pending_runner_status, {"status": unconfirmed_runner_status}
            elif isinstance(frame, HostLaunchRunnerFrame):
                pending, reply = conn.pending_launches, {"status": "launched", "error": None}
            else:
                continue
            future = pending.pop(frame.request_id, None)
            if future is not None and not future.done():
                future.set_result(reply)

    task = asyncio.create_task(answer())
    try:
        yield host_id, worktrees
    finally:
        conn.outbound_queue.put_nowait(None)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=1.0)
        task.cancel()


async def _save_launch_defaults(
    client: httpx.AsyncClient, project_id: str, **config: Any
) -> dict[str, Any]:
    """Save *config* and an agent of Alice's as the project's launch defaults."""
    agent = await create_test_agent(
        client,
        name=f"agent-{uuid.uuid4().hex[:8]}",
        # Identities run only agents that keep approval.
        executor={
            "type": "omnigent",
            "config": {"harness": "claude-sdk", "permission_mode": "default"},
        },
        user=ALICE,
    )
    config = {"agent_id": agent["id"], "workspace": "/work/repo", **config}
    # None leaves a key unsaved, as a sandbox project saves no workspace.
    config = {key: value for key, value in config.items() if value is not None}
    saved = await client.patch(
        f"/v1/projects/{project_id}", json={"config": config}, headers=AS_ALICE
    )
    assert saved.status_code == 200, saved.text
    return config


async def _start(client: httpx.AsyncClient, project_id: str, identity_id: str) -> Any:
    started = await client.post(_url(project_id, f"/{identity_id}/session"), headers=AS_ALICE)
    assert started.status_code == 200, started.text
    assert started.json()["created"] is True
    return started.json()["session_id"]


@pytest.mark.parametrize("worktree_from", ["identity", "project"])
@pytest.mark.parametrize(
    "starts,fail_first",
    [(2, False), (1, True), (0, False), (-1, False), (-2, False)],
    ids=[
        "concurrent",
        "worktree-retry",
        "bind-loss",
        "finalization-failure",
        "archive-failure",
    ],
)
async def test_an_identity_start_runs_on_the_projects_saved_host(
    board: Any,
    db_uri: str,
    worktree_from: str,
    starts: int,
    fail_first: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Joined starts share a worktree; failure releases its runner, while a losing
    ready session keeps the owner's input, worktree and branch."""
    client, app, project_id = board
    bind_loss = starts in {0, -2}
    removed = []
    live: set[str] = set()
    cleanup_snapshots: list[set[str]] = []
    overrides = {"use_worktree": True} if worktree_from == "identity" else {}
    builder = await _create(client, project_id, "Builder", session_overrides=overrides)
    async with _alice_host(
        app,
        db_uri,
        fail_worktrees=int(fail_first),
        removed_worktrees=removed,
        cleanup_sessions=(live, cleanup_snapshots) if starts == -1 else None,
    ) as (host_id, worktrees):
        saved_git = (
            {"git": {"branch_name": "feature/project"}} if worktree_from == "project" else {}
        )
        await _save_launch_defaults(client, project_id, host_id=host_id, **saved_git)
        if starts <= 0:
            # Owner input and post-launch failures cross lifecycle boundaries a diff can miss.
            from omnigent.db.query_context import current_query_name
            from omnigent.server.routes import sessions as sessions_facade
            from omnigent.stores.conversation_store import (
                PROJECT_IDENTITY_LABEL_KEY,
                PROJECT_IDENTITY_PENDING_LABEL_KEY,
            )
            from tests.server.helpers import install_recording_runner

            monkeypatch.setattr(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0)
            created: set[str] = set()
            stream_done = asyncio.Event()

            class Heartbeats(httpx.AsyncByteStream):
                async def __aiter__(self):
                    yield b'data: {"type":"session.heartbeat"}\n\n'
                    await stream_done.wait()

            async def runner_answer(request):
                if request.method == "GET" and "/stream" in request.url.path:
                    return httpx.Response(
                        200, stream=Heartbeats(), headers={"content-type": "text/event-stream"}
                    )
                if request.method == "POST" and request.url.path == "/v1/sessions":
                    sid = json.loads(request.content)["session_id"]
                    live.add(sid)
                    created.add(sid)
                elif request.method == "DELETE":
                    live.discard(request.url.path.rsplit("/", 1)[-1])
                return httpx.Response(202, json={"queued": True})

            metrics_provider = reader = None
            if starts == -2:
                from opentelemetry import metrics
                from opentelemetry.sdk.metrics import MeterProvider
                from opentelemetry.sdk.metrics.export import InMemoryMetricReader

                reader = InMemoryMetricReader()
                metrics_provider = MeterProvider(metric_readers=[reader])
                monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "1")
                monkeypatch.setattr(metrics, "get_meter", metrics_provider.get_meter)
            runner = install_recording_runner(monkeypatch, runner_answer)
            store = SqlAlchemyConversationStore(db_uri)
            winner_id = None
            if bind_loss:
                winner = await client.post(
                    "/v1/sessions",
                    headers=AS_ALICE,
                    json={
                        "project_id": project_id,
                        "host_id": host_id,
                        "git": {"branch_name": "feature/winner"},
                    },
                )
                assert winner.status_code == 201, winner.text
                winner_id = winner.json()["id"]
                assert store.replace_label_if(
                    winner_id, PROJECT_IDENTITY_LABEL_KEY, expected=None, value=builder
                )
            identities = SqlAlchemyProjectIdentityStore(db_uri)
            paused, resume = threading.Event(), threading.Event()
            moved = False

            def change_finalization(_session, transaction):
                nonlocal moved
                operation = ".set_project_identity_session" if bind_loss else ".replace_label_if"
                if (
                    (current_query_name() or "").endswith(operation)
                    and not moved
                    and created
                    and transaction.parent is None
                ):
                    moved = True
                    if bind_loss:
                        paused.set()
                        assert resume.wait(15), "owner input never finished"
                        assert identities.set_active_session(
                            project_id, builder, winner_id, expected=None
                        )
                    else:
                        [candidate] = created
                        assert store.replace_label_if(
                            candidate,
                            PROJECT_IDENTITY_PENDING_LABEL_KEY,
                            expected="1",
                            value="abandoned",
                        )

            from sqlalchemy.exc import SQLAlchemyError

            from omnigent.db.utils import get_or_create_engine

            archive_failed = False

            def fail_archive(_conn, _cursor, statement, *_args):
                nonlocal archive_failed
                if (
                    starts == -2
                    and statement.lower().startswith("update conversations ")
                    and "archived" in statement.lower()
                ):
                    archive_failed = True
                    raise SQLAlchemyError("archive unavailable")

            engine = get_or_create_engine(db_uri)
            sa.event.listen(engine, "before_cursor_execute", fail_archive)
            sa.event.listen(sa.orm.Session, "after_transaction_create", change_finalization)
            task = asyncio.create_task(
                client.post(_url(project_id, f"/{builder}/session"), headers=AS_ALICE)
            )
            try:
                if bind_loss:
                    assert await asyncio.to_thread(paused.wait, 15), "candidate never reached bind"
                    [candidate] = created - {winner_id}
                    entered = await client.post(
                        f"/v1/sessions/{candidate}/events",
                        headers=AS_ALICE,
                        json={
                            "type": "message",
                            "data": {
                                "role": "user",
                                "content": [{"type": "input_text", "text": "Keep my work"}],
                            },
                        },
                    )
                    assert entered.status_code == 202, entered.text
                    resume.set()
                response = await task
                if starts == -1:
                    assert response.status_code == 409, response.text
                    [candidate] = created
                    assert store.get_conversation(candidate) is None
                    assert not live and len(removed) == 1
                    assert cleanup_snapshots == [set()]
                    assert removed[0].delete_branch is True
                else:
                    assert (
                        response.status_code == 200 and response.json()["session_id"] == winner_id
                    ), response.text
                    [candidate] = created - {winner_id}
                    kept = store.get_conversation(candidate)
                    assert kept is not None and kept.archived == (starts != -2)
                    assert kept.git_branch == worktrees[-1].branch_name
                    assert (
                        kept.workspace
                        == f"/work/repo-worktrees/{kept.git_branch.replace('/', '-')}"
                    )
                    items = await client.get(f"/v1/sessions/{candidate}/items", headers=AS_ALICE)
                    assert "Keep my work" in items.text
                    assert not store.get_conversation(winner_id).archived
                    if starts == -2:
                        assert archive_failed and live == created
                        assert reader is not None
                        data = reader.get_metrics_data()
                        assert data is not None
                        kept_count = sum(
                            point.value
                            for resource in data.resource_metrics
                            for scope in resource.scope_metrics
                            for metric in scope.metrics
                            if metric.name == "omnigent.planes.role_sessions.kept"
                            for point in metric.data.data_points
                        )
                        assert kept_count == 1
                    else:
                        await poll_until_async(lambda: live == {winner_id}, timeout_s=10)
                    assert len(worktrees) == 2 and not removed
            finally:
                resume.set()
                await task
                sa.event.remove(sa.orm.Session, "after_transaction_create", change_finalization)
                sa.event.remove(engine, "before_cursor_execute", fail_archive)
                stream_done.set()
                await runner.client.aclose()
                if metrics_provider is not None:
                    metrics_provider.shutdown()
            return
        if fail_first:
            failed = await client.post(_url(project_id, f"/{builder}/session"), headers=AS_ALICE)
            assert failed.status_code == 400, failed.text
            role = SqlAlchemyProjectIdentityStore(db_uri).get_identity(project_id, builder)
            assert role is not None and role.active_session_id is None
            view = await client.get(_url(project_id, f"/{builder}"), headers=AS_ALICE)
            assert "starting" not in view.json()
        # Joined starts must create only one worktree through the real host protocol.
        responses = await asyncio.gather(
            *(
                client.post(_url(project_id, f"/{builder}/session"), headers=AS_ALICE)
                for _ in range(starts)
            )
        )
        assert all(response.status_code == 200 for response in responses), [
            r.text for r in responses
        ]
        session_ids = {response.json()["session_id"] for response in responses}
        assert len(session_ids) == 1
        session_id = session_ids.pop()
    session = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert session is not None and session.host_id == host_id
    assert [frame.repo_path for frame in worktrees] == ["/work/repo"] * (2 if fail_first else 1)
    assert session.git_branch == worktrees[-1].branch_name
    if worktree_from == "identity":
        assert worktrees[-1].branch_name.startswith("worktree-")


async def test_an_ordinary_project_create_still_takes_no_saved_host(
    board: Any, db_uri: str
) -> None:
    """Only identity starts take the saved host: an ordinary create's client chooses its
    own, so the server still leaves it off, and a saved worktree still needs one sent."""
    client, app, project_id = board
    async with _alice_host(app, db_uri) as (host_id, worktrees):
        await _save_launch_defaults(client, project_id, host_id=host_id)
        created = await client.post(
            "/v1/sessions", json={"project_id": project_id}, headers=AS_ALICE
        )
        assert created.status_code == 201, created.text
        session = SqlAlchemyConversationStore(db_uri).get_conversation(created.json()["id"])
        assert session is not None and session.host_id is None
        git = {"branch_name": "feature/project"}
        await _save_launch_defaults(client, project_id, host_id=host_id, git=git)
        refused = await client.post(
            "/v1/sessions", json={"project_id": project_id}, headers=AS_ALICE
        )
        assert refused.status_code == 400, refused.text
        assert "git worktree creation requires host_id" in refused.text
    assert worktrees == []


async def test_with_factory_off_an_identity_create_takes_no_saved_host(
    board: Any, db_uri: str, tmp_path: Path
) -> None:
    """With the factory flag off the server ignores the identity, as before, so the
    create takes neither its overrides nor the project's saved host."""
    client, app, project_id = board
    received_frames: list[Any] = []
    async with _alice_host(app, db_uri, received_frames=received_frames) as (host_id, worktrees):
        await _save_launch_defaults(client, project_id, host_id=host_id)
        builder = await _create(
            client, project_id, "Builder", session_overrides={"use_worktree": True}
        )
        worktree_baseline = list(worktrees)
        host_work_baseline = list(received_frames)
        off, _provider = _app(db_uri, tmp_path / "off", "")
        off_frames: list[Any] = []
        try:
            async with _alice_host(off, db_uri, host_id=host_id, received_frames=off_frames) as (
                _,
                off_worktrees,
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=off), base_url="http://test"
                ) as off_client:
                    created = await off_client.post(
                        "/v1/sessions",
                        json={"project_id": project_id, "project_identity_id": builder},
                        headers=AS_ALICE,
                    )
        finally:
            off.state.factory.close()
    assert created.status_code == 201, created.text
    session = SqlAlchemyConversationStore(db_uri).get_conversation(created.json()["id"])
    assert session is not None and session.host_id is None and session.git_branch is None
    assert worktrees == worktree_baseline
    assert received_frames == host_work_baseline
    assert off_frames == []
    assert off_worktrees == []
