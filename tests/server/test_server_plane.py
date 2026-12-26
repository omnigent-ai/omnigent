"""The project plane serves one existing read without session workers."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.ticket_store import (
    NOTIFICATION_PENDING,
    NOTIFICATION_QUEUED,
    NOTIFICATION_ROUTER_PENDING,
)
from omnigent.planes.api import TurnDeliveryRequest
from omnigent.planes.guards import CONVERSATION_READS, PlaneWriteError
from omnigent.planes.routes import (
    FACTORY_SETTINGS_ROUTE,
    PROJECT_SERVED_NOW,
    SHARED_ROUTES,
    iter_effective_routes,
    record_route_planes,
    route_identity,
)
from omnigent.server import app as app_module
from omnigent.server import session_live_state
from omnigent.server.auth import LEVEL_OWNER
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements
from tests.server.test_factory_access import ALICE, AS_ALICE, AS_BOB, _app

FACTORY_PATH = "/v1/projects/{project_id}/factory"
# Ticket writes the project plane serves, so their events are planned after commit.
PROJECT_TICKET_WRITES = {
    ("/v1/projects/{project_id}/tickets:delete-all", "POST"),
    ("/v1/projects/{project_id}/tickets", "POST"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}", "PATCH"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/owner", "POST"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/comments", "POST"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/sign-offs", "POST"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/sessions/{session_id}", "PUT"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/sessions/{session_id}", "DELETE"),
    ("/v1/projects/{project_id}/tickets/{ticket_id}/seen", "POST"),
}


@pytest.fixture
def plane_app(runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened = []

    def build(
        plane: str | None,
        features: str = "factory",
        *,
        scheduled_task_store: Any = None,
        scheduled_task_dispatch: Any = None,
        without_project_store: bool = False,
    ) -> FastAPI:
        app, _ = _app(
            db_uri,
            tmp_path,
            features,
            plane=plane,
            scheduled_task_store=scheduled_task_store,
            scheduled_task_dispatch=scheduled_task_dispatch,
            without_project_store=without_project_store,
        )
        opened.append(app)
        return app

    yield build
    for app in opened:
        if app.state.factory is not None:
            app.state.factory.close()
    # Building an app installs its conversation store process-wide; a project-plane store is
    # read-only, so later tests in this process must not inherit it.
    session_live_state.configure(None)


def _routes(app: FastAPI) -> list[tuple[str, tuple[str, ...], Any]]:
    # Flatten fastapi 0.162's included-router markers so the inventory sees the
    # real per-endpoint routes (paths with include prefixes applied).
    return [
        (
            route.path,
            tuple(sorted(getattr(route, "methods", ()) or ())),
            getattr(route, "endpoint", None),
        )
        for route in iter_effective_routes(app.routes)
    ]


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
        (ui / "assets").mkdir()
        (ui / "assets" / "app.js").write_text("console.log(1)")
    monkeypatch.setattr(app_module, "_WEB_UI_DIST", ui)
    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project.id, actor_user_id=ALICE, changes={"enabled": True}
    )
    agents = SqlAlchemyAgentStore(db_uri)
    agent_id = uuid.uuid4().hex
    agents.create(
        agent_id=agent_id, name="plane-sample-agent", bundle_location=f"{agent_id}/bundle"
    )
    seeded = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Plane sample", agent_id=agent_id
    )
    # Grant the requester ownership so a 404 can only come from the pruned
    # route, never from the handler hiding an inaccessible session.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, seeded.id, LEVEL_OWNER)
    app = plane_app(plane)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        health = await client.get("/health")
        assert health.status_code == 200 and health.json() == {"status": "ok"}
        factory = await client.get(FACTORY_PATH.format(project_id=project.id), headers=AS_ALICE)
        # Session plane: retain_routes drops get_factory_settings, and the
        # session-plane stub registered ahead of it turns that GET into an
        # explicit 404 while the retained update on the same path still
        # answers.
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
        # The dropped-route sample over HTTP, with a positive control: the
        # same owned-session read 404s on the project plane (a session read
        # outside the served-now set) but succeeds on the session plane, so
        # the 404 proves the pruning, not a missing grant.
        session_read = await client.get(f"/v1/sessions/{seeded.id}", headers=AS_ALICE)
        assert session_read.status_code == (404 if plane == "project" else 200), session_read.text
        asset = await client.get("/assets/app.js")
        assert asset.status_code == (200 if web_ui and plane != "project" else 404), asset.text
    routes = {(path, method) for path, methods, _ in _routes(app) for method in methods}
    recorded = record_route_planes(app.routes)
    if plane == "project":
        assert {route_identity(entry.route) for entry in recorded} == PROJECT_SERVED_NOW | set(
            SHARED_ROUTES
        )
        assert routes == {(FACTORY_PATH, "GET"), ("/health", "GET"), *PROJECT_TICKET_WRITES}
        # Count the flattened inventory: fastapi 0.162 groups included routes
        # under one marker per router (see iter_effective_routes).
        assert len(list(iter_effective_routes(app.routes))) == len(PROJECT_SERVED_NOW) + len(
            SHARED_ROUTES
        )
    else:
        # The stub makes that GET's 404 explicit; retain_routes must have
        # really dropped the factory settings read from this plane's routes.
        assert FACTORY_SETTINGS_ROUTE not in {route_identity(entry.route) for entry in recorded}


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
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.runtime.harnesses.process_manager import HarnessProcessManager
    from omnigent.server.managed_sandbox_reaper import ManagedSandboxReaper

    started = []

    def forbidden(*args, **kwargs):
        started.append(1)
        raise AssertionError("Project plane started an application worker or seeder")

    monkeypatch.setattr(HarnessProcessManager, "start", forbidden)
    monkeypatch.setattr(FactoryRuntime, "start_beta_hooks", forbidden)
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
        ):
            assert getattr(app.state, name, None) is None
    assert started == []
    assert caplog.messages.count("Starting server plane: project") == 1


def _fast_project_factory_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shorten every outbox poll and the retention tick so loop exits happen within a test."""
    from omnigent.factory import notifications
    from omnigent.factory.runtime import FactoryRuntime

    for name in ("POLL_SECONDS", "DIGEST_POLL_SECONDS", "LEASE_POLL_SECONDS"):
        monkeypatch.setattr(notifications, name, 0.01)
    real_retention_start = FactoryRuntime.start_beta_retention

    def fast_retention_start(self, **kwargs):
        return real_retention_start(self, **{**kwargs, "interval_seconds": 0.01})

    monkeypatch.setattr(FactoryRuntime, "start_beta_retention", fast_retention_start)


