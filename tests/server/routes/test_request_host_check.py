"""Allowed/refused calls, resolved callers, and authorization order."""

from __future__ import annotations

import asyncio
import json
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from asgiref.testing import ApplicationCommunicator
from fastapi import FastAPI, HTTPException, Request
from starlette.requests import HTTPConnection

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


# Each family keeps the no-hook routes that pin the default behavior.
NO_HOOK_ROUTES = {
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
AUTH_ONLY_ROUTES = {
    "session-orchestrated",
    "session-explicit",
    "task-guarded-create",
    "task-guarded-update",
    "task-update-pause",
}


def _route_cases(rows: list[str], *, refused: bool = False) -> list[tuple[bool, str, str]]:
    return [
        (authenticated, row, mode)
        for authenticated in (True, False)
        for row in rows
        for mode in (("refuse",) if refused else ("absent", "allow"))
        if (mode != "absent" or (authenticated and row in NO_HOOK_ROUTES))
        and (authenticated or row not in AUTH_ONLY_ROUTES)
    ]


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


class _CountingAuthProvider(UnifiedAuthProvider):
    resolutions = 0

    def get_user_id(self, request: HTTPConnection) -> str | None:
        # Attribution precedes route matching; count the route's caller resolutions.
        if request.scope.get("route") is not None:
            self.resolutions += 1
        return super().get_user_id(request)


@dataclass
class _HostRoute:
    client: httpx.AsyncClient
    db_uri: str
    tmp_path: Path
    row: str
    mode: str
    caller: str | None
    provider: _CountingAuthProvider
    project_id: str
    identity_id: str
    source: Any
    target: Any
    runner_id: str
    host_frames: list[Any]
    runner_frames: list[Any]

    @property
    def app(self) -> FastAPI:
        return self.client._transport.app

    async def request(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        expected: int,
        *,
        headers: dict[str, str] | None = None,
        bundle: bool = False,
        expected_host: str = HOST,
    ) -> httpx.Response:
        observed: list[tuple[str | None, str]] = []
        loop = asyncio.get_running_loop()
        thread = threading.get_ident()

        async def check(request: Request, user_id: str | None, host_id: str) -> None:
            await asyncio.sleep(0)
            assert asyncio.get_running_loop() is loop
            assert threading.get_ident() == thread
            observed.append((user_id, host_id))
            assert request.app is self.app
            assert host_id == expected_host
            if self.mode == "refuse":
                await _refuse(request, user_id, host_id)

        if self.mode != "absent":
            self.app.state.request_host_check = check
        before = _snapshot(self.db_uri)
        artifacts = _artifacts(self.tmp_path / "artifacts")
        self.host_frames.clear()
        self.runner_frames.clear()
        before_tasks = asyncio.all_tasks()
        with recorded_statements(self.db_uri) as statements:
            if self.caller is not None and self.row.startswith("import"):
                unsigned = await self.client.request(
                    method, url, json=payload, headers={"X-Forwarded-Email": ""}
                )
                assert unsigned.status_code == 401, unsigned.text
                assert observed == []
                assert _snapshot(self.db_uri) == before
                assert _artifacts(self.tmp_path / "artifacts") == artifacts
                assert not [sql for sql in statements if is_write_statement(sql)]
                assert not self.host_frames
                assert not self.runner_frames
            self.provider.resolutions = 0
            if bundle:
                response = await post_session_bundle(
                    self.client.post,
                    url,
                    bundle_files(
                        {"config.yaml": identities._spec("upload", "harness: claude-sdk")}
                    ),
                    metadata=payload,
                )
            else:
                response = await asyncio.wait_for(
                    self.client.request(method, url, json=payload, headers=headers),
                    timeout=budget(20),
                )
            if self.caller is not None and self.row.startswith("import"):
                assert self.provider.resolutions == 1
            assert observed == ([] if self.mode == "absent" else [(self.caller, expected_host)])
            if self.mode == "refuse":
                pending = asyncio.all_tasks() - before_tasks
                if pending:
                    await asyncio.wait_for(asyncio.gather(*pending), timeout=budget(10))
                assert response.status_code == 418, response.text
                assert response.json() == {"detail": DETAIL}
                assert response.headers["X-Host-Choice"] == "unavailable"
                assert _snapshot(self.db_uri) == before
                assert _artifacts(self.tmp_path / "artifacts") == artifacts
                assert not [sql for sql in statements if is_write_statement(sql)]
                assert not self.host_frames
                assert not self.runner_frames
            else:
                assert response.status_code == expected, response.text
        return response


@pytest_asyncio.fixture
async def host_route(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    row: str,
    mode: str,
    authenticated: bool,
) -> AsyncIterator[_HostRoute]:
    provider = _CountingAuthProvider(source="header", local_single_user=False)
    client = client_for(
        "" if row == "project-update-off" else "factory,automations,automations_v2",
        scheduled_tasks=SqlAlchemyScheduledTaskStore(db_uri),
        authenticated=authenticated,
        auth_provider=provider,
    )
    caller = OWNER if authenticated else None
    app = client._transport.app
    client.headers.update(HEADERS)
    if row.startswith("import"):
        SqlAlchemyAgentStore(db_uri).create(
            builtin_agent_id("claude-native-ui"),
            name="import-native",
            bundle_location="builtin://claude-native-ui",
        )
    project_id, identity_id = await identities._project_with_identity(
        client,
        db_uri,
        factory_on=True,
        owner=caller,
    )
    app.state.host_store.upsert_on_connect(HOST, "test-host", OWNER)
    conversations = SqlAlchemyConversationStore(db_uri)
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
    permissions = SqlAlchemyPermissionStore(db_uri)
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
    SqlAlchemyProjectStore(db_uri).update(
        project_id,
        user_id=caller,
        config={
            "host_id": HOST,
            "workspace": "/work",
            "agent_id": identities.PROJECT_AGENT_ID,
            "factory": {"enabled": True},
        },
    )
    async with (
        _host_peers(app) as host_frames,
        _runner_peer(
            app, runner_id, owner=OWNER if authenticated else RESERVED_USER_LOCAL
        ) as runner_frames,
    ):
        yield _HostRoute(
            client,
            db_uri,
            tmp_path,
            row,
            mode,
            caller,
            provider,
            project_id,
            identity_id,
            source,
            target,
            runner_id,
            host_frames,
            runner_frames,
        )


IMPORT_ROUTES = ["import", "import-replace", "import-local", "import-stream"]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(IMPORT_ROUTES))
async def test_import_host_choices(host_route: _HostRoute) -> None:
    await _import_host_choice(host_route)


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"), _route_cases(IMPORT_ROUTES, refused=True)
)
async def test_import_host_refusals(host_route: _HostRoute) -> None:
    await _import_host_choice(host_route)


