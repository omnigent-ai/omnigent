"""The project plane serves one existing read without session workers."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.planes.guards import CONVERSATION_READS, PlaneWriteError
from omnigent.planes.routes import (
    PROJECT_SERVED_NOW,
    SHARED_ROUTES,
    record_route_planes,
    route_identity,
)
from omnigent.server import app as app_module
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import ALICE, AS_ALICE, AS_BOB, _app

FACTORY_PATH = "/v1/projects/{project_id}/factory"


@pytest.fixture
def plane_app(runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened = []

    def build(plane: str | None, features: str = "factory") -> FastAPI:
        app, _ = _app(db_uri, tmp_path, features + ",two_plane", plane=plane)
        opened.append(app)
        return app

    yield build
    for app in opened:
        app.state.factory.close()


def _routes(app: FastAPI) -> list[tuple[str, tuple[str, ...], Any]]:
    return [
        (
            route.path,
            tuple(sorted(getattr(route, "methods", ()) or ())),
            getattr(route, "endpoint", None),
        )
        for route in app.routes
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["session", "project"])
@pytest.mark.parametrize("protocol", ["http", "websocket"])
@pytest.mark.parametrize("forwarded", [False, True])
async def test_live_plane_request_gate_is_inert(
    plane_app, db_uri: str, plane, protocol, forwarded
) -> None:
    # Raw ASGI budgets catch WebSocket bypasses and middleware tasks hidden by HTTP tests.
    import asyncio
    from threading import enumerate as threads

    from omnigent.server.feature_flags import resolve_feature_flags
    from tests._helpers.statements import recorded_statements

    app = plane_app(plane)
    if forwarded:
        from omnigent.planes.listeners import install_forwarding
        from omnigent.planes.supervisor import ChildTransport

        install_forwarding(
            app,
            plane,
            ChildTransport(
                "plane-test-token", "unused-session.sock", "unused-project.sock", -1, None
            ),
        )
    app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    before_tasks = asyncio.all_tasks()
    before_timers = set(vars(asyncio.get_running_loop())["_scheduled"])
    before_threads = set(threads())
    with recorded_statements(db_uri) as statements:
        await app(
            {
                "type": protocol,
                "path": "/v1/projects/missing/factory",
                "method": "GET",
                "headers": [],
            },
            receive,
            send,
        )
    assert statements == []
    assert asyncio.all_tasks() == before_tasks
    assert set(vars(asyncio.get_running_loop())["_scheduled"]) == before_timers
    assert set(threads()) == before_threads
    if protocol == "http":
        assert messages[0]["status"] == 503
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory,two_plane"})
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (
                await client.get("/health", headers={"X-Omnigent-Plane-Token": "plane-test-token"})
            ).status_code == 200
    else:
        assert messages == [{"type": "websocket.close", "code": 1013}]

        if forwarded and plane == "project":
            return

        @app.websocket("/gate-probe")
        async def probe(websocket: WebSocket):
            await websocket.accept()
            try:
                while True:
                    await websocket.send_text(await websocket.receive_text())
            except WebSocketDisconnect:
                pass

        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory,two_plane"})
        messages.clear()
        incoming = [
            {"type": "websocket.connect"},
            {"type": "websocket.receive", "text": "allowed"},
            {"type": "websocket.receive", "text": "blocked"},
        ]

        async def live_receive():
            return incoming.pop(0)

        async def live_send(message):
            messages.append(message)
            if message.get("text") == "allowed":
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})

        await app(
            {
                "type": "websocket",
                "path": "/gate-probe",
                "headers": [],
                "query_string": b"",
                "scheme": "ws",
                "subprotocols": [],
            },
            live_receive,
            live_send,
        )
        assert [message.get("text") for message in messages if "text" in message] == ["allowed"]
        assert messages[-1] == {"type": "websocket.close", "code": 1013}
        assert incoming == [{"type": "websocket.receive", "text": "blocked"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["stream", "fixed"])
@pytest.mark.parametrize("forwarded", [False, True])
async def test_live_disable_aborts_http_bodies_without_truncating_a_declared_length(
    plane_app, kind, forwarded
):
    # Aborting a stream must not turn a started fixed-length response into an empty success.
    from starlette.responses import Response, StreamingResponse

    from omnigent.planes.guards import _PlaneDisabled
    from omnigent.server.feature_flags import resolve_feature_flags

    app = plane_app("session")
    closed = []

    async def content(request):
        try:
            for value in (b"allowed", b"blocked"):
                if await request.is_disconnected():
                    return
                yield value
        finally:
            closed.append(True)

    @app.get("/gate-http-body")
    async def body(request: Request):
        if kind == "fixed":
            return Response(b"blocked")
        return StreamingResponse(content(request))

    if forwarded:
        from omnigent.planes.listeners import install_forwarding
        from omnigent.planes.supervisor import ChildTransport

        install_forwarding(
            app,
            "session",
            ChildTransport(
                "plane-test-token", "unused-session.sock", "unused-project.sock", -1, None
            ),
        )
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)
        if (kind == "fixed" and message["type"] == "http.response.start") or message.get(
            "body"
        ) == b"allowed":
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "factory"})

    with pytest.raises((_PlaneDisabled, ExceptionGroup)):
        await app(
            {
                "type": "http",
                "asgi": {"spec_version": "2.4"},
                "path": "/gate-http-body",
                "method": "GET",
                "headers": [],
                "query_string": b"",
            },
            receive,
            send,
        )
    assert not any(message.get("body") == b"blocked" for message in messages)
    assert not any(
        message["type"] == "http.response.body" and not message.get("more_body")
        for message in messages
    )
    if kind == "stream":
        assert closed == [True]


def test_default_and_all_mount_the_same_routes(plane_app, monkeypatch) -> None:
    # Plane selection is CLI-only; no module may read an environment override.
    monkeypatch.setenv("OMNIGENT_PLANE", "project")
    default = plane_app(None)
    explicit = plane_app("all")

    # Inline endpoint closures differ; their module and qualified names must agree.
    def describe(app):
        return [
            (
                path,
                methods,
                (getattr(endpoint, "__module__", None), getattr(endpoint, "__qualname__", None)),
            )
            for path, methods, endpoint in _routes(app)
        ]

    assert describe(default) == describe(explicit)
    assert any(path == "/v1/sessions" for path, _, _ in _routes(default))
    assert any(path == FACTORY_PATH and "GET" in methods for path, methods, _ in _routes(default))


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session", "project"])
async def test_plane_store_write_contract(plane_app, db_uri: str, plane: str) -> None:
    # App wiring can retain an unguarded store even when a standalone wrapper looks correct.
    seeded = SqlAlchemyConversationStore(db_uri).create_conversation(title="Existing session")
    app = plane_app(plane)
    factory = app.state.factory
    store = factory.conversation_store
    assert store is not None
    assert store.get_conversation(seeded.id).title == "Existing session"
    if plane == "project":
        for name in dir(ConversationStore):
            if not name.startswith("_") and callable(getattr(ConversationStore, name)):
                if name not in CONVERSATION_READS:
                    with pytest.raises(PlaneWriteError, match=f"conversation.{name}.*read-only"):
                        getattr(store, name)
        with pytest.raises(PlaneWriteError, match=r"future_write.*read-only"):
            store.future_write()
    else:
        created = store.create_conversation(title="Write contract")
        assert store.get_conversation(created.id) is not None
    # Factory settings are unlisted today, so their writes remain available in every mode.
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Write contract", ALICE)
    updated = factory.settings.update(project.id, actor_user_id=ALICE, changes={"enabled": True})
    assert updated.config["factory"]["enabled"] is True
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.factory.access import FactoryCaller
    from omnigent.factory.identity_sessions import start_identity_session
    from omnigent.server.auth import LEVEL_MANAGE
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    identity = factory.identities.create_identity(project.id, actor_user_id=ALICE, name="Reviewer")
    if plane == "project":
        # A future route move must refuse a missing transport, not create in the read-only process.
        with pytest.raises(OmnigentError) as error:
            await start_identity_session(
                Request({"type": "http", "app": app, "headers": []}),
                factory,
                FactoryCaller(ALICE, updated, LEVEL_MANAGE),
                identity.id,
            )
        assert error.value.code == ErrorCode.RUNNER_UNAVAILABLE
        assert "session-plane client" in str(error.value)
    else:
        role_session = store.create_conversation(
            project_id=project.id,
            labels={PROJECT_IDENTITY_LABEL_KEY: identity.id},
        )
        assert factory.identities.set_active_session(
            project.id, identity.id, role_session.id, expected=None
        )
        assert await store.delete_conversation(role_session.id)
        assert factory.identities.get_identity(project.id, identity.id).active_session_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["project", "session"])
@pytest.mark.parametrize("web_ui", [False, True], ids=["api-only", "with-web-ui"])
async def test_plane_route_mounting(
    plane_app,
    db_uri: str,
    plane: str,
    web_ui: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ui = tmp_path / "web-ui"
    if web_ui:
        ui.mkdir()
        (ui / "index.html").write_text("<!doctype html><title>Test UI</title>")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", ui)
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project.id, actor_user_id=ALICE, changes={"enabled": True}
    )
    app = plane_app(plane)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        factory = await client.get(FACTORY_PATH.format(project_id=project.id), headers=AS_ALICE)
        assert factory.status_code == (200 if plane == "project" else 404), factory.text
        if plane == "session":
            updated = await client.put(
                FACTORY_PATH.format(project_id=project.id),
                json={"enabled": False},
                headers=AS_ALICE,
            )
            assert updated.status_code == 200, updated.text
            assert updated.json()["enabled"] is False
        sessions = await client.get("/v1/sessions", headers=AS_ALICE)
        assert sessions.status_code == (404 if plane == "project" else 200), sessions.text
    routes = {(path, method) for path, methods, _ in _routes(app) for method in methods}
    recorded = record_route_planes(app.routes)
    if plane == "project":
        assert {route_identity(entry.route) for entry in recorded} == PROJECT_SERVED_NOW | set(
            SHARED_ROUTES
        )
        assert routes == {(FACTORY_PATH, "GET"), ("/health", "GET")}
        assert len(app.routes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["flag", "opt-in", "permission"])
async def test_project_plane_keeps_existing_factory_gates(
    plane_app, db_uri: str, failure: str
) -> None:
    """Project plane keeps existing factory gates."""
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    if failure != "opt-in":
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project.id, actor_user_id=ALICE, changes={"enabled": True}
        )
    responses = []
    for plane in ("all", "project"):
        app = plane_app(plane, "-factory" if failure == "flag" else "factory")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            result = await client.get(
                FACTORY_PATH.format(project_id=project.id),
                headers=AS_BOB if failure == "permission" else AS_ALICE,
            )
            responses.append((result.status_code, result.json()))
    assert responses[0] == responses[1]
    assert responses[0][0] in (403, 404)


def test_unknown_plane_refuses_startup(plane_app) -> None:
    with pytest.raises(ValueError, match=r"plane.*session.*project.*all"):
        plane_app("unknown")


@pytest.mark.asyncio
async def test_project_lifespan_starts_no_application_workers(
    plane_app, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
    from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper

    started = []

    def forbidden(*args, **kwargs):
        started.append(1)
        raise AssertionError("Project plane started an application worker or seeder")

    monkeypatch.setattr(HarnessProcessManager, "start", forbidden)
    monkeypatch.setattr(FactoryNotifications, "start", forbidden)
    monkeypatch.setattr(FactoryRuntime, "start_beta_hooks", forbidden)
    monkeypatch.setattr(FactoryRuntime, "start_beta_retention", forbidden)
    monkeypatch.setattr(ManagedSandboxReaper, "start", forbidden)
    monkeypatch.setattr(app_module, "_ensure_default_agents", forbidden)
    caplog.set_level("INFO", logger=app_module.__name__)
    app = plane_app("project")
    async with app.router.lifespan_context(app):
        assert started == []
        for name in (
            "harness_process_manager",
            "scheduled_task_scheduler",
            "managed_sandbox_reaper",
            "factory_retention_task",
        ):
            assert getattr(app.state, name, None) is None
    assert started == []
    assert caplog.messages.count("Starting server plane: project") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("plane", ["all", "session"])
async def test_session_plane_keeps_the_existing_worker_lifespan(
    plane_app, monkeypatch: pytest.MonkeyPatch, plane: str
) -> None:
    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

    started = []

    async def harness_start(self):
        started.append("harness")

    def seed(*args, **kwargs):
        started.append("seed")
        return frozenset()

    monkeypatch.setattr(HarnessProcessManager, "start", harness_start)
    monkeypatch.setattr(app_module, "_ensure_default_agents", seed)
    monkeypatch.setattr(
        FactoryRuntime, "start_beta_hooks", lambda self: started.append("beta-hooks")
    )
    monkeypatch.setattr(
        FactoryRuntime, "start_beta_retention", lambda self, **kwargs: started.append("retention")
    )
    monkeypatch.setattr(
        FactoryNotifications, "start", lambda self, **kwargs: started.append("notifications")
    )
    app = plane_app(plane)
    async with app.router.lifespan_context(app):
        assert started == ["harness", "seed", "beta-hooks", "retention", "notifications"]