@pytest.mark.asyncio
async def test_project_lifespan_with_the_gate_closed_starts_no_factory_loops(
    plane_app, db_uri: str
) -> None:
    from tests.server.test_factory_lifecycle import FACTORY_TABLES

    app = plane_app("project")
    app.state.factory_background_gate = lambda: False
    with recorded_statements(db_uri) as statements:
        async with app.router.lifespan_context(app):
            # Startup alone decides: no outbox task, no retention task, and no Factory SQL.
            assert not app.state.project_factory_notifications.running
            assert app.state.factory_retention_task is None
    assert not any(table in sql for sql in statements for table in FACTORY_TABLES)


@pytest.mark.asyncio
async def test_a_push_after_the_gate_opens_starts_the_loops_and_reaches_the_outbox(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
    from tests._helpers.polling import poll_until_async

    _fast_project_factory_loops(monkeypatch)
    passes: list[int] = []
    real_pending = SqlAlchemyProjectTicketStore.pending_notifications

    def spy_pending(self, *args, **kwargs):
        passes.append(1)
        return real_pending(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyProjectTicketStore, "pending_notifications", spy_pending)
    app = plane_app("project")
    gate_open = False
    app.state.factory_background_gate = lambda: gate_open
    app.state.factory_project_background_gate = lambda: gate_open
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        outbox = app.state.project_factory_notifications
        assert not outbox.running and app.state.factory_retention_task is None
        gate_open = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
        assert outbox.running
        assert app.state.factory_retention_task is not None
        await poll_until_async(lambda: len(passes) >= 1)


@pytest.mark.asyncio
async def test_closing_the_gate_exits_the_project_loops_and_a_push_restarts_them(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests._helpers.polling import poll_until_async

    _fast_project_factory_loops(monkeypatch)
    app = plane_app("project")
    gate_open = True
    app.state.factory_background_gate = lambda: gate_open
    app.state.factory_project_background_gate = lambda: gate_open
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        outbox = app.state.project_factory_notifications
        retention_task = app.state.factory_retention_task
        await poll_until_async(lambda: outbox.running and not retention_task.done())
        gate_open = False
        await poll_until_async(lambda: not outbox.running and retention_task.done())
        gate_open = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
        assert outbox.running
        restarted = app.state.factory_retention_task
        assert restarted is not retention_task and not restarted.done()


@pytest.mark.asyncio
async def test_a_push_starts_the_project_loops_in_the_startup_context(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextvars

    from omnigent.factory.notifications import FactoryNotifications
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.factory.ticket_store import SqlAlchemyProjectTicketStore
    from tests._helpers.polling import poll_until_async

    request_marker: contextvars.ContextVar[str] = contextvars.ContextVar(
        "request_marker", default="startup"
    )
    seen: list[str] = []
    real_pending = SqlAlchemyProjectTicketStore.pending_notifications

    def spy_pending(self, *args, **kwargs):
        seen.append(request_marker.get())
        return real_pending(self, *args, **kwargs)

    monkeypatch.setattr(SqlAlchemyProjectTicketStore, "pending_notifications", spy_pending)
    # The outbox sets this during its first pass and holds it until retention has read it.
    loop_scope: contextvars.ContextVar[str] = contextvars.ContextVar("loop_scope", default="none")
    outbox_in_scope = asyncio.Event()
    retention_read = asyncio.Event()
    retention_saw: list[str] = []
    real_run_pass = FactoryNotifications.run_pass
    real_run_retention = FactoryRuntime.run_beta_retention

    async def scoped_run_pass(self, *args, **kwargs):
        if outbox_in_scope.is_set():
            return await real_run_pass(self, *args, **kwargs)
        token = loop_scope.set("outbox-scope")
        outbox_in_scope.set()
        try:
            await asyncio.wait_for(retention_read.wait(), timeout=5)
            return await real_run_pass(self, *args, **kwargs)
        finally:
            loop_scope.reset(token)

    async def scoped_run_retention(self, **kwargs):
        await asyncio.wait_for(outbox_in_scope.wait(), timeout=5)
        retention_saw.append(loop_scope.get())
        retention_read.set()
        return await real_run_retention(self, **kwargs)

    monkeypatch.setattr(FactoryNotifications, "run_pass", scoped_run_pass)
    monkeypatch.setattr(FactoryRuntime, "run_beta_retention", scoped_run_retention)
    app = plane_app("project")
    gate_open = False
    app.state.factory_background_gate = lambda: gate_open
    app.state.factory_project_background_gate = lambda: gate_open
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    # Set before startup, so the captured startup context carries it.
    loop_scope.set("startup")
    async with app.router.lifespan_context(app):
        gate_open = True
        # Set after startup, so only the push's request context carries it.
        request_marker.set("push")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
        await poll_until_async(lambda: len(seen) >= 1 and len(retention_saw) == 1)
    assert set(seen) == {"startup"}
    assert retention_saw == ["startup"]


@pytest.mark.asyncio
async def test_two_pushes_start_one_project_outbox(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.notifications import FactoryNotifications

    starts: list[int] = []
    real_start = FactoryNotifications.start

    def counting_start(self, **kwargs):
        starts.append(1)
        real_start(self, **kwargs)

    monkeypatch.setattr(FactoryNotifications, "start", counting_start)
    app = plane_app("project")
    gate_open = False
    app.state.factory_background_gate = lambda: gate_open
    app.state.factory_project_background_gate = lambda: gate_open
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        gate_open = True
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
            await _write_comment(client, project_id)
        assert app.state.project_factory_notifications.running
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_the_background_gate_alone_starts_no_project_loops(plane_app, db_uri: str) -> None:
    """With the project gate absent, neither startup nor a push starts the project loops."""
    app = plane_app("project")
    app.state.factory_background_gate = lambda: True
    delattr(app.state, "factory_project_background_gate")
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        assert not app.state.project_factory_notifications.running
        assert app.state.factory_retention_task is None
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
        assert not app.state.project_factory_notifications.running
        assert app.state.factory_retention_task is None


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


class _SessionPlane:
    """A session-plane client that records each turn and can be made unreachable."""

    def __init__(self, *, unreachable: bool = False) -> None:
        self.unreachable = unreachable
        self.calls: list[tuple[str, TurnDeliveryRequest]] = []

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool:
        self.calls.append((session_id, request))
        if self.unreachable:
            raise ConnectionError("session plane unreachable")
        return True

    async def withdraw_forwards(
        self, session_id: str, workspace_id: int, project_id: str, binding_id: str
    ) -> int:
        return 0


def _project_with_lead_session(db_uri: str, factory) -> tuple[str, str]:
    """A Factory project whose Lead works in one saved session; returns their ids."""
    from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY

    project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", ALICE)
    factory.settings.update(project.id, actor_user_id=ALICE, changes={"enabled": True})
    lead = factory.identities.get_identity(project.id, LEAD_IDENTITY_UUID)
    assert lead is not None
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation(project_id=project.id)
    # A project delivers only to sessions its owner owns.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(ALICE)
    permissions.grant(ALICE, session.id, LEVEL_OWNER)
    conversations.set_labels(session.id, {PROJECT_IDENTITY_LABEL_KEY: lead.id})
    assert factory.identities.set_active_session(project.id, lead.id, session.id)
    return project.id, session.id


async def _write_comment(client: httpx.AsyncClient, project_id: str) -> str:
    created = await client.post(
        f"/v1/projects/{project_id}/tickets", json={"title": "Fix login"}, headers=AS_ALICE
    )
    assert created.status_code < 300, created.text
    ticket_id = created.json()["id"]
    commented = await client.post(
        f"/v1/projects/{project_id}/tickets/{ticket_id}/comments",
        json={"text": "Ship it?"},
        headers=AS_ALICE,
    )
    assert commented.status_code < 300, commented.text
    return ticket_id


@pytest.mark.asyncio
async def test_project_plane_pushes_a_write_to_the_lead_after_its_response(
    plane_app, db_uri: str
) -> None:
    app = plane_app("project")
    delivery = _SessionPlane()
    app.state.turn_delivery = delivery
    project_id, lead_session = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ticket_id = await _write_comment(client, project_id)
    # Background tasks finish before the response returns: the filing and the comment both went.
    assert {session for session, _ in delivery.calls} == {lead_session}
    assert len(delivery.calls) == 2
    assert len({request.stable_id for _, request in delivery.calls}) == 2
    comments = [
        e
        for e in app.state.factory.tickets.list_events(project_id, ticket_id, limit=100).items
        if e.kind == "comment"
    ]
    assert [e.notification_state for e in comments] == [NOTIFICATION_QUEUED]


@pytest.mark.parametrize(
    ("plane", "pushes"), [("all", True), ("project", True), ("session", False)]
)
def test_ticket_writes_push_wherever_they_are_served(plane_app, plane: str, pushes: bool) -> None:
    # A session plane serves no ticket writes, so it has nothing to push.
    app = plane_app(plane)
    assert (app.state.factory_push is not None) is pushes


@pytest.mark.asyncio
async def test_all_plane_pushes_a_write_to_the_lead_without_the_outbox(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A deployment whose outbox can't run still delivers request-made writes.
    from omnigent.factory.notifications import FactoryNotifications

    monkeypatch.setattr(FactoryNotifications, "start", lambda self, **kwargs: None)
    app = plane_app("all")
    delivery = _SessionPlane()
    app.state.turn_delivery = delivery
    project_id, lead_session = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await _write_comment(client, project_id)
    assert {session for session, _ in delivery.calls} == {lead_session}
    assert len({request.stable_id for _, request in delivery.calls}) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [True, False], ids=["receipt-only", "never-saved"])
async def test_a_failed_push_leaves_the_write_and_its_event_for_the_outbox(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    from omnigent.entities.conversation import (
        MessageData,
        NewConversationItem,
        StartupInputOptions,
    )
    from omnigent.factory import notifications, ticket_store
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
    from tests.factory._beta_helpers import FakeClock

    clock = FakeClock()
    monkeypatch.setattr(ticket_store, "now_epoch", lambda: int(clock()))
    app = plane_app("project", "factory,factory_digest_writes")
    worker = app.state.factory_push
    worker._clock = clock
    delivery = _SessionPlane(unreachable=True)
    app.state.turn_delivery = delivery
    project_id, lead = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            ticket_id = await _write_comment(client, project_id)
    # The attempt happened and failed, so the write stands and the event waits for the outbox.
    assert delivery.calls
    comments = [
        e
        for e in app.state.factory.tickets.list_events(project_id, ticket_id, limit=100).items
        if e.kind == "comment"
    ]
    assert [e.notification_state for e in comments] in (
        [NOTIFICATION_PENDING],
        [NOTIFICATION_ROUTER_PENDING],
    )
    [event] = comments
    factory = app.state.factory
    assert factory.tickets.set_notification_state(
        event, ticket_store.NOTIFICATION_HANDOFF_PENDING, worker_session_ids=[lead]
    )
    input_id = notifications.delivery_id(event, lead)
    conversations = SqlAlchemyConversationStore(db_uri)
    if saved:
        conversations.append(
            lead,
            [
                NewConversationItem(
                    type="message",
                    response_id=PENDING_INPUT_RESPONSE_ID,
                    stable_id=input_id,
                    status="in_progress",
                    created_by=ALICE,
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": "Saved handoff"}],
                        startup_options=StartupInputOptions(factory_delivery=True),
                    ),
                )
            ],
        )
        assert conversations.transition_pending_input(
            lead, input_id, expected="in_progress", status=None
        )
    assert conversations.get_item(lead, input_id) is None
    clock.now += (
        notifications.PENDING_MAX_AGE_SECONDS + notifications.HANDOFF_SAVE_GRACE_SECONDS + 1
    )
    await worker.run_pass()
    assert factory.tickets.notification_event(event).notification_state == (
        ticket_store.NOTIFICATION_AWAITING_WORKER if saved else ticket_store.NOTIFICATION_SKIPPED
    )
    delivery.unreachable = False
    later = factory.tickets.append_event(
        project_id,
        ticket_id,
        kind="comment",
        actor=ticket_store.EventActor(ALICE),
        payload={"text": "Later work"},
        notification_state=ticket_store.NOTIFICATION_DIGEST_PENDING,
    )
    assert later is not None
    clock.now += 2 * notifications.PERSON_UPDATE_SECONDS
    await worker.run_pass()
    assert factory.tickets.notification_event(later).notification_state == NOTIFICATION_QUEUED
    assert 1 in worker._lane_cursors
    assert any(
        session == lead and "Later work" in request.text for session, request in delivery.calls
    )


@pytest.mark.asyncio
async def test_project_plane_ticket_write_records_a_matching_automation_once(
    plane_app, db_uri: str
) -> None:
    # Regression: the project plane has no ticket listener, so its own write must record it.
    from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE, invalidate_tasks
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.configure_dispatch(True)
    tasks.create(
        uuid.uuid4().hex,
        "watcher",
        "Review tickets.",
        EVENT_TRIGGER_RULE,
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        host_id=uuid.uuid4().hex,
        session_mode="new",
        session_id=None,
        trigger_config={"provider": "omnigent", "events": ["ticket.created"]},
    )
    invalidate_tasks()
    app = plane_app(
        "project",
        "factory,automations,automations_v2,session_triggers",
        scheduled_task_store=tasks,
    )
    delivery = _SessionPlane()
    app.state.turn_delivery = delivery
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    recorded: list[Any] = []
    original = tasks.record_event_runs

    def spy(task, **kwargs):
        recorded.append(kwargs["events"])
        return original(task, **kwargs)

    tasks.record_event_runs = spy
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                f"/v1/projects/{project_id}/tickets", json={"title": "Fix login"}, headers=AS_ALICE
            )
            assert created.status_code < 300, created.text
    assert len(recorded) == 1
    [(occurrence, _)] = recorded[0]
    assert f"ticket:{project_id}:" in occurrence and occurrence.endswith(":ticket.created")


@pytest.mark.asyncio
async def test_project_plane_ticket_writes_run_without_session_writes(
    plane_app, db_uri: str
) -> None:
    # A read-only conversation store raises PlaneWriteError, which would surface as a 500.
    app = plane_app("project")
    project_id, session_id = _project_with_lead_session(db_uri, app.state.factory)
    base = f"/v1/projects/{project_id}"
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                f"{base}/tickets", json={"title": "Fix login"}, headers=AS_ALICE
            )
            assert created.status_code < 300, created.text
            ticket = f"{base}/tickets/{created.json()['id']}"
            writes = [
                ("PATCH", ticket, {"title": "Fix the login"}),
                ("POST", f"{ticket}/owner", {"owner_id": ALICE, "expected_owner_id": None}),
                ("PUT", f"{ticket}/sessions/{session_id}", {"involvement": "worker"}),
                ("DELETE", f"{ticket}/sessions/{session_id}", None),
                ("POST", f"{ticket}/seen", {"position": 0}),
                ("POST", f"{base}/tickets:delete-all?dry_run=true", None),
            ]
            for method, url, body in writes:
                response = await client.request(method, url, json=body, headers=AS_ALICE)
                # Ownership handoffs sit behind their own gate, which answers 404 here.
                expected = 404 if url.endswith("/owner") else 200
                assert response.status_code == expected, f"{method} {url}: {response.text}"


def _automation_store(db_uri: str, *events: str):
    """A scheduled-task store holding one automation that watches *events*, and a spy that
    records each event run the store is asked to record."""
    from omnigent.server.scheduled.session_triggers import EVENT_TRIGGER_RULE, invalidate_tasks
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    tasks.configure_dispatch(True)
    tasks.create(
        uuid.uuid4().hex,
        "watcher",
        "Review tickets.",
        EVENT_TRIGGER_RULE,
        ALICE,
        uuid.uuid4().hex,
        "UTC",
        host_id=uuid.uuid4().hex,
        session_mode="new",
        session_id=None,
        trigger_config={"provider": "omnigent", "events": list(events)},
    )
    invalidate_tasks()
    recorded: list[Any] = []
    original = tasks.record_event_runs

    def spy(task, **kwargs):
        outcomes = original(task, **kwargs)
        recorded.append((kwargs["events"], outcomes))
        return outcomes

    tasks.record_event_runs = spy
    return tasks, recorded


TRIGGER_FEATURES = "factory,automations,automations_v2,session_triggers"


@pytest.mark.asyncio
@pytest.mark.parametrize("write", ["create", "comment"])
async def test_a_failed_read_after_the_commit_keeps_the_automation_run(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    # Regression: the write committed, then a read it makes afterwards failed. The run stands,
    # and the error response is still the failure the read raised.
    from omnigent.factory import tickets as tickets_module

    event = "ticket.created" if write == "create" else "ticket.comment"
    tasks, recorded = _automation_store(db_uri, event)
    app = plane_app("project", TRIGGER_FEATURES, scheduled_task_store=tasks)
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)

    def unavailable(*args, **kwargs):
        raise RuntimeError("read after commit failed")

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            if write == "create":
                monkeypatch.setattr(tickets_module, "_with_ask", unavailable)
                response = await client.post(
                    f"/v1/projects/{project_id}/tickets",
                    json={"title": "Fix login"},
                    headers=AS_ALICE,
                )
            else:
                filed = await client.post(
                    f"/v1/projects/{project_id}/tickets",
                    json={"title": "Fix login"},
                    headers=AS_ALICE,
                )
                ticket_id = filed.json()["id"]
                monkeypatch.setattr(tickets_module, "_with_ask", unavailable)
                response = await client.post(
                    f"/v1/projects/{project_id}/tickets/{ticket_id}/comments",
                    json={"text": "Ship it?"},
                    headers=AS_ALICE,
                )
    assert response.status_code == 500
    [(keys, outcomes)] = recorded
    assert list(outcomes.values()) == ["recorded"]
    assert all(key.endswith(f":{event}") for key, _ in keys)


@pytest.mark.asyncio
async def test_a_burst_of_matching_writes_on_the_project_plane_records_every_run(
    plane_app, db_uri: str
) -> None:
    # Twelve matching events in a minute: the project recorder's cap follows this build's
    # grouped executor, not the ungrouped cap of ten that a session scheduler would apply.
    tasks, recorded = _automation_store(db_uri, "ticket.created")
    app = plane_app("project", TRIGGER_FEATURES, scheduled_task_store=tasks)
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for index in range(12):
                created = await client.post(
                    f"/v1/projects/{project_id}/tickets",
                    json={"title": f"Ticket {index}"},
                    headers=AS_ALICE,
                )
                assert created.status_code < 300, created.text
    outcomes = [outcome for _, batch in recorded for outcome in batch.values()]
    assert outcomes.count("recorded") == 12, outcomes


@pytest.mark.asyncio
async def test_with_event_triggers_off_a_project_ticket_write_schedules_no_recording(
    plane_app, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Automations are on but event triggers aren't: nothing is scheduled or read for them.
    from omnigent.factory import ticket_routes

    tasks, recorded = _automation_store(db_uri, "ticket.created")
    store_calls: list[str] = []
    for name in ("list_event_triggered_tasks", "record_event_runs"):
        original = getattr(tasks, name)

        def tracked(*args, __name=name, __original=original, **kwargs):
            store_calls.append(__name)
            return __original(*args, **kwargs)

        monkeypatch.setattr(tasks, name, tracked)
    scheduled: list[Any] = []

    async def unexpected(changes):
        scheduled.append(changes)

    monkeypatch.setattr(ticket_routes, "_record_triggers", unexpected)
    app = plane_app("project", "factory,automations,automations_v2", scheduled_task_store=tasks)
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            created = await client.post(
                f"/v1/projects/{project_id}/tickets", json={"title": "Fix login"}, headers=AS_ALICE
            )
            assert created.status_code < 300, created.text
    assert scheduled == []
    assert store_calls == []
    assert recorded == []


@pytest.mark.asyncio
async def test_a_project_plane_without_a_project_store_starts_and_serves(plane_app) -> None:
    # Without Factory there is nothing to record or push; the lifespan must still run.
    app = plane_app("project", without_project_store=True)
    assert app.state.factory is None
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get("/health")).status_code == 200


@pytest.mark.asyncio
async def test_a_project_recorder_follows_the_session_schedulers_grouping(
    plane_app, db_uri: str
) -> None:
    # Custom ungrouped executor: the project recorder applies the same ungrouped cap of ten
    # that the session scheduler applies, so twelve matching writes persist ten runs.
    from omnigent.server.scheduled.dispatch_scheduler import ScheduledTaskDispatchHooks

    async def on_fire(*args, **kwargs):
        return None

    async def on_expired(*args, **kwargs):
        return None

    hooks = ScheduledTaskDispatchHooks(
        on_fire=on_fire, on_expired=on_expired, delivers_event_groups=False
    )
    tasks, recorded = _automation_store(db_uri, "ticket.created")
    app = plane_app(
        "project",
        TRIGGER_FEATURES,
        scheduled_task_store=tasks,
        scheduled_task_dispatch=hooks,
    )
    project_id, _ = _project_with_lead_session(db_uri, app.state.factory)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for index in range(12):
                created = await client.post(
                    f"/v1/projects/{project_id}/tickets",
                    json={"title": f"Ticket {index}"},
                    headers=AS_ALICE,
                )
                assert created.status_code < 300, created.text
    outcomes = [outcome for _, batch in recorded for outcome in batch.values()]
    assert outcomes.count("recorded") == 10, outcomes
    assert outcomes.count("rate_limited") == 2, outcomes


@pytest.mark.asyncio
async def test_a_cancelled_write_waits_for_its_commit_and_records_its_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The write runs joined: a cancel waits for the commit, and the change the commit made is
    # handled before the cancellation reaches the request.
    import threading
    from types import SimpleNamespace

    from fastapi import BackgroundTasks

    from omnigent.factory import ticket_routes
    from omnigent.factory.runtime import FactoryRuntime
    from omnigent.server.scheduled import session_triggers

    recorded: list[Any] = []
    pushed: list[Any] = []

    async def record(changes):
        recorded.extend(changes)

    async def push(changes):
        pushed.extend(changes)

    monkeypatch.setattr(ticket_routes, "_record_triggers", record)
    monkeypatch.setattr(session_triggers, "records_ticket_writes", lambda: True)
    # A bare runtime-shaped object: only the listener bookkeeping the write path touches.
    fake = SimpleNamespace(
        _lock=threading.Lock(),
        _ticket_listeners=[],
        _activity_listeners=[],
        _activity_by_project={},
    )
    factory = SimpleNamespace(
        ticket_events_written=lambda ticket, events=(): FactoryRuntime.ticket_events_written(
            fake, ticket, events
        )
    )
    monkeypatch.setattr(ticket_routes, "factory_for", lambda request, owner: factory)
    committed = threading.Event()
    release = threading.Event()

    def action(factory_arg, caller):
        ticket = SimpleNamespace(project_id="p", ticket_id="t", id="t", next_event_position=1)
        factory_arg.ticket_events_written(ticket, [object()])
        committed.set()
        release.wait(5)
        return "done"

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(factory_push=SimpleNamespace(after_write=push)))
    )
    caller = SimpleNamespace(project=SimpleNamespace(user_id=None))
    task = asyncio.create_task(ticket_routes.run_write(BackgroundTasks(), request, caller, action))
    await asyncio.wait_for(asyncio.to_thread(committed.wait, 5), 5)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(recorded) == 1 and len(pushed) == 1