async def _import_host_choice(case: _HostRoute) -> None:
    url, expected = "/v1/imports", 201
    payload = {
        "source": "claude",
        "external_session_id": "remote-transcript",
        "host_id": HOST,
        "workspace": "/work",
        "items": ITEMS,
    }
    if case.row == "import-replace":
        previous = await case.client.post(url, json=payload)
        assert previous.status_code == 201, previous.text
        payload["force"] = True
    elif case.row in {"import-local", "import-stream"}:
        url = "/v1/imports/local" + ("/stream" if case.row == "import-stream" else "")
        payload, expected = {"host_id": HOST, "source": "claude", "limit": 2}, 200
    await case.request("POST", url, payload, expected)
    if case.mode != "refuse":
        imported = [
            item
            for item in SqlAlchemyConversationStore(case.db_uri).list_conversations(limit=100).data
            if item.external_session_id
        ]
        assert len(imported) == (2 if case.row in {"import-local", "import-stream"} else 1)
        assert all(item.host_id == HOST for item in imported)


PROJECT_ROUTES = [
    "project-create",
    "project-create-uuid",
    "project-create-enabled",
    "project-update",
    "project-resave",
    "project-update-off",
    "factory-enable",
]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(PROJECT_ROUTES))
async def test_project_host_choices(host_route: _HostRoute) -> None:
    await _project_host_choice(host_route)


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"), _route_cases(PROJECT_ROUTES, refused=True)
)
async def test_project_host_refusals(host_route: _HostRoute) -> None:
    await _project_host_choice(host_route)


