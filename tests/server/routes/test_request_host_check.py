"""Allowed/refused calls, resolved callers, and authorization order."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException, Request

from omnigent.db.db_models import ConversationBase, OmnigentBase
from omnigent.db.utils import builtin_agent_id, get_or_create_engine
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.team import FactoryTeam
from omnigent.host.frames import (
    HostHelloFrame,
    HostImportedLocalSession,
    HostImportLocalDoneFrame,
    HostImportLocalFrame,
    HostImportLocalSessionFrame,
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runner.transports.ws_tunnel.frames import (
    RequestFrame,
    ResponseBodyFrame,
    ResponseEndFrame,
    ResponseHeadFrame,
    decode_frame,
)
from omnigent.runtime import get_runner_router, set_runner_router
from omnigent.server.auth import (
    LEVEL_MANAGE,
    LEVEL_OWNER,
    RESERVED_USER_LOCAL,
    UnifiedAuthProvider,
)
from omnigent.server.managed_hosts import (
    REQUESTED_HOST_ID_LABEL_KEY,
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
)
from omnigent.server.routes._request_host_check import check_request_host
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.session import bundle_files, post_session_bundle
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.budgets import budget
from tests.factory._beta_helpers import record_project_team
from tests.server.helpers import (
    register_test_runner,
    wait_for_tunnel_registration,
    websocket_scope,
)
from tests.server.routes import test_factory_identity_sessions as identities

client_for = identities.client_for
OWNER = identities.ALICE
HEADERS = {"X-Forwarded-Email": OWNER}
HOST = "1234567890abcdef1234567890abcdef"
OTHER_HOST = "2234567890abcdef1234567890abcdef"
FUTURE_HOST = "3234567890abcdef1234567890abcdef"
DETAIL = {"reason": "Host unavailable"}
ERROR_HEADERS = {"X-Host-Choice": "unavailable"}
ITEMS = [
    {
        "type": "message",
        "response_id": "turn-one",
        "data": {"role": "user", "content": [{"type": "input_text", "text": "Hello"}]},
    }
]


async def test_no_hook_contract() -> None:
    request = Request({"type": "http", "app": FastAPI()})
    assert await check_request_host(request, OWNER, HOST) is None


@asynccontextmanager
async def _host_peers(app: FastAPI) -> AsyncIterator[list[Any]]:
    frames: list[Any] = []
    tunnels = []
    tasks = []

    async def serve(tunnel: ApplicationCommunicator) -> None:
        while True:
            output = await tunnel.receive_output(timeout=budget(60))
            frame = decode_host_frame(output["text"])
            if type(frame).__name__ == "HostPingFrame":
                continue
            frames.append(frame)
            if isinstance(frame, HostStatFrame):
                results = [
                    HostStatResultFrame(
                        request_id=frame.request_id,
                        status="ok",
                        exists=True,
                        type="directory",
                        canonical_path=frame.path,
                    )
                ]
            elif isinstance(frame, HostModelOptionsFrame):
                results = [HostModelOptionsResultFrame(request_id=frame.request_id, status="ok")]
            elif isinstance(frame, HostLaunchRunnerFrame):
                results = [
                    HostLaunchRunnerResultFrame(
                        request_id=frame.request_id,
                        status="launched",
                        runner_id=token_bound_runner_id(frame.binding_token),
                    )
                ]
            elif isinstance(frame, HostRunnerStatusFrame):
                results = [
                    HostRunnerStatusResultFrame(request_id=frame.request_id, status="alive")
                ]
            elif isinstance(frame, HostImportLocalFrame):
                results = [
                    HostImportLocalSessionFrame(
                        request_id=frame.request_id,
                        total=2,
                        session=HostImportedLocalSession(
                            external_session_id=f"local-{index}",
                            workspace="/work",
                            items=ITEMS,
                            source="claude",
                        ),
                    )
                    for index in range(2)
                ]
                results.append(HostImportLocalDoneFrame(request_id=frame.request_id, status="ok"))
            else:
                raise AssertionError(frame)
            for result in results:
                await tunnel.send_input(
                    {"type": "websocket.receive", "text": encode_host_frame(result)}
                )

    try:
        for host_id, owner in ((HOST, OWNER), (OTHER_HOST, "other@example.test")):
            scope = websocket_scope(f"/v1/hosts/{host_id}/tunnel")
            scope["headers"] = [(b"x-forwarded-email", owner.encode())]
            tunnel = ApplicationCommunicator(app, scope)
            tunnels.append(tunnel)
            await tunnel.send_input({"type": "websocket.connect"})
            assert (await tunnel.receive_output(timeout=budget(5)))["type"] == "websocket.accept"
            await tunnel.send_input(
                {
                    "type": "websocket.receive",
                    "text": encode_host_frame(
                        HostHelloFrame(
                            version="test",
                            frame_protocol_version=1,
                            name=f"test-{host_id}",
                            configured_harnesses={"claude-sdk": True, "claude-native": True},
                        )
                    ),
                }
            )
            await wait_for_tunnel_registration(tunnel, app.state.host_registry, host_id)
            tasks.append(asyncio.create_task(serve(tunnel)))
        yield frames
    finally:
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        for tunnel in tunnels:
            await tunnel.send_input({"type": "websocket.disconnect", "code": 1000})
            await tunnel.wait(timeout=budget(5))


@asynccontextmanager
async def _runner_peer(
    app: FastAPI, runner_id: str, *, owner: str = OWNER
) -> AsyncIterator[list[Any]]:
    register_test_runner(app, runner_id, owner=owner, harnesses=["claude-sdk"])
    registry = app.state.tunnel_registry
    session = registry.get(runner_id)
    assert session is not None
    frames: list[Any] = []

    async def serve() -> None:
        while True:
            outbound = await session.outbound_queue.get()
            assert outbound is not None
            frame = decode_frame(outbound.data)
            frames.append(frame)
            if isinstance(frame, RequestFrame):
                body = json.loads(frame.body or "{}")
                payload = {
                    "id": "terminal-main",
                    "session_id": body.get("target_session_id"),
                    "type": "terminal",
                }
                for result in (
                    ResponseHeadFrame(id=frame.id, status=200),
                    ResponseBodyFrame(id=frame.id, body=json.dumps(payload)),
                    ResponseEndFrame(id=frame.id),
                ):
                    registry.route_response_frame(runner_id, result, session=session)

    task = asyncio.create_task(serve())
    previous_router = get_runner_router()
    set_runner_router(app.state.runner_router)
    try:
        yield frames
    finally:
        set_runner_router(previous_router)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        registry.deregister(runner_id, session=session)


def _snapshot(db_uri: str) -> dict[str, list[Any]]:
    tables = {
        table.name: table
        for base in (OmnigentBase, ConversationBase)
        for table in base.metadata.sorted_tables
    }
    with get_or_create_engine(db_uri).connect() as connection:
        return {
            name: sorted(connection.execute(sa.select(table)).fetchall(), key=repr)
            for name, table in tables.items()
            if name not in {"hosts", "users"}
        }


def _artifacts(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


async def _refuse(_request: Request, _user_id: str | None, _host_id: str) -> None:
    raise HTTPException(418, detail=DETAIL, headers=ERROR_HEADERS)


ROWS = [
    "import",
    "import-replace",
    "import-local",
    "import-stream",
    "project-create",
    "project-create-uuid",
    "project-create-enabled",
    "project-update",
    "project-resave",
    "project-update-off",
    "factory-enable",
    "session-json",
    "session-bundle",
    "session-bundle-requested",
    "session-orchestrated",
    "session-explicit",
    "session-requested",
    "task-create",
    "task-update",
    "task-update-reminder",
    "task-update-pause",
    "task-clone",
    "task-clone-no-body",
    "task-clone-null-host",
    "task-guarded-create",
    "task-guarded-update",
    "transfer",
    "transfer-inherited",
    "identity-create",
    "identity-update",
    "identity-resave",
    "fork",
    "move",
]

ABSENT_ROWS = {
    "import",
    "import-replace",
    "import-local",
    "import-stream",
    "project-create-uuid",
    "factory-enable",
    "identity-create",
    "session-json",
    "session-bundle",
    "task-create",
    "transfer",
}


def _sandbox(app: FastAPI) -> None:
    from tests.server.helpers import FakeSandboxLauncher

    launcher = FakeSandboxLauncher(fail_on_host_start=True)
    app.state.sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            provider="test",
            server_url="https://server.example.test",
            token_ttl_s=100,
            launcher_factory=lambda: launcher,
        )
    )
    app.state.managed_launches = ManagedLaunchTracker()


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"),
    [
        (authenticated, row, mode)
        for authenticated in (True, False)
        for row in ROWS
        for mode in ("absent", "allow", "refuse")
        if (mode != "absent" or (authenticated and row in ABSENT_ROWS))
        and (
            authenticated
            or row
            not in {
                "session-orchestrated",
                "session-explicit",
                "task-guarded-create",
                "task-guarded-update",
                "task-update-pause",
            }
        )
    ],
)
async def test_request_host_grid(
    client_for: Any, db_uri: str, tmp_path: Path, row: str, mode: str, authenticated: bool
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    client = client_for(
        "" if row == "project-update-off" else "factory,automations,automations_v2",
        scheduled_tasks=tasks,
        authenticated=authenticated,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
    )
    caller = OWNER if authenticated else None
    observed: list[tuple[str | None, str]] = []
    app = client._transport.app
    client.headers.update(HEADERS)
    if row.startswith("import"):
        SqlAlchemyAgentStore(db_uri).create(
            builtin_agent_id("claude-native-ui"),
            name="import-native",
            bundle_location="builtin://claude-native-ui",
        )
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True, owner=caller
    )
    app.state.host_store.upsert_on_connect(HOST, "test-host", OWNER)
    projects = SqlAlchemyProjectStore(db_uri)
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    source = conversations.create_conversation(
        agent_id=identities.PROJECT_AGENT_ID,
        host_id=HOST,
        workspace="/work",
        project_id=project_id,
        harness_override="claude-native"
        if "guarded" in row or row == "task-update-pause"
        else "claude-sdk",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
        if "guarded" in row or row == "task-update-pause"
        else None,
    )
    target = conversations.create_conversation(agent_id=identities.PROJECT_AGENT_ID)
    for conversation in (source, target):
        permissions.grant(OWNER, conversation.id, LEVEL_OWNER)
    runner_id = token_bound_runner_id("request-peer-token")
    if row.startswith("transfer"):
        conversations.set_runner_id(source.id, runner_id)
    if row == "transfer-inherited":
        child = conversations.create_conversation(
            kind="sub_agent",
            runner_id=runner_id,
            parent_conversation_id=source.id,
            agent_id=identities.PROJECT_AGENT_ID,
            workspace="/work",
        )
        permissions.grant(OWNER, child.id, LEVEL_OWNER)
        source = child
    config = {
        "host_id": HOST,
        "workspace": "/work",
        "agent_id": identities.PROJECT_AGENT_ID,
        "factory": {"enabled": True},
    }
    projects.update(project_id, user_id=caller, config=config)
    if row == "factory-enable":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=caller, changes={"enabled": False}
        )
    if row == "identity-resave":
        identity_store.update_identity(
            project_id, identity_id, actor_user_id=caller, session_overrides={"host_id": HOST}
        )
    method, url, payload = (
        "POST",
        "/v1/imports",
        {
            "source": "claude",
            "external_session_id": "remote-transcript",
            "host_id": HOST,
            "workspace": "/work",
            "items": ITEMS,
        },
    )
    expected = 201
    if row == "import-replace":
        previous = await client.post(url, json=payload)
        assert previous.status_code == 201, previous.text
        payload["force"] = True
    elif row in {"import-local", "import-stream"}:
        url = "/v1/imports/local" + ("/stream" if row == "import-stream" else "")
        payload = {"host_id": HOST, "source": "claude", "limit": 2}
        expected = 200
    elif row.startswith("project-"):
        method = "POST" if row.startswith("project-create") else "PATCH"
        url = "/v1/projects" + ("" if method == "POST" else f"/{project_id}")
        payload = {
            "config": config if row == "project-resave" else {**config, "workspace": "/another"}
        }
        if method == "POST":
            payload.update(name="New project", factory_enabled=row == "project-create-enabled")
        if row == "project-create-uuid":
            payload["config"]["host_id"] = str(uuid.UUID(HOST)).upper()
        expected = 200
    elif row == "factory-enable":
        method, url, payload, expected = (
            "PUT",
            f"/v1/projects/{project_id}/factory",
            {"enabled": True},
            200,
        )
    elif row.startswith("session-"):
        url = "/v1/sessions" + (
            {
                "session-orchestrated": "/orchestrated",
                "session-explicit": "/orchestrated/host",
            }.get(row, "")
        )
        payload = {"agent_id": identities.PROJECT_AGENT_ID, "host_id": HOST, "workspace": "/work"}
        if row in {"session-bundle", "session-bundle-requested"}:
            payload.pop("agent_id")
        if row in {"session-requested", "session-bundle-requested"}:
            payload = {
                "agent_id": identities.PROJECT_AGENT_ID,
                "host_type": "managed",
                "host_id": FUTURE_HOST,
            }
        if row == "session-bundle-requested":
            payload.pop("agent_id")
        if row in {"session-orchestrated", "session-explicit"}:
            conversations.set_runner_id(source.id, runner_id)
    elif row.startswith("task-"):
        url, expected = "/v1/scheduled-tasks", 200
        payload = {
            "name": "Review",
            "prompt": "Review the files",
            "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            "timezone": "UTC",
            "agent_id": identities.PROJECT_AGENT_ID,
            "host_id": HOST,
            "workspace": "/work",
        }
        if "guarded" in row or row == "task-update-pause":
            payload.update(session_mode="continue", session_id=source.id, project_id=project_id)
    elif row.startswith("transfer"):
        url, payload, expected = (
            f"/v1/sessions/{source.id}/resources/terminals/terminal-main/transfer",
            {"target_session_id": target.id},
            200,
        )
    elif row.startswith("identity-"):
        method = "POST" if row == "identity-create" else "PATCH"
        url = f"/v1/projects/{project_id}/identities" + (
            "" if method == "POST" else f"/{identity_id}"
        )
        payload, expected = {"name": "Role", "session_overrides": {"host_id": HOST}}, 200
    elif row in {"fork", "move"}:
        url = (
            f"/v1/sessions/{source.id}/fork"
            if row == "fork"
            else str(app.url_path_for("move_session_to_managed_host", session_id=source.id))
        )
        payload = {"host_id": FUTURE_HOST, **({"host_type": "managed"} if row == "fork" else {})}
        expected = 201 if row == "fork" else 202
    async with (
        _host_peers(app) as host_frames,
        _runner_peer(
            app, runner_id, owner=OWNER if authenticated else RESERVED_USER_LOCAL
        ) as runner_frames,
    ):
        if row == "task-update-reminder":
            app.state.host_store.reserve_sandbox_host(
                host_id=HOST,
                name=f"test-{HOST}",
                user_id=caller or RESERVED_USER_LOCAL,
                provider="test",
            )
            task = tasks.create(
                uuid.uuid4().hex,
                "Reminder",
                "Review the files",
                "FREQ=DAILY;COUNT=1",
                caller,
                identities.PROJECT_AGENT_ID,
                "UTC",
                kind="reminder",
                session_mode="continue",
                session_id=source.id,
                execution_target="managed_sandbox",
                host_id=HOST,
            )
            method, url, payload = "PATCH", f"{url}/{task.id}", {"host_id": HOST}
        elif row in {
            "task-update",
            "task-clone",
            "task-clone-no-body",
            "task-clone-null-host",
            "task-guarded-update",
            "task-update-pause",
        }:
            created = await client.post(url, json=payload)
            assert created.status_code == 200, created.text
            url += f"/{created.json()['id']}"
            if row.startswith("task-clone"):
                url += "/clone"
                payload = {"host_id": None if row == "task-clone-null-host" else HOST}
            else:
                method, payload = "PATCH", {"host_id": HOST, "workspace": "/work"}
                if row == "task-update-pause":
                    payload["state"] = "paused"
        headers = {}
        if "guarded" in row or row in {
            "session-orchestrated",
            "session-explicit",
            "task-update-pause",
        }:
            conversations.set_runner_id(source.id, runner_id)
            headers = {
                ORCHESTRATION_SOURCE_HEADER: source.id,
                RUNNER_TUNNEL_TOKEN_HEADER: "request-peer-token",
            }
            if "guarded" in row:
                url += "/guarded"
        if row in {"fork", "move", "session-requested", "session-bundle-requested"}:
            _sandbox(app)
        if mode != "absent":
            loop = asyncio.get_running_loop()
            thread = threading.get_ident()

            async def check(request: Request, user_id: str | None, host_id: str) -> None:
                await asyncio.sleep(0)
                assert asyncio.get_running_loop() is loop
                assert threading.get_ident() == thread
                observed.append((user_id, host_id))
                assert request.app is app
                assert host_id == (
                    FUTURE_HOST
                    if row in {"fork", "move", "session-requested", "session-bundle-requested"}
                    else HOST
                )
                if mode == "refuse":
                    await _refuse(request, user_id, host_id)

            app.state.request_host_check = check
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        host_frames.clear()
        runner_frames.clear()
        before_tasks = asyncio.all_tasks()
        with recorded_statements(db_uri) as statements:
            if authenticated and row.startswith("import"):
                unsigned = await client.request(
                    method, url, json=payload, headers={"X-Forwarded-Email": ""}
                )
                assert unsigned.status_code == 401, unsigned.text
                assert observed == []
                assert _snapshot(db_uri) == before
                assert _artifacts(tmp_path / "artifacts") == artifacts
                assert not [sql for sql in statements if is_write_statement(sql)]
                assert not host_frames
                assert not runner_frames
            if row in {"session-bundle", "session-bundle-requested"}:
                response = await post_session_bundle(
                    client.post,
                    url,
                    bundle_files(
                        {"config.yaml": identities._spec("upload", "harness: claude-sdk")}
                    ),
                    metadata=payload,
                )
            else:
                response = await asyncio.wait_for(
                    client.request(
                        method,
                        url,
                        json=None if row == "task-clone-no-body" else payload,
                        headers=headers,
                    ),
                    timeout=budget(20),
                )
            expected_host = (
                FUTURE_HOST
                if row in {"fork", "move", "session-requested", "session-bundle-requested"}
                else HOST
            )
            assert observed == ([] if mode == "absent" else [(caller, expected_host)])
            if mode == "refuse":
                pending = asyncio.all_tasks() - before_tasks
                if pending:
                    await asyncio.wait_for(asyncio.gather(*pending), timeout=budget(10))
                assert response.status_code == 418, response.text
                assert response.json() == {"detail": DETAIL}
                assert response.headers["X-Host-Choice"] == "unavailable"
                assert _snapshot(db_uri) == before
                assert _artifacts(tmp_path / "artifacts") == artifacts
                assert not [sql for sql in statements if is_write_statement(sql)]
                assert not host_frames
                assert not runner_frames
            else:
                assert response.status_code == expected, response.text
                if row.startswith("import"):
                    imported = [
                        item
                        for item in conversations.list_conversations(limit=100).data
                        if item.external_session_id
                    ]
                    assert len(imported) == (2 if row in {"import-local", "import-stream"} else 1)
                    assert all(item.host_id == HOST for item in imported)
                elif row.startswith("project-"):
                    saved = projects.get(response.json()["id"], user_id=caller)
                    assert saved is not None
                    assert saved.config["host_id"] == payload["config"]["host_id"]
                elif row == "factory-enable":
                    saved = projects.get(project_id, user_id=caller)
                    assert saved is not None and saved.config["factory"]["enabled"] is True
                elif row.startswith("identity-"):
                    saved = identity_store.get_identity(project_id, response.json()["id"])
                    assert saved is not None and saved.session_overrides["host_id"] == HOST
                elif row.startswith("task-"):
                    saved = tasks.get(response.json()["id"])
                    assert saved.host_id == HOST
                    if row == "task-update-pause":
                        assert saved.state == "paused"
                    if row == "task-update-reminder":
                        assert saved.kind == "reminder" and saved.session_id == source.id
                    if row in {"task-update-pause", "task-update-reminder"}:
                        assert not host_frames
                        assert not runner_frames
                elif row.startswith("transfer"):
                    terminal = response.json()
                    assert terminal == {
                        "id": "terminal-main",
                        "session_id": target.id,
                        "type": "terminal",
                    }
                    saved = conversations.get_conversation(terminal["session_id"])
                    assert saved is not None and saved.id == target.id
                    assert (saved.host_id, saved.workspace, saved.git_branch) == (
                        (None, None, None)
                        if row == "transfer-inherited"
                        else (HOST, "/work", None)
                    )
                    assert any(
                        isinstance(frame, RequestFrame) and frame.path.endswith("/transfer")
                        for frame in runner_frames
                    )
                elif row in {"fork", "move", "session-requested", "session-bundle-requested"}:
                    selected = response.json().get("id") or response.json().get("session_id")
                    launch = app.state.managed_launches.get(selected)
                    if launch is not None:
                        await asyncio.wait_for(launch.settled.wait(), timeout=budget(10))
                    assert (
                        conversations.get_conversation(selected).labels[
                            REQUESTED_HOST_ID_LABEL_KEY
                        ]
                        == FUTURE_HOST
                    )
                elif row.startswith("session-"):
                    selected = response.json().get("id") or response.json().get("session_id")
                    assert conversations.get_conversation(selected).host_id == HOST


@pytest.mark.parametrize("admitted", [False, True])
@pytest.mark.parametrize(
    "row",
    ["project-update", "identity-create", "identity-update", "identity-keep", "identity-clear"],
)
async def test_non_owner_manager_host_choices(
    client_for: Any, db_uri: str, tmp_path: Path, row: str, admitted: bool
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, identities.BOB, LEVEL_MANAGE, actor=OWNER)
    record_project_team(db_uri, project_id, "project-group")
    app.state.factory.factory_team = lambda _project: FactoryTeam("project-group", OWNER, HOST)
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    identity_store.update_identity(
        project_id, identity_id, actor_user_id=OWNER, session_overrides={"host_id": HOST}
    )
    method, url = "PATCH", f"/v1/projects/{project_id}"
    payload: dict[str, Any] = {
        "config": {**project.config, "host_id": HOST, "workspace": "/another"}
    }
    if row != "project-update":
        url += "/identities"
        if row == "identity-create":
            method = "POST"
            payload = {"name": "New role", "agent_id": identities.PROJECT_AGENT_ID}
        else:
            url += f"/{identity_id}"
            payload = {"name": "Changed role"}
        payload["session_overrides"] = (
            {}
            if row == "identity-keep"
            else {"host_id": None if row == "identity-clear" else OTHER_HOST}
        )
    observed: list[tuple[str | None, str]] = []

    async def check(_request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        if not admitted:
            raise HTTPException(418, detail=DETAIL, headers=ERROR_HEADERS)

    app.state.request_host_check = check
    async with _host_peers(app) as frames:
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.request(
                method, url, json=payload, headers={"X-Forwarded-Email": identities.BOB}
            )
        named = row not in {"identity-keep", "identity-clear"}
        assert observed == (
            [(identities.BOB, HOST if row == "project-update" else OTHER_HOST)] if named else []
        )
        if named and not admitted:
            assert response.status_code == 418, response.text
            assert response.json() == {"detail": DETAIL}
            assert response.headers["X-Host-Choice"] == "unavailable"
            assert _snapshot(db_uri) == before
            assert _artifacts(tmp_path / "artifacts") == artifacts
            assert not [sql for sql in statements if is_write_statement(sql)]
            assert not frames
        else:
            assert response.status_code == 200, response.text
            if row == "project-update":
                saved = projects.get(project_id, user_id=OWNER)
                assert saved is not None and saved.config == payload["config"]
            else:
                stored = identity_store.get_identity(project_id, response.json()["id"])
                assert stored is not None
                assert stored.session_overrides.get("host_id") == (
                    HOST
                    if row == "identity-keep"
                    else None
                    if row == "identity-clear"
                    else OTHER_HOST
                )


@pytest.mark.parametrize(
    ("row", "changed"),
    [
        ("project", None),
        ("identity", None),
        ("project", "host_id"),
        ("project", "host_type"),
        ("identity", "host_id"),
        ("identity", "workspace"),
        ("identity", "use_worktree"),
        ("identity", "base_branch"),
    ],
)
async def test_non_owner_manager_placement_resends(
    client_for: Any, db_uri: str, tmp_path: Path, row: str, changed: str | None
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    config = {**project.config, "host_type": "external", "host_id": HOST, "workspace": "/work"}
    project = projects.update(project_id, user_id=OWNER, config=config)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, identities.BOB, LEVEL_MANAGE, actor=OWNER)
    record_project_team(db_uri, project_id, "project-group")
    app.state.factory.factory_team = lambda _project: FactoryTeam("project-group", OWNER, HOST)
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    overrides = {
        "host_id": HOST,
        "workspace": "/work",
        "use_worktree": True,
        "base_branch": "main",
    }
    identity_store.update_identity(
        project_id, identity_id, actor_user_id=OWNER, session_overrides=overrides
    )
    placement = dict(config if row == "project" else overrides)
    if changed is not None:
        placement[changed] = {
            "host_id": OTHER_HOST,
            "host_type": None,
            "workspace": "/another",
            "use_worktree": False,
            "base_branch": "next",
        }[changed]
    url = f"/v1/projects/{project_id}"
    payload = {"name": "Renamed project", "config": placement}
    if row == "identity":
        url += f"/identities/{identity_id}"
        payload = {"session_overrides": {**placement, "model": "updated-model"}}
    observed: list[tuple[str | None, str]] = []

    async def check(request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not [sql for sql in statements if "FROM hosts" in sql]
        await _refuse(request, user_id, host_id)

    app.state.request_host_check = check
    async with _host_peers(app) as frames:
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.patch(
                url, json=payload, headers={"X-Forwarded-Email": identities.BOB}
            )
        assert not frames
        if changed is None:
            assert response.status_code == 200, response.text
            assert observed == []
            if row == "project":
                saved = projects.get(project_id, user_id=OWNER)
                assert saved is not None and saved.name == "Renamed project"
                assert saved.config == config
            else:
                role = identity_store.get_identity(project_id, identity_id)
                assert role is not None
                assert role.session_overrides == {**overrides, "model": "updated-model"}
        else:
            assert response.status_code == 418, response.text
            assert observed == [(identities.BOB, OTHER_HOST if changed == "host_id" else HOST)]
            assert _snapshot(db_uri) == before
            assert _artifacts(tmp_path / "artifacts") == artifacts
            assert not [sql for sql in statements if is_write_statement(sql)]


@pytest.mark.parametrize("owner_edit", [False, True])
async def test_no_hook_non_owner_manager_identity_resend(
    client_for: Any, db_uri: str, owner_edit: bool
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=OWNER)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, identities.BOB, LEVEL_MANAGE, actor=OWNER)
    record_project_team(db_uri, project_id, "project-group")
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    overrides = {"host_id": HOST, "workspace": "/work", "harness": "claude-sdk"}
    identity_store.update_identity(
        project_id, identity_id, actor_user_id=OWNER, session_overrides=overrides
    )

    def placement_after_owner_edit(_project: Any) -> FactoryTeam:
        if owner_edit:
            identity_store.update_identity(
                project_id,
                identity_id,
                actor_user_id=OWNER,
                session_overrides={**overrides, "effort": "high"},
            )
        return FactoryTeam("project-group", OWNER, HOST)

    app.state.factory.factory_team = placement_after_owner_edit
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await client.patch(
            f"/v1/projects/{project_id}/identities/{identity_id}",
            json={"session_overrides": {**overrides, "model": "updated-model"}},
            headers={"X-Forwarded-Email": identities.BOB},
        )
    assert response.status_code == 200, response.text
    saved = identity_store.get_identity(project_id, identity_id)
    assert saved is not None
    assert saved.session_overrides == {**overrides, "model": "updated-model"}
    identity_reads = [sql for sql in statements if "FROM project_identities" in sql]
    # Naming the stored host must not add an identity lookup.
    assert len(identity_reads) == (7 if owner_edit else 5)


async def test_non_owner_manager_identity_resend_conflicts_after_owner_edit(
    client_for: Any, db_uri: str, tmp_path: Path
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=OWNER)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, identities.BOB, LEVEL_MANAGE, actor=OWNER)
    record_project_team(db_uri, project_id, "project-group")
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    overrides = {"host_id": HOST, "workspace": "/work", "harness": "claude-sdk"}
    identity_store.update_identity(
        project_id, identity_id, actor_user_id=OWNER, session_overrides=overrides
    )
    before: dict[str, list[Any]] = {}

    def placement_after_owner_edit(_project: Any) -> FactoryTeam:
        # This deployment lookup runs after the route compares the saved placement.
        identity_store.update_identity(
            project_id,
            identity_id,
            actor_user_id=OWNER,
            session_overrides={**overrides, "host_id": OTHER_HOST},
        )
        before.update(_snapshot(db_uri))
        return FactoryTeam("project-group", OWNER, HOST)

    app.state.factory.factory_team = placement_after_owner_edit
    observed: list[tuple[str | None, str]] = []

    async def check(request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        await _refuse(request, user_id, host_id)

    app.state.request_host_check = check
    artifacts = _artifacts(tmp_path / "artifacts")
    response = await client.patch(
        f"/v1/projects/{project_id}/identities/{identity_id}",
        json={"session_overrides": {**overrides, "model": "updated-model"}},
        headers={"X-Forwarded-Email": identities.BOB},
    )
    assert response.status_code == 409, response.text
    assert observed == []
    assert before and _snapshot(db_uri) == before
    assert _artifacts(tmp_path / "artifacts") == artifacts
    saved = identity_store.get_identity(project_id, identity_id)
    assert saved is not None and saved.session_overrides == {**overrides, "host_id": OTHER_HOST}


async def test_session_placement_refusals(client_for: Any, db_uri: str, tmp_path: Path) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    _sandbox(app)
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    source = conversations.create_conversation(
        agent_id=identities.PROJECT_AGENT_ID, host_id=OTHER_HOST, workspace="/work"
    )
    target = conversations.create_conversation(agent_id=identities.PROJECT_AGENT_ID)
    for conversation in (source, target):
        permissions.grant(OWNER, conversation.id, LEVEL_OWNER)
    observed: list[tuple[str | None, str]] = []

    async def refuse(request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        await _refuse(request, user_id, host_id)

    app.state.request_host_check = refuse
    attempts = [
        (
            "POST",
            "/v1/sessions",
            {"agent_id": identities.PROJECT_AGENT_ID, "host_id": OTHER_HOST, "workspace": "/work"},
            418,
        ),
        ("PATCH", f"/v1/sessions/{target.id}", {"host_id": OTHER_HOST}, 422),
        (
            "POST",
            f"/v1/sessions/{source.id}/resources/terminals/terminal-main/transfer",
            {"target_session_id": target.id},
            403,
        ),
        *[
            (
                "POST",
                f"/v1/sessions/{source.id}/fork",
                {"host_type": "managed", "host_id": host_id},
                409 if host_id == OTHER_HOST else 418,
            )
            for host_id in (FUTURE_HOST, OTHER_HOST)
        ],
        *[
            (
                "POST",
                str(app.url_path_for("move_session_to_managed_host", session_id=target.id)),
                {"host_id": host_id},
                418,
            )
            for host_id in (FUTURE_HOST, OTHER_HOST)
        ],
    ]
    async with (
        _host_peers(app) as host_frames,
        _runner_peer(app, "placement-runner") as runner_frames,
    ):
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        for method, url, payload, expected in attempts:
            observed.clear()
            with recorded_statements(db_uri) as statements:
                response = await client.request(method, url, json=payload)
            assert response.status_code == expected, response.text
            if expected == 403:
                assert observed == []
            if expected == 418:
                assert response.json() == {"detail": DETAIL}
                assert response.headers["X-Host-Choice"] == "unavailable"
            assert _snapshot(db_uri) == before
            assert _artifacts(tmp_path / "artifacts") == artifacts
            assert not [sql for sql in statements if is_write_statement(sql)]
            assert not host_frames
            assert not runner_frames


async def test_placement_expected_host_is_compare_only(client_for: Any, db_uri: str) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    projects = SqlAlchemyProjectStore(db_uri)
    identity_store = SqlAlchemyProjectIdentityStore(db_uri)
    projects.update(
        project_id,
        user_id=OWNER,
        config={
            "host_id": HOST,
            "workspace": "/work",
            "agent_id": identities.PROJECT_AGENT_ID,
            "factory": {"enabled": True},
        },
    )
    identity_store.update_identity(
        project_id,
        identity_id,
        actor_user_id=OWNER,
        session_overrides={"host_id": OTHER_HOST, "workspace": "/previous"},
    )
    url = f"/v1/projects/{project_id}/factory/identities/{identity_id}/placement"
    expected = {
        "host_id": OTHER_HOST,
        "workspace": "/previous",
        "use_worktree": None,
        "base_branch": None,
        "agent_id": identities.IDENTITY_AGENT_ID,
    }
    app.state.request_host_check = _refuse
    async with _host_peers(app) as frames:
        before = _snapshot(db_uri)
        with recorded_statements(db_uri) as statements:
            response = await client.put(
                url,
                json={
                    "placement": {"from": "project"},
                    "expected": {**expected, "host_id": FUTURE_HOST},
                },
            )
        assert response.status_code == 409, response.text
        assert _snapshot(db_uri) == before
        assert not [sql for sql in statements if is_write_statement(sql)]
        response = await client.put(
            url, json={"placement": {"from": "project"}, "expected": expected}
        )
        assert response.status_code == 200, response.text
        saved = identity_store.get_identity(project_id, identity_id)
        assert saved is not None
        assert saved.session_overrides.get("host_id") != OTHER_HOST
        assert not frames


@pytest.mark.parametrize("case", ["source", "agent", "occupied"])
async def test_fork_authorization_precedes_hook(
    client_for: Any, db_uri: str, tmp_path: Path, case: str
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    _sandbox(app)
    conversations = SqlAlchemyConversationStore(db_uri)
    source = conversations.create_conversation(agent_id=identities.PROJECT_AGENT_ID)
    SqlAlchemyPermissionStore(db_uri).grant(
        "other@example.test" if case == "source" else OWNER, source.id, LEVEL_OWNER
    )
    observed: list[tuple[str | None, str]] = []

    async def check(_request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        await _refuse(_request, user_id, host_id)

    app.state.request_host_check = check
    payload = {"host_type": "managed", "host_id": HOST if case == "occupied" else FUTURE_HOST}
    if case == "agent":
        payload["agent_id"] = "4234567890abcdef1234567890abcdef"
    async with _host_peers(app) as host_frames, _runner_peer(app, "fork-peer") as runner_frames:
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.post(f"/v1/sessions/{source.id}/fork", json=payload)
        assert response.status_code == (409 if case == "occupied" else 404), response.text
        assert observed == []
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames


@pytest.mark.parametrize("host_id, expected", [(FUTURE_HOST, 404), (OTHER_HOST, 403)])
async def test_bundle_authorization_precedes_hook(
    client_for: Any, db_uri: str, tmp_path: Path, host_id: str, expected: int
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    observed: list[tuple[str | None, str]] = []

    async def check(_request: Request, user_id: str | None, selected: str) -> None:
        observed.append((user_id, selected))
        await _refuse(_request, user_id, selected)

    app.state.request_host_check = check
    async with _host_peers(app) as host_frames, _runner_peer(app, "bundle-peer") as runner_frames:
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await post_session_bundle(
                client.post,
                "/v1/sessions",
                bundle_files({"config.yaml": identities._spec("upload", "harness: claude-sdk")}),
                metadata={"host_id": host_id, "workspace": "/work"},
            )
        assert response.status_code == expected, response.text
        assert observed == []
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames


@pytest.mark.parametrize("operation", ["create", "create-no-workspace", "clone", "update"])
@pytest.mark.parametrize("host_id, expected", [(FUTURE_HOST, 404), (OTHER_HOST, 403)])
async def test_task_authorization_precedes_hook(
    client_for: Any, db_uri: str, tmp_path: Path, operation: str, host_id: str, expected: int
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    client = client_for("automations,automations_v2", scheduled_tasks=tasks)
    client.headers.update(HEADERS)
    app = client._transport.app
    payload: dict[str, Any] = {
        "name": "Review",
        "prompt": "Review the files",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "timezone": "UTC",
        "agent_id": identities.PROJECT_AGENT_ID,
        "host_id": HOST,
        "workspace": "/work",
    }
    method, url = "POST", "/v1/scheduled-tasks"
    observed: list[tuple[str | None, str]] = []

    async def check(_request: Request, user_id: str | None, selected: str) -> None:
        observed.append((user_id, selected))
        await _refuse(_request, user_id, selected)

    async with _host_peers(app) as host_frames, _runner_peer(app, "task-peer") as runner_frames:
        if operation in {"clone", "update"}:
            created = await client.post(url, json=payload)
            assert created.status_code == 200, created.text
            url += f"/{created.json()['id']}"
            if operation == "clone":
                assert tasks.update(created.json()["id"], host_id=host_id) is not None
                url += "/clone"
                payload = {"host_id": host_id}
            else:
                method = "PATCH"
                payload = {"host_id": host_id, "workspace": "/work"}
        else:
            payload["host_id"] = host_id
            if operation == "create-no-workspace":
                payload.pop("workspace")
        app.state.request_host_check = check
        host_frames.clear()
        runner_frames.clear()
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.request(method, url, json=payload)
        assert response.status_code == expected, response.text
        assert observed == []
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames


@pytest.mark.parametrize("provider_installed", [True, False])
@pytest.mark.parametrize(
    "operation", ["create", "create-sandbox", "clone", "update", "update-reminder", "session"]
)
async def test_local_caller_matches_session_routes(
    client_for: Any, db_uri: str, tmp_path: Path, provider_installed: bool, operation: str
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    client = client_for(
        "automations,automations_v2",
        scheduled_tasks=tasks,
        authenticated=provider_installed,
        auth_provider=UnifiedAuthProvider(source="header", local_single_user=True),
    )
    app = client._transport.app
    conversations = SqlAlchemyConversationStore(db_uri)
    observed: list[tuple[str | None, str]] = []
    payload: dict[str, Any] = {
        "name": "Review",
        "prompt": "Review the files",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "timezone": "UTC",
        "agent_id": identities.PROJECT_AGENT_ID,
        "host_id": HOST,
        "workspace": "/work",
    }
    method, url = "POST", "/v1/scheduled-tasks"

    async def check(request: Request, user_id: str | None, host_id: str) -> None:
        assert request.app is app
        observed.append((user_id, host_id))
        if user_id == RESERVED_USER_LOCAL:
            await _refuse(request, user_id, host_id)

    async with _host_peers(app) as host_frames, _runner_peer(app, "local-peer") as runner_frames:
        if operation in {"clone", "update"}:
            created = await client.post(url, json=payload)
            assert created.status_code == 200, created.text
            url += f"/{created.json()['id']}"
            if operation == "clone":
                url += "/clone"
                payload = {"host_id": HOST}
            else:
                method, payload = "PATCH", {"host_id": HOST, "workspace": "/work"}
        elif operation == "update-reminder":
            source = conversations.create_conversation(
                agent_id=identities.PROJECT_AGENT_ID, host_id=HOST, workspace="/work"
            )
            SqlAlchemyPermissionStore(db_uri).grant(RESERVED_USER_LOCAL, source.id, LEVEL_OWNER)
            app.state.host_store.reserve_sandbox_host(
                host_id=HOST,
                name=f"test-{HOST}",
                user_id=OWNER if provider_installed else RESERVED_USER_LOCAL,
                provider="test",
            )
            task = tasks.create(
                uuid.uuid4().hex,
                "Reminder",
                "Review the files",
                "FREQ=DAILY;COUNT=1",
                None,
                identities.PROJECT_AGENT_ID,
                "UTC",
                kind="reminder",
                session_mode="continue",
                session_id=source.id,
                execution_target="managed_sandbox",
                host_id=HOST,
            )
            method, url, payload = "PATCH", f"{url}/{task.id}", {"host_id": HOST}
        elif operation == "create-sandbox":
            payload["execution_target"] = "managed_sandbox"
        elif operation == "session":
            url = "/v1/sessions"
            payload = {
                "agent_id": identities.PROJECT_AGENT_ID,
                "host_id": HOST,
                "workspace": "/work",
            }
        app.state.request_host_check = check
        host_frames.clear()
        runner_frames.clear()
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.request(method, url, json=payload)
        if operation == "create-sandbox":
            assert response.status_code == 422, response.text
            assert observed == []
            assert not [sql for sql in statements if "host" in sql.lower()]
            assert not [sql for sql in statements if is_write_statement(sql)]
            assert _snapshot(db_uri) == before
            assert _artifacts(tmp_path / "artifacts") == artifacts
            assert tasks.list() == []
            assert not host_frames
            assert not runner_frames
            return
        if provider_installed:
            assert response.status_code == 418, response.text
            assert response.json() == {"detail": DETAIL}
            assert response.headers["X-Host-Choice"] == "unavailable"
            assert _snapshot(db_uri) == before
            assert _artifacts(tmp_path / "artifacts") == artifacts
            assert not [sql for sql in statements if is_write_statement(sql)]
            assert not host_frames
            assert not runner_frames
        elif operation == "session":
            assert response.status_code == 201, response.text
            saved = conversations.get_conversation(response.json()["id"])
            assert saved is not None and saved.host_id == HOST
        else:
            assert response.status_code == 200, response.text
            saved_task = tasks.get(response.json()["id"])
            assert saved_task is not None and saved_task.host_id == HOST
            assert saved_task.user_id is None
        assert observed == [(RESERVED_USER_LOCAL if provider_installed else None, HOST)]


async def test_factory_identity_hook_receives_credential_principal(
    client_for: Any, db_uri: str, tmp_path: Path
) -> None:
    client = client_for(
        "factory", auth_provider=UnifiedAuthProvider(source="header", local_single_user=True)
    )
    app = client._transport.app
    created = await client.post(
        "/v1/projects", json={"name": "Board", "config": {"agent_id": identities.PROJECT_AGENT_ID}}
    )
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project_id, actor_user_id=RESERVED_USER_LOCAL, changes={"enabled": True}
    )
    headers = identities._agent_in(db_uri, project_id)
    del headers["X-Forwarded-Email"]
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=RESERVED_USER_LOCAL)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, OWNER, LEVEL_MANAGE, actor=RESERVED_USER_LOCAL)
    observed: list[tuple[str | None, str]] = []

    async def check(request: Request, user_id: str | None, host_id: str) -> None:
        assert request.app is app
        observed.append((user_id, host_id))
        if user_id == OWNER:
            await _refuse(request, user_id, host_id)

    app.state.request_host_check = check
    async with (
        _host_peers(app) as host_frames,
        _runner_peer(app, "identity-peer") as runner_frames,
    ):
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.post(
                f"/v1/projects/{project_id}/identities",
                json={"name": "Delegate", "session_overrides": {"host_id": HOST}},
                headers=headers,
            )
        assert response.status_code == 418, response.text
        assert observed == [(OWNER, HOST)]
        assert OWNER != RESERVED_USER_LOCAL
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames
