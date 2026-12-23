"""Guard live sharing caps and the grantable levels reported by the shares route."""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi.testclient import TestClient

from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore, retired_identities
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore, factory_settings
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.runtime.policies.builder import build_policy_engine
from omnigent.server import session_sharing
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, LEVEL_READ, SharingMode
from omnigent.server.permissions import check_session_access, project_session_access_scope
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes.sessions import routes_events
from omnigent.spec.parser import _parse_guardrails
from omnigent.spec.types import AgentSpec, GuardrailsSpec, LabelDef
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import DefaultProjectAccessProvider, Page
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests._helpers.websocket import receive_json_before
from tests.server.helpers import build_agent_bundle
from tests.server.test_factory_access import AS_ALICE, AS_BOB, _app, _client, _level, _seed
from tests.server.test_project_access_provider import AGENT_ID, ALICE, BOB

CAROL = "carol@example.com"
SHAREABLE = "/home/alice/board"


MODES: dict[str, Callable[[], Any]] = {
    "on": lambda: SharingMode.ON,
    "read_only": lambda: SharingMode.READ_ONLY,
    "restricted_read_only": lambda: SharingMode.RESTRICTED_READ_ONLY,
    "off": lambda: SharingMode.OFF,
}


def _uncapped() -> bool:
    return False


def _failing_cap() -> bool:
    raise RuntimeError("Cap setting unavailable")


def _project_with_sessions(
    db_uri: str, workspaces: Sequence[str | None]
) -> tuple[Project, list[str]]:
    """Alice's Factory project shared with Bob at EDIT, with one session per workspace."""
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, "Board", ALICE)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=ALICE, changes={"enabled": True}
    )
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, BOB, LEVEL_EDIT, actor=ALICE)
    conversations = SqlAlchemyConversationStore(db_uri)
    sessions = [
        conversations.create_conversation(
            agent_id=AGENT_ID, workspace=workspace, project_id=project_id
        ).id
        for workspace in workspaces
    ]
    return project, sessions


def _policy(
    db_uri: str, inner: Any, mode: Callable[[], Any], *, cap: Callable[[], Any] | None = None
) -> SharingPolicyProvider:
    state = SimpleNamespace(sharing_mode=lambda: SharingMode.ON, factory_sharing_mode=mode)
    return SharingPolicyProvider(
        inner,
        state=state,
        conversations=SqlAlchemyConversationStore(db_uri),
        cap_project_levels=cap,
        role_session_ids=SqlAlchemyProjectIdentityStore(db_uri).bound_session_ids,
    )


def _bind_role(db_uri: str, project_id: str, session_id: str, *, lead: bool = True) -> None:
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identity = (
        identities.get_lead(project_id, actor_user_id=ALICE)
        if lead
        else identities.create_identity(project_id, actor_user_id=ALICE, name=session_id[:8])
    )
    SqlAlchemyConversationStore(db_uri).set_labels(
        session_id, {PROJECT_IDENTITY_LABEL_KEY: identity.id}
    )
    assert identities.set_active_session(project_id, identity.id, session_id)


def _granted(policy: SharingPolicyProvider, project: Project, level: int) -> bool:
    try:
        policy.grant(project, CAROL, level, actor=ALICE)
    except OmnigentError:
        return False
    return True