async def _project_host_choice(case: _HostRoute) -> None:
    projects = SqlAlchemyProjectStore(case.db_uri)
    project = projects.get(case.project_id, user_id=case.caller)
    assert project is not None
    config = project.config
    if case.row == "factory-enable":
        SqlAlchemyFactorySettingsStore(case.db_uri).update(
            case.project_id,
            actor_user_id=case.caller,
            changes={"enabled": False},
        )
        method, url, payload = "PUT", f"/v1/projects/{case.project_id}/factory", {"enabled": True}
    else:
        method = "POST" if case.row.startswith("project-create") else "PATCH"
        url = "/v1/projects" + ("" if method == "POST" else f"/{case.project_id}")
        payload = {
            "config": dict(config)
            if case.row == "project-resave"
            else {**config, "workspace": "/another"}
        }
        if method == "POST":
            payload.update(
                name="New project", factory_enabled=case.row == "project-create-enabled"
            )
        if case.row == "project-create-uuid":
            payload["config"]["host_id"] = str(uuid.UUID(HOST)).upper()
    response = await case.request(method, url, payload, 200)
    if case.mode != "refuse":
        saved = projects.get(
            case.project_id if case.row == "factory-enable" else response.json()["id"],
            user_id=case.caller,
        )
        assert saved is not None
        if case.row == "factory-enable":
            assert saved.config["factory"]["enabled"] is True
        else:
            assert saved.config["host_id"] == payload["config"]["host_id"]


SESSION_ROUTES = [
    "session-json",
    "session-bundle",
    "session-bundle-requested",
    "session-orchestrated",
    "session-explicit",
    "session-requested",
    "fork",
    "move",
]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(SESSION_ROUTES))
async def test_session_host_choices(host_route: _HostRoute) -> None:
    await _session_host_choice(host_route)


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"), _route_cases(SESSION_ROUTES, refused=True)
)
async def test_session_host_refusals(host_route: _HostRoute) -> None:
    await _session_host_choice(host_route)


async def _session_host_choice(case: _HostRoute) -> None:
    conversations = SqlAlchemyConversationStore(case.db_uri)
    url, expected = "/v1/sessions", 201
    payload = {"agent_id": identities.PROJECT_AGENT_ID, "host_id": HOST, "workspace": "/work"}
    headers = {}
    requested = case.row in {"fork", "move", "session-requested", "session-bundle-requested"}
    if case.row in {"session-orchestrated", "session-explicit"}:
        url += "/orchestrated" + ("/host" if case.row == "session-explicit" else "")
        conversations.set_runner_id(case.source.id, case.runner_id)
        headers = {
            ORCHESTRATION_SOURCE_HEADER: case.source.id,
            RUNNER_TUNNEL_TOKEN_HEADER: "request-peer-token",
        }
    if requested:
        _sandbox(case.app)
        payload = {
            "agent_id": identities.PROJECT_AGENT_ID,
            "host_type": "managed",
            "host_id": FUTURE_HOST,
        }
        if case.row == "fork":
            url = f"/v1/sessions/{case.source.id}/fork"
            payload.pop("agent_id")
        elif case.row == "move":
            url = str(
                case.app.url_path_for("move_session_to_managed_host", session_id=case.source.id)
            )
            payload, expected = {"host_id": FUTURE_HOST}, 202
    bundle = case.row in {"session-bundle", "session-bundle-requested"}
    if bundle:
        payload.pop("agent_id")
    response = await case.request(
        "POST",
        url,
        payload,
        expected,
        headers=headers,
        bundle=bundle,
        expected_host=FUTURE_HOST if requested else HOST,
    )
    if case.mode != "refuse":
        selected = response.json().get("id") or response.json().get("session_id")
        if requested:
            launch = case.app.state.managed_launches.get(selected)
            if launch is not None:
                await asyncio.wait_for(launch.settled.wait(), timeout=budget(10))
            assert (
                conversations.get_conversation(selected).labels[REQUESTED_HOST_ID_LABEL_KEY]
                == FUTURE_HOST
            )
        else:
            assert conversations.get_conversation(selected).host_id == HOST


