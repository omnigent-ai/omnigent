"""The project plane serves one existing read without session workers."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.server import app as app_module
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests.server.test_factory_access import ALICE, AS_ALICE, AS_BOB, _app

FACTORY_PATH = "/v1/projects/{project_id}/factory"


@pytest.fixture
def plane_app(runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened = []

    def build(plane: str | None, features: str = "factory") -> FastAPI:
        if plane is None:
            monkeypatch.delenv("OMNIGENT_PLANE", raising=False)
        else:
            monkeypatch.setenv("OMNIGENT_PLANE", plane)
        app, _ = _app(db_uri, tmp_path, features)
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


def test_default_and_all_mount_the_same_routes(plane_app) -> None:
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
    if plane == "project":
        assert routes == {(FACTORY_PATH, "GET"), ("/health", "GET")}
        assert len(app.routes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["flag", "opt-in", "permission"])
async def test_project_plane_keeps_existing_factory_gates(
    plane_app, db_uri: str, failure: str
) -> None:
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
    with pytest.raises(ValueError, match=r"OMNIGENT_PLANE.*session.*project.*all"):
        plane_app("unknown")


@pytest.mark.asyncio
async def test_project_lifespan_starts_no_application_workers(
    plane_app, monkeypatch: pytest.MonkeyPatch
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


def test_project_plane_does_not_initialize_a_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db.utils import _create_engine, _initialize_or_verify_schema

    uri = f"sqlite:///{tmp_path / 'unprepared.db'}"
    engine = _create_engine(uri)
    monkeypatch.setenv("OMNIGENT_PLANE", "project")
    try:
        with pytest.raises(RuntimeError, match=r"project plane.*ready|project.*prepared"):
            _initialize_or_verify_schema(engine, uri)
        assert sa.inspect(engine).get_table_names() == []
    finally:
        engine.dispose()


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


@pytest.mark.parametrize("entrypoint", ["retry", "conversation"])
def test_project_plane_skips_other_schema_entrypoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entrypoint: str, db_uri: str
) -> None:
    from omnigent.db import utils

    called = []

    def forbid(*args, **kwargs):
        called.append(1)
        raise AssertionError("project plane attempted schema setup")

    monkeypatch.setenv("OMNIGENT_PLANE", "project")
    if entrypoint == "retry":
        monkeypatch.setattr(utils, "_run_migrations", forbid)
        with pytest.raises(RuntimeError, match="project plane requires a ready database"):
            utils.run_migrations_with_retry(f"sqlite:///{tmp_path / 'unprepared.db'}")
    else:
        from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

        uri = f"sqlite:///{tmp_path / 'conversation.db'}"
        engine = utils._create_engine(uri)
        try:
            with pytest.raises(RuntimeError, match="project plane requires a ready conversation"):
                SqlAlchemyConversationStore(db_uri, conversation_storage_location=uri)
            assert sa.inspect(engine).get_table_names() == []
        finally:
            engine.dispose()
    assert called == []


@pytest.mark.parametrize("prepared", ["tables-only", "complete"])
def test_project_plane_verifies_conversation_fts_without_writes(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prepared: str
) -> None:
    from omnigent.db import utils
    from omnigent.db.db_models import ConversationBase
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    uri = f"sqlite:///{tmp_path / 'prepared-conversation.db'}"
    engine = utils._create_engine(uri)
    try:
        ConversationBase.metadata.create_all(engine)
        if prepared == "complete":
            utils.ensure_fts_table(engine)
        before = sa.inspect(engine).get_table_names()
        monkeypatch.setenv("OMNIGENT_PLANE", "project")
        if prepared == "complete":
            SqlAlchemyConversationStore(db_uri, conversation_storage_location=uri)
        else:
            with pytest.raises(RuntimeError, match="project plane requires a ready conversation"):
                SqlAlchemyConversationStore(db_uri, conversation_storage_location=uri)
        assert sa.inspect(engine).get_table_names() == before
    finally:
        engine.dispose()


@pytest.mark.parametrize("matching", [False, True])
def test_project_plane_checks_existing_database_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matching: bool
) -> None:
    from omnigent.db import utils

    uri = f"sqlite:///{tmp_path / 'revision.db'}"
    engine = utils._create_engine(uri)
    revision = utils._get_head_db_revision(uri) if matching else "behind-head"
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE alembic_version (version_num VARCHAR(64))"))
            conn.execute(sa.text("INSERT INTO alembic_version VALUES (:rev)"), {"rev": revision})
        monkeypatch.setenv("OMNIGENT_PLANE", "project")
        if matching:
            utils._initialize_or_verify_schema(engine, uri)
        else:
            with pytest.raises(RuntimeError, match="project plane requires a ready database"):
                utils._initialize_or_verify_schema(engine, uri)
        assert utils._get_current_db_revision(engine) == revision
        assert sa.inspect(engine).get_table_names() == ["alembic_version"]
    finally:
        engine.dispose()