def test_a_deployment_s_wider_read_only_set_is_the_cap(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment s wider read only set is the cap."""
    monkeypatch.setattr(
        session_sharing, "READ_ONLY_MODE_LEVELS", frozenset({LEVEL_READ, LEVEL_EDIT})
    )
    project, _ = _project_with_sessions(db_uri, [SHAREABLE])
    shares = SqlProjectShareProvider(db_uri)
    shares.grant(project, BOB, LEVEL_MANAGE, actor=ALICE)
    policy = _policy(db_uri, shares, MODES["read_only"])

    assert policy.level(project, BOB) == LEVEL_EDIT
    assert policy.levels([project.id], BOB) == {project.id: LEVEL_EDIT}
    with shares._session_immediate("check_locked_project_access") as session:
        assert policy.level_in_transaction(project, BOB, session=session) == LEVEL_EDIT
    assert _granted(policy, project, LEVEL_EDIT) and not _granted(policy, project, LEVEL_MANAGE)


@pytest.mark.asyncio
async def test_core_access_reads_the_mode_on_every_request(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_EDIT)

        async def project_level() -> int | None:
            response = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
            return response.json()["permission_level"] if response.status_code == 200 else None

        observed = []
        for mode in ("on", "read_only", "off", "on"):
            app.state.factory_sharing_mode = MODES[mode]
            observed.append((await _level(client, session_id), await project_level()))
    assert observed == [
        (LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_READ, LEVEL_READ),
        (None, None),
        (LEVEL_EDIT, LEVEL_EDIT),
    ]


@pytest.mark.asyncio
async def test_a_deployment_can_lift_the_cap_after_create_app(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    """Shares report the same live cap used by grants and project access."""
    app, _ = _app(db_uri, tmp_path, "factory")
    app.state.factory_sharing_mode = MODES["read_only"]
    async with _client(app) as client:
        session_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project is not None

        async def project_levels() -> tuple[int | None, list[int]]:
            got = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
            listed = await client.get("/v1/projects", headers=AS_BOB)
            assert got.status_code == 200 and listed.status_code == 200, (got.text, listed.text)
            return got.json()["permission_level"], [
                row["permission_level"]
                for row in listed.json()["shared_projects"]
                if row["id"] == project_id
            ]

        observed = []
        reported = []
        for setting in ("unset", False, "false", True, False, "unset"):
            if setting == "unset":
                if hasattr(app.state, "factory_cap_project_levels"):
                    del app.state.factory_cap_project_levels
            else:
                app.state.factory_cap_project_levels = setting
            observed.append(
                (
                    await _level(client, session_id),
                    await project_levels(),
                    _granted(app.state.project_access_provider, project, LEVEL_MANAGE),
                )
            )
            shares = await client.get(
                f"/v1/projects/{project_id}/factory/shares", headers=AS_ALICE
            )
            assert shares.status_code == 200, shares.text
            reported.append(shares.json()["grantable_levels"])
        app.state.factory_sharing_mode = MODES["on"]
        shares = await client.get(f"/v1/projects/{project_id}/factory/shares", headers=AS_ALICE)
        assert shares.status_code == 200, shares.text
        assert shares.json()["grantable_levels"] == ["viewer", "editor", "manager"]
    capped = (LEVEL_READ, (LEVEL_READ, [LEVEL_READ]), False)
    uncapped = (LEVEL_READ, (LEVEL_MANAGE, [LEVEL_MANAGE]), True)
    assert observed == [capped, uncapped, capped, capped, uncapped, capped]
    all_levels = ["viewer", "editor", "manager"]
    assert reported == [["viewer"], all_levels, ["viewer"], ["viewer"], all_levels, ["viewer"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "workspace"),
    [("read_only", None), ("restricted_read_only", "/home/alice")],
)
async def test_manager_can_message_role_session_when_project_cap_is_lifted(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    workspace: str | None,
) -> None:
    app, shares = _app(db_uri, tmp_path, "factory")
    app.state.factory_cap_project_levels = False
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(CAROL)
    dispatch = AsyncMock(
        return_value=SimpleNamespace(item_id=None, pending_id=None, rejected=None)
    )
    monkeypatch.setattr(routes_events, "session_inputs", lambda app: None)
    monkeypatch.setattr(routes_events, "_get_runner_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(routes_events, "_ensure_runner_relay_ready", AsyncMock())
    monkeypatch.setattr(routes_events, "_dispatch_session_event_to_runner", dispatch)
    event = {
        "type": "message",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello Lead"}]},
    }
    async with _client(app) as client:
        ordinary_id, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        agent = app.state.agent_store.get(AGENT_ID)
        assert agent is not None
        app.state.factory.artifact_store.put(agent.bundle_location, build_agent_bundle(agent.name))
        lead = store.create_conversation(
            title="Lead",
            agent_id=agent.id,
            project_id=project_id,
            workspace=workspace,
            labels={PROJECT_IDENTITY_LABEL_KEY: "orchestrator"},
        )
        permissions.grant(ALICE, lead.id, LEVEL_OWNER)
        _bind_role(db_uri, project_id, lead.id)
        app.state.factory_sharing_mode = MODES[mode]
        url = f"/v1/sessions/{lead.id}"
        project = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
        assert project.status_code == 200, project.text
        assert project.json()["permission_level"] == LEVEL_MANAGE
        opened = await client.get(url, headers=AS_BOB)
        assert opened.status_code == 200, opened.text
        assert opened.json()["permission_level"] == LEVEL_EDIT
        # A selective label read must fall back rather than infer a missing role marker.
        labels = await client.get(f"{url}/labels", params={"key": "example"}, headers=AS_BOB)
        assert labels.status_code == 200, labels.text
        assert labels.json()["labels"] == {}
        sent = await client.post(f"{url}/events", json=event, headers=AS_BOB)
        assert sent.status_code == 202, sent.text
        dispatch.assert_awaited_once()
        assert dispatch.await_args.args[0] == lead.id
        assert dispatch.await_args.args[2].data == event["data"]
        assert dispatch.await_args.kwargs["created_by"] == BOB

        outsider = {"X-Forwarded-Email": CAROL}
        assert (await client.get(url, headers=outsider)).status_code == 404
        assert (
            await client.post(f"{url}/events", json=event, headers=outsider)
        ).status_code == 404

        ordinary = await client.get(f"/v1/sessions/{ordinary_id}", headers=AS_BOB)
        assert ordinary.status_code == (200 if mode == "read_only" else 404), ordinary.text
        if ordinary.status_code == 200:
            assert ordinary.json()["permission_level"] == LEVEL_READ
        assert (
            await client.post(f"/v1/sessions/{ordinary_id}/events", json=event, headers=AS_BOB)
        ).status_code == (403 if mode == "read_only" else 404)

        app.state.factory_cap_project_levels = True
        capped_project = await client.get(f"/v1/projects/{project_id}", headers=AS_BOB)
        assert capped_project.status_code == 200, capped_project.text
        assert capped_project.json()["permission_level"] == LEVEL_READ
        readable = mode == "read_only" or workspace == SHAREABLE
        capped = await client.get(url, headers=AS_BOB)
        assert capped.status_code == (200 if readable else 404), capped.text
        if readable:
            assert capped.json()["permission_level"] == LEVEL_READ
        assert (await client.post(f"{url}/events", json=event, headers=AS_BOB)).status_code == (
            403 if readable else 404
        )
        app.state.factory_cap_project_levels = False
        assert await _level(client, lead.id) == LEVEL_EDIT

        project_row = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=ALICE)
        assert project_row is not None
        shares.revoke(project_row, BOB, actor=ALICE)
        assert (await client.get(url, headers=AS_BOB)).status_code == 404
        assert (await client.post(f"{url}/events", json=event, headers=AS_BOB)).status_code == 404
        dispatch.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
@pytest.mark.parametrize("lead", [True, False], ids=["lead", "role"])
async def test_role_session_requests_do_not_reread_loaded_conversations(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    lead: bool,
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    store = SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(sessions_routes, "_SESSION_UPDATES_RESCAN_INTERVAL_S", 60)

    def conversation_reads(statements: list[str]) -> dict[str, int]:
        counts = {
            table: sum(
                sql.lstrip().upper().startswith("SELECT")
                and re.search(rf"\b(?:FROM|JOIN)\s+{table}\b", sql, re.IGNORECASE) is not None
                for sql in statements
            )
            for table in (
                "conversations",
                "conversation_labels",
                "omnigent_conversation_metadata",
                "project_identities",
            )
        }
        identity_projections = [
            match[1].strip()
            for sql in statements
            if (
                match := re.match(
                    r"\s*SELECT\s+(.*?)\s+FROM\s+project_identities\b",
                    sql,
                    re.IGNORECASE | re.DOTALL,
                )
            )
        ]
        counts["runtime_lead_checks"] = identity_projections.count("project_identities.id")
        counts["provider_lead_checks"] = sum(
            projection
            in (
                "project_identities.project_id",
                "project_identities.project_id, project_identities.active_session_id",
            )
            for projection in identity_projections
        )
        counts["role_binding_checks"] = identity_projections.count(
            "project_identities.project_id, project_identities.id, "
            "project_identities.active_session_id"
        )
        return counts

    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        role = store.create_conversation(
            agent_id=AGENT_ID,
            project_id=project_id,
            workspace=SHAREABLE,
            labels={PROJECT_IDENTITY_LABEL_KEY: "orchestrator"},
        )
        session_id = role.id
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, session_id, LEVEL_OWNER)
        _bind_role(db_uri, project_id, session_id, lead=lead)
        app.state.factory_sharing_mode = MODES[mode]
        get_counts = []
        for capped, expected in ((True, LEVEL_READ), (False, LEVEL_EDIT), (True, LEVEL_READ)):
            app.state.factory_cap_project_levels = capped
            # Warm request-local-independent caches before comparing SQL at each setting.
            assert await _level(client, session_id) == expected
            with recorded_statements(db_uri) as statements:
                assert await _level(client, session_id) == expected
            get_counts.append(conversation_reads(statements))

        label_counts = []
        for capped in (True, False, True):
            app.state.factory_cap_project_levels = capped
            with recorded_statements(db_uri) as statements:
                labels = await client.get(
                    f"/v1/sessions/{session_id}/labels",
                    params={"key": "example"},
                    headers=AS_BOB,
                )
                assert labels.status_code == 200, labels.text
                assert labels.json()["labels"] == {}
            label_counts.append(conversation_reads(statements))

        tickets_url = f"/v1/projects/{project_id}/tickets"
        created = await client.post(tickets_url, json={"title": "Role work"}, headers=AS_ALICE)
        assert created.status_code == 200, created.text
        ticket_id = created.json()["id"]
        assert (
            app.state.factory.tickets.link_session(project_id, ticket_id, session_id) is not None
        )
        listing_counts = {}
        for name, url, params in (
            ("tickets", tickets_url, {}),
            ("roles", f"/v1/projects/{project_id}/identities", {"include_sessions": "true"}),
        ):
            counts = []
            for capped in (True, False, True):
                app.state.factory_cap_project_levels = capped
                warmed = await client.get(url, params=params, headers=AS_BOB)
                assert warmed.status_code == 200, warmed.text
                with recorded_statements(db_uri) as statements:
                    listed = await client.get(url, params=params, headers=AS_BOB)
                    assert listed.status_code == 200, listed.text
                    if name == "tickets":
                        ticket = next(
                            row for row in listed.json()["data"] if row["id"] == ticket_id
                        )
                        agents = ticket["card_status"]["agents"]
                        assert len(agents) == 1 and agents[0]["session_id"] == session_id
                        assert agents[0]["redacted"] is False
                    else:
                        assert any(
                            row["active_session"] is not None
                            and row["active_session"]["id"] == session_id
                            for row in listed.json()["data"]
                        )
                counts.append(conversation_reads(statements))
            listing_counts[name] = counts

        checker_counts = []
        permissions = SqlAlchemyPermissionStore(db_uri)
        with project_session_access_scope(app.state.factory):
            for capped, expected in ((True, False), (False, True), (True, False)):
                app.state.factory_cap_project_levels = capped
                with recorded_statements(db_uri) as statements:
                    assert (
                        await asyncio.to_thread(
                            check_session_access, BOB, session_id, LEVEL_EDIT, permissions, store
                        )
                        is expected
                    )
                checker_counts.append(conversation_reads(statements))

        with TestClient(app).websocket_connect("/v1/sessions/updates", headers=AS_BOB) as ws:

            def watch() -> dict[str, Any]:
                ws.send_json({"type": "watch", "session_ids": [session_id]})
                frame = receive_json_before(ws, time.monotonic() + 10)
                assert frame["type"] == "snapshot", frame
                assert [item["id"] for item in frame["items"]] == [session_id]
                return frame["items"][0]

            watch_counts = []
            for capped, expected in ((True, LEVEL_READ), (False, LEVEL_EDIT), (True, LEVEL_READ)):
                app.state.factory_cap_project_levels = capped
                assert watch()["permission_level"] == expected
                with recorded_statements(db_uri) as statements:
                    assert watch()["permission_level"] == expected
                watch_counts.append(conversation_reads(statements))

    print(f"{mode} GET conversation SELECTs (caps on/off/on): {get_counts}")
    print(f"{mode} selective labels SELECTs (caps on/off/on): {label_counts}")
    print(f"{mode} common checker SELECTs (caps on/off/on): {checker_counts}")
    print(f"{mode} watched tick conversation SELECTs (caps on/off/on): {watch_counts}")
    print(f"{mode} ticket/role list SELECTs (caps on/off/on): {listing_counts}")
    for counts in (get_counts, label_counts, checker_counts, watch_counts):
        assert counts[0]["conversations"] > 0
        assert counts[0]["conversation_labels"] > 0
        # Runtime activity and SQL-provider opt-in each check the Lead's PK.
        assert [count["runtime_lead_checks"] for count in counts] == [1, 1, 1], counts
        assert [count["provider_lead_checks"] for count in counts] == [1, 1, 1], counts
        assert [count["role_binding_checks"] for count in counts] == [0, int(not lead), 0], counts
        assert [count["project_identities"] for count in counts] == [2, 2 if lead else 3, 2], (
            counts
        )
        row_reads = [
            {
                table: capture[table]
                for table in (
                    "conversations",
                    "conversation_labels",
                    "omnigent_conversation_metadata",
                )
            }
            for capture in counts
        ]
        assert row_reads[0] == row_reads[1] == row_reads[2], counts
    for counts in listing_counts.values():
        baseline = counts[0]["project_identities"]
        assert [count["role_binding_checks"] for count in counts] == [0, int(not lead), 0], counts
        assert [count["project_identities"] for count in counts] == [
            baseline,
            baseline + int(not lead),
            baseline,
        ], counts
        for table in ("conversations", "conversation_labels", "omnigent_conversation_metadata"):
            assert counts[0][table] > 0
            assert counts[0][table] == counts[1][table] == counts[2][table], counts


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
@pytest.mark.parametrize("source", ["spec", "seed", "policy", "stored"])
async def test_unbound_role_markers_never_exempt_session_authorization(
    runtime_init: None, db_uri: str, tmp_path: Path, mode: str, source: str
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    store = SqlAlchemyConversationStore(db_uri)
    app.state.factory_cap_project_levels = False
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        bound = store.create_conversation(agent_id=AGENT_ID, project_id=project_id)
        _bind_role(db_uri, project_id, bound.id)
        # The same real identity is bound to another session, never this ordinary row.
        ordinary = store.create_conversation(
            agent_id=AGENT_ID, project_id=project_id, workspace="/home/alice"
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, ordinary.id, LEVEL_OWNER)
        marker = {PROJECT_IDENTITY_LABEL_KEY: "orchestrator"}
        if source == "stored":
            # Rows persisted by older servers must not gain the exemption either.
            store.set_labels(ordinary.id, marker)
        else:
            with pytest.raises(OmnigentError, match="server-internal"):
                if source == "spec":
                    _parse_guardrails({"labels": marker})
                elif source == "seed":
                    build_policy_engine(
                        spec=AgentSpec(
                            spec_version=1,
                            guardrails=GuardrailsSpec(
                                labels={
                                    PROJECT_IDENTITY_LABEL_KEY: LabelDef(initial="orchestrator")
                                }
                            ),
                        ),
                        conversation_id=ordinary.id,
                        conversation_store=store,
                    )
                else:
                    engine = build_policy_engine(
                        spec=AgentSpec(spec_version=1),
                        conversation_id=ordinary.id,
                        conversation_store=store,
                    )
                    engine.apply_label_writes(marker)
            loaded = store.get_conversation(ordinary.id)
            assert loaded is not None and PROJECT_IDENTITY_LABEL_KEY not in loaded.labels

        app.state.factory_sharing_mode = MODES[mode]
        opened = await client.get(f"/v1/sessions/{ordinary.id}", headers=AS_BOB)
        assert opened.status_code == (200 if mode == "read_only" else 404), opened.text
        if mode == "read_only":
            assert opened.json()["permission_level"] == LEVEL_READ
        sent = await client.post(
            f"/v1/sessions/{ordinary.id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            },
            headers=AS_BOB,
        )
        assert sent.status_code == (403 if mode == "read_only" else 404), sent.text
        with project_session_access_scope(app.state.factory):
            assert not await asyncio.to_thread(
                check_session_access,
                BOB,
                ordinary.id,
                LEVEL_EDIT,
                SqlAlchemyPermissionStore(db_uri),
                store,
            )


@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
def test_retired_role_session_retains_only_live_project_grants(db_uri: str, mode: str) -> None:
    """Retirement leaves a running session bound; its access still follows project grants."""
    project, (session_id,) = _project_with_sessions(db_uri, ["/home/alice"])
    _bind_role(db_uri, project.id, session_id, lead=False)
    store = SqlAlchemyConversationStore(db_uri)
    conversation = store.get_conversation(session_id)
    assert conversation is not None
    identities = SqlAlchemyProjectIdentityStore(db_uri)
    identity_id = conversation.labels[PROJECT_IDENTITY_LABEL_KEY]
    shares = SqlProjectShareProvider(db_uri)
    policy = _policy(db_uri, shares, MODES[mode], cap=_uncapped)
    assert policy.session_levels(BOB, [session_id]) == {session_id: LEVEL_EDIT}

    retired_project = SqlAlchemyFactorySettingsStore(db_uri).set_retired(
        project.id,
        identity_id,
        actor_user_id=ALICE,
        retirement={"retired_at": int(time.time()), "reason": "Work finished"},
    )
    assert retired_project is not None
    assert identity_id in retired_identities(factory_settings(retired_project.config))
    identity = identities.get_identity(project.id, identity_id)
    assert identity is not None and identity.active_session_id == session_id
    assert policy.session_levels(BOB, [session_id]) == {session_id: LEVEL_EDIT}
    shares.grant(project, BOB, LEVEL_READ, actor=ALICE)
    assert policy.session_levels(BOB, [session_id]) == {session_id: LEVEL_READ}
    shares.revoke(project, BOB, actor=ALICE)
    assert policy.session_levels(BOB, [session_id]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
async def test_role_binding_verifier_failure_withholds_access(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    app.state.factory_cap_project_levels = False
    store = SqlAlchemyConversationStore(db_uri)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        role = store.create_conversation(
            agent_id=AGENT_ID, project_id=project_id, workspace=SHAREABLE
        )
        SqlAlchemyPermissionStore(db_uri).grant(ALICE, role.id, LEVEL_OWNER)
        _bind_role(db_uri, project_id, role.id)
        app.state.factory_sharing_mode = MODES[mode]
        assert await _level(client, role.id) == LEVEL_EDIT

        verifier = Mock(side_effect=RuntimeError("Binding verification unavailable"))
        monkeypatch.setattr(app.state.factory.identities, "bound_session_ids", verifier)
        opened = await client.get(f"/v1/sessions/{role.id}", headers=AS_BOB)
        assert opened.status_code == 500, opened.text
        verifier.assert_called_once()
        sent = await client.post(
            f"/v1/sessions/{role.id}/events",
            json={
                "type": "message",
                "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
            },
            headers=AS_BOB,
        )
        assert sent.status_code == 500, sent.text
        assert verifier.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
async def test_role_exemption_follows_the_continuation_binding(
    runtime_init: None, db_uri: str, tmp_path: Path, mode: str
) -> None:
    app, _ = _app(db_uri, tmp_path, "factory")
    store = SqlAlchemyConversationStore(db_uri)
    app.state.factory_cap_project_levels = False
    async with _client(app) as client:
        _, project_id = await _seed(db_uri, client, opted_in=True, level=LEVEL_MANAGE)
        original, continuation = [
            store.create_conversation(
                agent_id=AGENT_ID,
                project_id=project_id,
                workspace="/home/alice",
                labels={PROJECT_IDENTITY_LABEL_KEY: "orchestrator"},
            )
            for _ in range(2)
        ]
        _bind_role(db_uri, project_id, original.id)
        app.state.factory_sharing_mode = MODES[mode]
        capped = LEVEL_READ if mode == "read_only" else None
        assert await _level(client, original.id) == LEVEL_EDIT
        assert await _level(client, continuation.id) == capped
        assert app.state.factory.identities.set_active_session(
            project_id, "orchestrator", continuation.id, expected=original.id
        )
        assert await _level(client, original.id) == capped
        assert await _level(client, continuation.id) == LEVEL_EDIT
        assert app.state.factory.identities.release_active_session(
            project_id, "orchestrator", continuation.id
        )
        assert await _level(client, continuation.id) == capped


def test_restricted_mode_gives_nothing_on_home_root_or_unknown_directories(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspaces = [SHAREABLE, "/home/alice", "/", None]
    project, sessions = _project_with_sessions(db_uri, workspaces)
    shares = SqlProjectShareProvider(db_uri)

    restricted = _policy(db_uri, shares, MODES["restricted_read_only"])
    read_only = _policy(db_uri, shares, MODES["read_only"])

    conversations = restricted._conversations
    assert conversations is not None
    hydrate = conversations.get_conversations
    label_keys_seen: list[tuple[str, ...] | None] = []

    def load(ids: list[str], *, label_keys: tuple[str, ...] | None = None) -> Any:
        label_keys_seen.append(label_keys)
        return hydrate(ids, label_keys=label_keys)

    monkeypatch.setattr(conversations, "get_conversations", load)
    assert restricted.session_levels(BOB, sessions) == {sessions[0]: LEVEL_READ}
    assert label_keys_seen == [()]
    assert read_only.session_levels(BOB, sessions) == dict.fromkeys(sessions, LEVEL_READ)
    # Grants carry no directory, so the rule doesn't block sharing the project.
    assert _granted(restricted, project, LEVEL_READ)


@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
@pytest.mark.parametrize("loaded_count", [0, 1, 3])
def test_role_access_reuses_one_granted_session_batch(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, mode: str, loaded_count: int
) -> None:
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE, "/home/alice", None])
    shares = SqlProjectShareProvider(db_uri)
    policy = _policy(db_uri, shares, MODES[mode], cap=_uncapped)
    conversations = policy._conversations
    assert conversations is not None
    for session_id in sessions[1:]:
        _bind_role(db_uri, project.id, session_id, lead=False)
    ungranted = conversations.create_conversation(
        labels={PROJECT_IDENTITY_LABEL_KEY: "orchestrator"}
    )
    loaded = conversations.get_conversations(sessions[:loaded_count])
    # Even a loaded, marked row must not create a grant.
    loaded[ungranted.id] = ungranted
    hydrate = conversations.get_conversations
    reads: list[tuple[list[str], tuple[str, ...] | None]] = []

    def load(ids: list[str], *, label_keys: tuple[str, ...] | None = None) -> Any:
        reads.append((ids, label_keys))
        return hydrate(ids, label_keys=label_keys)

    monkeypatch.setattr(conversations, "get_conversations", load)
    assert policy.session_levels(BOB, [*sessions, ungranted.id], loaded_role_sessions=loaded) == {
        sessions[0]: LEVEL_READ,
        sessions[1]: LEVEL_EDIT,
        sessions[2]: LEVEL_EDIT,
    }
    if loaded_count < len(sessions):
        assert len(reads) == 1
        assert set(reads[0][0]) == set(sessions[loaded_count:])
        assert reads[0][1] == (PROJECT_IDENTITY_LABEL_KEY,)
    else:
        assert reads == []
    shares.grant(project, BOB, LEVEL_READ, actor=ALICE)
    assert policy.session_levels(BOB, sessions, loaded_role_sessions=loaded) == dict.fromkeys(
        sessions, LEVEL_READ
    )
    policy._state.factory_sharing_mode = MODES["off"]
    assert policy.session_levels(BOB, sessions) == {}
    assert len(reads) == (2 if loaded_count < len(sessions) else 0)


LEGACY_COMMENT_LEVEL = 5


class _InjectedProvider(DefaultProjectAccessProvider):
    """An injected provider: the owner holds MANAGE, Bob EDIT, and both get EDIT on
    project sessions, the most a project confers."""

    def __init__(self, project: Project) -> None:
        self.project = project
        self.granted: list[int] = []

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else LEVEL_EDIT

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEVEL_EDIT)

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        return Page(items=[self.project.id])

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        self.granted.append(level)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEVEL_EDIT)


class _UnknownLevelProvider(_InjectedProvider):
    """An injected provider answering Bob with a level that isn't READ, EDIT or MANAGE."""

    def level(self, project: Project, user_id: str | None) -> int | None:
        return LEVEL_MANAGE if project.user_id == user_id else LEGACY_COMMENT_LEVEL

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return dict.fromkeys(project_ids, LEGACY_COMMENT_LEVEL)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return dict.fromkeys(session_ids, LEGACY_COMMENT_LEVEL)


@pytest.mark.parametrize("kind", ["default", "injected"])
@pytest.mark.parametrize("mode", ["read_only", "restricted_read_only"])
@pytest.mark.parametrize("role", [False, True], ids=["ordinary", "role"])
def test_lifting_the_cap_leaves_project_session_access_as_it_was(
    db_uri: str, kind: str, mode: str, role: bool
) -> None:
    workspaces = [SHAREABLE, "/home/alice", "/", None]
    project, sessions = _project_with_sessions(db_uri, workspaces)
    if role:
        for session_id in sessions:
            _bind_role(db_uri, project.id, session_id, lead=False)
    # Only the injected provider answers for a session the store doesn't have.
    asked = [*sessions, uuid.uuid4().hex]
    inner = SqlProjectShareProvider(db_uri) if kind == "default" else _InjectedProvider(project)
    uncapped = _policy(db_uri, inner, MODES[mode], cap=_uncapped)
    capped = _policy(db_uri, inner, MODES[mode])
    failed_cap = _policy(db_uri, inner, MODES[mode], cap=_failing_cap)
    for policy, level in ((capped, LEVEL_READ), (uncapped, LEVEL_EDIT), (failed_cap, LEVEL_READ)):
        assert policy.level_for_active_project(project, BOB) == policy.level(project, BOB) == level

    if mode == "restricted_read_only":
        expected = {sessions[0]: LEVEL_READ}
    else:
        expected = dict.fromkeys(asked if kind == "injected" else sessions, LEVEL_READ)
    for user_id in (BOB, ALICE):
        uncapped_expected = (
            {**expected, **dict.fromkeys(sessions, LEVEL_EDIT)} if role else expected
        )
        assert uncapped.session_levels(user_id, asked) == uncapped_expected
        assert capped.session_levels(user_id, asked) == expected
        assert failed_cap.session_levels(user_id, asked) == expected


def test_the_owner_s_access_to_member_sessions_is_capped_like_anyone_s(db_uri: str) -> None:
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    inner = _InjectedProvider(project)

    assert _policy(db_uri, inner, MODES["on"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_EDIT
    }
    assert _policy(db_uri, inner, MODES["read_only"]).session_levels(ALICE, sessions) == {
        sessions[0]: LEVEL_READ
    }
    assert _policy(db_uri, inner, MODES["off"]).session_levels(ALICE, sessions) == {}


@pytest.mark.parametrize("cap", [None, _uncapped], ids=["capped", "uncapped"])
@pytest.mark.parametrize("mode", ["on", "read_only", "restricted_read_only"])
def test_an_unknown_project_level_gives_nothing_in_any_mode(
    db_uri: str, mode: str, cap: Callable[[], Any] | None
) -> None:
    """Levels compare as ints, so a level outside READ, EDIT and MANAGE never passes as one."""
    project, sessions = _project_with_sessions(db_uri, [SHAREABLE])
    policy = _policy(db_uri, _UnknownLevelProvider(project), MODES[mode], cap=cap)

    assert policy.level(project, BOB) is None
    assert policy.level_for_active_project(project, BOB) is None
    assert policy.levels([project.id], BOB) == {}
    assert policy.level(project, ALICE) == LEVEL_MANAGE
    with SqlProjectShareProvider(db_uri)._session_immediate(
        "check_locked_project_access"
    ) as session:
        assert policy.level_in_transaction(project, BOB, session=session) is None
        assert policy.level_in_transaction(project, ALICE, session=session) == LEVEL_MANAGE
    if mode != "on":
        # Read-only modes give READ only for a level that reaches it.
        assert policy.session_levels(BOB, sessions) == {}