TASK_ROUTES = [
    "task-create",
    "task-update",
    "task-update-reminder",
    "task-update-pause",
    "task-clone",
    "task-clone-no-body",
    "task-clone-null-host",
    "task-guarded-create",
    "task-guarded-update",
]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(TASK_ROUTES))
async def test_task_host_choices(host_route: _HostRoute) -> None:
    await _task_host_choice(host_route)


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(TASK_ROUTES, refused=True))
async def test_task_host_refusals(host_route: _HostRoute) -> None:
    await _task_host_choice(host_route)


async def _task_host_choice(case: _HostRoute) -> None:
    tasks = SqlAlchemyScheduledTaskStore(case.db_uri)
    conversations = SqlAlchemyConversationStore(case.db_uri)
    method, url = "POST", "/v1/scheduled-tasks"
    payload = {
        "name": "Review",
        "prompt": "Review the files",
        "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
        "timezone": "UTC",
        "agent_id": identities.PROJECT_AGENT_ID,
        "host_id": HOST,
        "workspace": "/work",
    }
    if "guarded" in case.row or case.row == "task-update-pause":
        payload.update(
            session_mode="continue", session_id=case.source.id, project_id=case.project_id
        )
    if case.row == "task-update-reminder":
        case.app.state.host_store.reserve_sandbox_host(
            host_id=HOST,
            name=f"test-{HOST}",
            user_id=case.caller or RESERVED_USER_LOCAL,
            provider="test",
        )
        task = tasks.create(
            uuid.uuid4().hex,
            "Reminder",
            "Review the files",
            "FREQ=DAILY;COUNT=1",
            case.caller,
            identities.PROJECT_AGENT_ID,
            "UTC",
            kind="reminder",
            session_mode="continue",
            session_id=case.source.id,
            execution_target="managed_sandbox",
            host_id=HOST,
        )
        method, url, payload = "PATCH", f"{url}/{task.id}", {"host_id": HOST}
    elif case.row in {
        "task-update",
        "task-clone",
        "task-clone-no-body",
        "task-clone-null-host",
        "task-guarded-update",
        "task-update-pause",
    }:
        created = await case.client.post(url, json=payload)
        assert created.status_code == 200, created.text
        url += f"/{created.json()['id']}"
        if case.row.startswith("task-clone"):
            url += "/clone"
            payload = {"host_id": None if case.row == "task-clone-null-host" else HOST}
        else:
            method, payload = "PATCH", {"host_id": HOST, "workspace": "/work"}
            if case.row == "task-update-pause":
                payload["state"] = "paused"
    headers = {}
    if "guarded" in case.row or case.row == "task-update-pause":
        conversations.set_runner_id(case.source.id, case.runner_id)
        headers = {
            ORCHESTRATION_SOURCE_HEADER: case.source.id,
            RUNNER_TUNNEL_TOKEN_HEADER: "request-peer-token",
        }
        if "guarded" in case.row:
            url += "/guarded"
    response = await case.request(
        method,
        url,
        None if case.row == "task-clone-no-body" else payload,
        200,
        headers=headers,
    )
    if case.mode != "refuse":
        saved = tasks.get(response.json()["id"])
        assert saved.host_id == HOST
        if case.row == "task-update-pause":
            assert saved.state == "paused"
        if case.row == "task-update-reminder":
            assert saved.kind == "reminder" and saved.session_id == case.source.id
        if case.row in {"task-update-pause", "task-update-reminder"}:
            assert not case.host_frames
            assert not case.runner_frames


