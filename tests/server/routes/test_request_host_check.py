"""An extension point for deployments that restrict which hosts a caller may use."""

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
from omnigent.server.auth import LEVEL_OWNER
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


@pytest.mark.parametrize("host_id", [HOST, str(uuid.UUID(HOST)).upper(), "host-choice"])
async def test_async_hook_contract(host_id: str) -> None:
    app = FastAPI()
    request = Request({"type": "http", "app": app})
    loop = asyncio.get_running_loop()
    thread = threading.get_ident()
    observed = []

    async def check(incoming: Request, selected: str) -> None:
        await asyncio.sleep(0)
        observed.append((incoming, selected, asyncio.get_running_loop(), threading.get_ident()))

    app.state.request_host_check = check
    assert await check_request_host(request, host_id) is None
    assert observed == [(request, HOST if host_id != "host-choice" else host_id, loop, thread)]


async def test_no_hook_contract() -> None:
    request = Request({"type": "http", "app": FastAPI()})
    assert await check_request_host(request, HOST) is None


async def test_hook_exception_contract() -> None:
    app = FastAPI()
    request = Request({"type": "http", "app": app})
    error = HTTPException(418, detail=DETAIL, headers=ERROR_HEADERS)

    async def check(_request: Request, _host_id: str) -> None:
        raise error

    app.state.request_host_check = check
    with pytest.raises(HTTPException) as caught:
        await check_request_host(request, HOST)
    assert caught.value is error
    assert (error.status_code, error.detail, error.headers) == (418, DETAIL, ERROR_HEADERS)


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
                            name="test-host",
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
async def _runner_peer(app: FastAPI, runner_id: str) -> AsyncIterator[list[Any]]:
    register_test_runner(app, runner_id, owner=OWNER, harnesses=["claude-sdk"])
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


async def _refuse(_request: Request, _host_id: str) -> None:
    raise HTTPException(418, detail=DETAIL, headers=ERROR_HEADERS)


ROWS = [
    "import",
    "import-replace",
    "import-local",
    "import-stream",
    "project-create",
    "project-create-enabled",
    "project-update",
    "project-resave",
    "project-update-off",
    "factory-enable",
    "session-json",
    "session-bundle",
    "session-orchestrated",
    "session-explicit",
    "session-requested",
    "task-create",
    "task-update",
    "task-clone",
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


@pytest.mark.parametrize("mode", ["absent", "allow", "refuse"])
@pytest.mark.parametrize("row", ROWS)
async def test_request_host_grid(
    client_for: Any, db_uri: str, tmp_path: Path, row: str, mode: str
) -> None:
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    client = client_for(
        "" if row == "project-update-off" else "factory,automations,automations_v2",
        scheduled_tasks=tasks,
    )
    app = client._transport.app
    client.headers.update(HEADERS)
    if row.startswith("import"):
        SqlAlchemyAgentStore(db_uri).create(
            builtin_agent_id("claude-native-ui"),
            name="import-native",
            bundle_location="builtin://claude-native-ui",
        )
    project_id, identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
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
        harness_override="claude-native" if "guarded" in row else "claude-sdk",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["auto"]
        if "guarded" in row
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
    projects.update(project_id, user_id=OWNER, config=config)
    if row == "factory-enable":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=OWNER, changes={"enabled": False}
        )
    if row == "identity-resave":
        identity_store.update_identity(
            project_id, identity_id, actor_user_id=OWNER, session_overrides={"host_id": HOST}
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
        if row == "session-bundle":
            payload.pop("agent_id")
        if row == "session-requested":
            payload = {
                "agent_id": identities.PROJECT_AGENT_ID,
                "host_type": "managed",
                "host_id": FUTURE_HOST,
            }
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
        if "guarded" in row:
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
    async with _host_peers(app) as host_frames, _runner_peer(app, runner_id) as runner_frames:
        if row in {"task-update", "task-clone", "task-guarded-update"}:
            created = await client.post(url, json=payload)
            assert created.status_code == 200, created.text
            url += f"/{created.json()['id']}"
            if row == "task-clone":
                url += "/clone"
                payload = {"host_id": HOST}
            else:
                method, payload = "PATCH", {"host_id": HOST, "workspace": "/work"}
        headers = {}
        if "guarded" in row or row in {"session-orchestrated", "session-explicit"}:
            conversations.set_runner_id(source.id, runner_id)
            headers = {
                ORCHESTRATION_SOURCE_HEADER: source.id,
                RUNNER_TUNNEL_TOKEN_HEADER: "request-peer-token",
            }
            if "guarded" in row:
                url += "/guarded"
        if row in {"fork", "move", "session-requested"}:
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
        if mode != "absent":

            async def check(request: Request, host_id: str) -> None:
                assert request.app is app
                assert host_id == (
                    FUTURE_HOST if row in {"fork", "move", "session-requested"} else HOST
                )
                if mode == "refuse":
                    await _refuse(request, host_id)

            app.state.request_host_check = check
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        host_frames.clear()
        runner_frames.clear()
        before_tasks = asyncio.all_tasks()
        with recorded_statements(db_uri) as statements:
            if row == "session-bundle":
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
                    client.request(method, url, json=payload, headers=headers), timeout=budget(20)
                )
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
                    saved = projects.get(response.json()["id"], user_id=OWNER)
                    assert saved is not None and saved.config["host_id"] == HOST
                elif row == "factory-enable":
                    saved = projects.get(project_id, user_id=OWNER)
                    assert saved is not None and saved.config["factory"]["enabled"] is True
                elif row.startswith("identity-"):
                    saved = identity_store.get_identity(project_id, response.json()["id"])
                    assert saved is not None and saved.session_overrides["host_id"] == HOST
                elif row.startswith("task-"):
                    assert tasks.get(response.json()["id"]).host_id == HOST
                elif row.startswith("transfer"):
                    assert conversations.get_conversation(target.id).host_id == (
                        None if row == "transfer-inherited" else HOST
                    )
                    assert any(
                        isinstance(frame, RequestFrame) and frame.path.endswith("/transfer")
                        for frame in runner_frames
                    )
                elif row in {"fork", "move", "session-requested"}:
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


async def test_session_placement_refusals(client_for: Any, db_uri: str, tmp_path: Path) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    source = conversations.create_conversation(
        agent_id=identities.PROJECT_AGENT_ID, host_id=OTHER_HOST, workspace="/work"
    )
    target = conversations.create_conversation(agent_id=identities.PROJECT_AGENT_ID)
    for conversation in (source, target):
        permissions.grant(OWNER, conversation.id, LEVEL_OWNER)
    app.state.request_host_check = _refuse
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
            418,
        ),
        *[
            (
                "POST",
                f"/v1/sessions/{source.id}/fork",
                {"host_type": "managed", "host_id": host_id},
                418,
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
            with recorded_statements(db_uri) as statements:
                response = await client.request(method, url, json=payload)
            assert response.status_code == expected, response.text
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