IDENTITY_ROUTES = ["identity-create", "identity-update", "identity-resave"]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(IDENTITY_ROUTES))
async def test_identity_host_choices(host_route: _HostRoute) -> None:
    await _identity_host_choice(host_route)


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"), _route_cases(IDENTITY_ROUTES, refused=True)
)
async def test_identity_host_refusals(host_route: _HostRoute) -> None:
    await _identity_host_choice(host_route)


async def _identity_host_choice(case: _HostRoute) -> None:
    identity_store = SqlAlchemyProjectIdentityStore(case.db_uri)
    if case.row == "identity-resave":
        identity_store.update_identity(
            case.project_id,
            case.identity_id,
            actor_user_id=case.caller,
            session_overrides={"host_id": HOST},
        )
    method = "POST" if case.row == "identity-create" else "PATCH"
    url = f"/v1/projects/{case.project_id}/identities" + (
        "" if method == "POST" else f"/{case.identity_id}"
    )
    response = await case.request(
        method, url, {"name": "Role", "session_overrides": {"host_id": HOST}}, 200
    )
    if case.mode != "refuse":
        saved = identity_store.get_identity(case.project_id, response.json()["id"])
        assert saved is not None and saved.session_overrides["host_id"] == HOST


TRANSFER_ROUTES = ["transfer", "transfer-inherited"]


@pytest.mark.parametrize(("authenticated", "row", "mode"), _route_cases(TRANSFER_ROUTES))
async def test_transfer_host_choices(host_route: _HostRoute) -> None:
    await _transfer_host_choice(host_route)


@pytest.mark.parametrize(
    ("authenticated", "row", "mode"), _route_cases(TRANSFER_ROUTES, refused=True)
)
async def test_transfer_host_refusals(host_route: _HostRoute) -> None:
    await _transfer_host_choice(host_route)


async def _transfer_host_choice(case: _HostRoute) -> None:
    response = await case.request(
        "POST",
        f"/v1/sessions/{case.source.id}/resources/terminals/terminal-main/transfer",
        {"target_session_id": case.target.id},
        200,
    )
    if case.mode != "refuse":
        terminal = response.json()
        assert terminal == {
            "id": "terminal-main",
            "session_id": case.target.id,
            "type": "terminal",
        }
        saved = SqlAlchemyConversationStore(case.db_uri).get_conversation(terminal["session_id"])
        assert saved is not None and saved.id == case.target.id
        assert (saved.host_id, saved.workspace, saved.git_branch) == (
            (None, None, None) if case.row == "transfer-inherited" else (HOST, "/work", None)
        )
        assert any(
            isinstance(frame, RequestFrame) and frame.path.endswith("/transfer")
            for frame in case.runner_frames
        )


@pytest.mark.parametrize(
    ("row", "admitted"),
    [
        (row, admitted)
        for row in [
            "project-update",
            "identity-create",
            "identity-update",
            "identity-keep",
            "identity-clear",
        ]
        for admitted in [False, True]
        if not (admitted and row in {"identity-keep", "identity-clear"})
    ],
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
    # Naming the stored host must not add SQL.
    assert len(statements) == (39 if owner_edit else 32)
    assert len(identity_reads) == (7 if owner_edit else 5)


@pytest.mark.parametrize("hook_installed", [False, True])
@pytest.mark.parametrize("edit", ["harness", "permission_mode", "agent_id"])
async def test_identity_resend_read_counts(
    client_for: Any, db_uri: str, hook_installed: bool, edit: str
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

    app.state.factory.factory_team = lambda _project: FactoryTeam("project-group", OWNER, HOST)
    if hook_installed:
        app.state.request_host_check = _refuse
    payload = {"session_overrides": {**overrides, "model": "updated-model"}}
    if edit != "harness":
        payload["session_overrides"].pop("harness")
    if edit == "permission_mode":
        payload["session_overrides"]["permission_mode"] = None
    elif edit == "agent_id":
        payload["agent_id"] = identities.PROJECT_AGENT_ID
    with recorded_statements(db_uri, own_work_only=True) as statements:
        response = await client.patch(
            f"/v1/projects/{project_id}/identities/{identity_id}",
            json=payload,
            headers={"X-Forwarded-Email": identities.BOB},
        )
    assert response.status_code == 200, response.text
    saved = identity_store.get_identity(project_id, identity_id)
    assert saved is not None
    assert saved.session_overrides == {**overrides, "model": "updated-model"}
    assert saved.agent_id == (
        identities.PROJECT_AGENT_ID if edit == "agent_id" else identities.IDENTITY_AGENT_ID
    )
    identity_reads = [sql for sql in statements if "FROM project_identities" in sql]
    expected_reads = 6 if edit == "agent_id" else 5
    assert len(identity_reads) == expected_reads + int(hook_installed)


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


async def test_foreign_host_session_create_reaches_hook(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
) -> None:
    await _session_placement_refusal(client_for, db_uri, tmp_path, "create", OTHER_HOST, 418)


async def test_session_patch_rejects_host_placement(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
) -> None:
    await _session_placement_refusal(client_for, db_uri, tmp_path, "patch", OTHER_HOST, 422)


async def test_transfer_requires_host_ownership(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
) -> None:
    await _session_placement_refusal(client_for, db_uri, tmp_path, "transfer", OTHER_HOST, 403)


@pytest.mark.parametrize("host_id, expected", [(FUTURE_HOST, 418), (OTHER_HOST, 409)])
async def test_foreign_host_fork_ordering(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    host_id: str,
    expected: int,
) -> None:
    await _session_placement_refusal(client_for, db_uri, tmp_path, "fork", host_id, expected)


@pytest.mark.parametrize("host_id", [FUTURE_HOST, OTHER_HOST])
async def test_foreign_host_move_reaches_hook(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    host_id: str,
) -> None:
    await _session_placement_refusal(client_for, db_uri, tmp_path, "move", host_id, 418)


async def _session_placement_refusal(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    operation: str,
    host_id: str,
    expected: int,
) -> None:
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
    method, url = "POST", "/v1/sessions"
    payload = {"agent_id": identities.PROJECT_AGENT_ID, "host_id": host_id, "workspace": "/work"}
    if operation == "patch":
        method, url, payload = "PATCH", f"/v1/sessions/{target.id}", {"host_id": host_id}
    elif operation == "transfer":
        url = f"/v1/sessions/{source.id}/resources/terminals/terminal-main/transfer"
        payload = {"target_session_id": target.id}
    elif operation == "fork":
        url = f"/v1/sessions/{source.id}/fork"
        payload = {"host_type": "managed", "host_id": host_id}
    elif operation == "move":
        url = str(app.url_path_for("move_session_to_managed_host", session_id=target.id))
        payload = {"host_id": host_id}
    async with (
        _host_peers(app) as host_frames,
        _runner_peer(app, "placement-runner") as runner_frames,
    ):
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.request(method, url, json=payload)
        assert response.status_code == expected, response.text
        assert observed == ([(OWNER, host_id)] if expected == 418 else [])
        if expected == 403:
            assert response.json() == {"detail": "not your host"}
        if expected == 418:
            assert response.json() == {"detail": DETAIL}
            assert response.headers["X-Host-Choice"] == "unavailable"
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames


@pytest.mark.parametrize("hook_installed", [False, True])
async def test_project_resend_conflicts_after_owner_runtime_edit(
    client_for: Any,
    db_uri: str,
    tmp_path: Path,
    hook_installed: bool,
) -> None:
    class RacingProjectStore(SqlAlchemyProjectStore):
        owner_config: dict[str, Any] | None = None
        after_owner: dict[str, list[Any]]
        manager_statements: list[str]

        def update(self, project_id: str, **kwargs: Any) -> Any:
            if self.owner_config is None:
                return super().update(project_id, **kwargs)
            config, self.owner_config = self.owner_config, None
            SqlAlchemyProjectStore(db_uri).update(project_id, user_id=OWNER, config=config)
            self.after_owner = _snapshot(db_uri)
            with recorded_statements(db_uri, own_work_only=True) as statements:
                self.manager_statements = statements
                return super().update(project_id, **kwargs)

    projects = RacingProjectStore(db_uri)
    client = client_for("factory", projects=projects)
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, _identity_id = await identities._project_with_identity(
        client,
        db_uri,
        factory_on=True,
    )
    project = projects.get(project_id, user_id=OWNER)
    assert project is not None
    checked = {**project.config, "host_id": HOST, "workspace": "/work"}
    project = projects.update(project_id, user_id=OWNER, config=checked)
    assert project is not None
    SqlProjectShareProvider(db_uri).grant(project, identities.BOB, LEVEL_MANAGE, actor=OWNER)
    record_project_team(db_uri, project_id, "project-group")
    app.state.factory.factory_team = lambda _project: FactoryTeam("project-group", OWNER, HOST)
    if hook_installed:
        app.state.request_host_check = _refuse
    projects.owner_config = {**checked, "host_id": OTHER_HOST}
    artifacts = _artifacts(tmp_path / "artifacts")
    response = await client.patch(
        f"/v1/projects/{project_id}",
        json={"name": "Stale rename", "config": checked},
        headers={"X-Forwarded-Email": identities.BOB},
    )
    assert response.status_code == 409, response.text
    assert _snapshot(db_uri) == projects.after_owner
    assert _artifacts(tmp_path / "artifacts") == artifacts
    assert not [sql for sql in projects.manager_statements if is_write_statement(sql)]
    saved = projects.get(project_id, user_id=OWNER)
    assert saved is not None and saved.config == {**checked, "host_id": OTHER_HOST}
    assert saved.name == project.name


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


# Pins Factory-on (Manager lookup); off, the hook runs first as the caller's own principal.
async def test_project_authorization_precedes_hook(
    client_for: Any, db_uri: str, tmp_path: Path
) -> None:
    client = client_for("factory")
    client.headers.update(HEADERS)
    app = client._transport.app
    project_id, _identity_id = await identities._project_with_identity(
        client, db_uri, factory_on=True
    )
    observed: list[tuple[str | None, str]] = []

    async def check(request: Request, user_id: str | None, host_id: str) -> None:
        observed.append((user_id, host_id))
        await _refuse(request, user_id, host_id)

    app.state.request_host_check = check
    async with _host_peers(app) as host_frames, _runner_peer(app, "project-peer") as runner_frames:
        before = _snapshot(db_uri)
        artifacts = _artifacts(tmp_path / "artifacts")
        with recorded_statements(db_uri) as statements:
            response = await client.patch(
                f"/v1/projects/{project_id}",
                json={"config": {"host_id": HOST, "workspace": "/work"}},
                headers={"X-Forwarded-Email": identities.BOB},
            )
        assert response.status_code == 404, response.text
        assert observed == []
        assert _snapshot(db_uri) == before
        assert _artifacts(tmp_path / "artifacts") == artifacts
        assert not [sql for sql in statements if is_write_statement(sql)]
        assert not host_frames
        assert not runner_frames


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
@pytest.mark.parametrize("operation", ["create", "clone", "update", "update-reminder", "session"])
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
