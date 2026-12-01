"""Factory's lifecycle hooks: the runtime's gates and the project-delete cascade."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Project
from omnigent.factory import runtime as runtime_module
from omnigent.factory.beta import kinds
from omnigent.factory.beta.kinds import DocKind
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.beta.workers import run_sweep
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, UnifiedAuthProvider
from omnigent.server.feature_flags import (
    Feature,
    FeatureFlags,
    factory_enabled,
    resolve_feature_flags,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import LEVEL_MANAGE, DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

OWNER = "owner@example.com"
MANAGER = "manager@example.com"
FACTORY_TABLES = ("project_tickets", "project_ticket", "project_identities", "project_shares")
TEST_KIND = "lifecycle_test_doc"


def _app(db_uri: str, tmp_path: Path, features: str, **overrides: Any) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=SqlAlchemyProjectStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        project_access_provider=SqlProjectShareProvider(db_uri),
        **overrides,
    )


@pytest_asyncio.fixture
async def client_for(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    opened: list[tuple[FastAPI, httpx.AsyncClient]] = []

    def make(features: str) -> tuple[FastAPI, httpx.AsyncClient]:
        app = _app(db_uri, tmp_path, features)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((app, client))
        return app, client

    yield make
    for app, client in opened:
        await client.aclose()
        # These apps skip the lifespan, so release the beta pool a delete may have opened.
        app.state.factory.close()


@pytest.fixture
def beta_doc_kind(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setitem(kinds.DOC_KINDS, TEST_KIND, DocKind(code=250, cap=10))
    return TEST_KIND


def _seed(
    db_uri: str, project_id: str, *, namespace: str | None, owner: str | None = None
) -> None:
    """A project with Factory rows in every store; *namespace* is ``on``, ``off`` or ``None``."""
    settings = SqlAlchemyFactorySettingsStore(db_uri)
    if namespace is not None:
        settings.update(project_id, actor_user_id=owner, changes={"enabled": True})
    if namespace == "off":
        settings.update(project_id, actor_user_id=owner, changes={"enabled": False})
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    ticket = tickets.create_ticket(
        project_id, title="Ship", description="", stage_id="open", actor=EventActor()
    )
    tickets.link_session(project_id, ticket.id, uuid.uuid4().hex)
    SqlAlchemyProjectIdentityStore(db_uri).create_identity(
        project_id, actor_user_id=owner, name="Reviewer"
    )
    project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=owner)
    assert project is not None
    # A single-user server's owner is ``None``.
    SqlProjectShareProvider(db_uri).grant(
        project, "member@example.com", LEVEL_EDIT, actor=cast(str, owner)
    )
    beta = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True)
    assert beta.put_doc(project_id, TEST_KIND, "k", {"v": 1})
    beta.close()


def _factory_rows(db_uri: str, project_id: str) -> dict[str, int]:
    project = bytes.fromhex(project_id)
    with get_or_create_engine(db_uri).connect() as conn:
        return {
            table: conn.execute(
                sa.text(f"SELECT COUNT(*) FROM {table} WHERE project_id = :project"),
                {"project": project},
            ).scalar_one()
            for table in (
                "project_tickets",
                "project_ticket_events",
                "project_ticket_sessions",
                "project_identities",
                "project_shares",
                "beta_factory_docs",
            )
        }


async def _create_project(client: httpx.AsyncClient, headers: dict[str, str] | None = None) -> str:
    response = await client.post(
        "/v1/projects", json={"name": f"P {uuid.uuid4().hex[:6]}"}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "namespace"),
    [("", "on"), ("factory", None)],
    ids=["flag-off", "flag-on-project-not-opted-in"],
)
async def test_a_gated_off_project_delete_runs_no_factory_query(
    client_for: Any, db_uri: str, beta_doc_kind: str, features: str, namespace: str | None
) -> None:
    app, client = client_for(features)
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace=namespace)
    before = _factory_rows(db_uri, project_id)
    statements: list[str] = []

    def record(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        response = await client.delete(f"/v1/projects/{project_id}")
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)

    assert response.status_code == 200
    assert statements, "the project delete itself should have run"
    touched = [s for s in statements if any(table in s for table in FACTORY_TABLES)]
    assert touched == [] and not any("beta_factory" in s for s in statements)
    # No Factory store was even opened, and its rows are left as they were.
    assert app.state.factory._stores == {}
    assert _factory_rows(db_uri, project_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("namespace", ["on", "off"], ids=["turned-on", "turned-off"])
async def test_deleting_a_factory_project_removes_its_data_first(
    client_for: Any, db_uri: str, beta_doc_kind: str, namespace: str
) -> None:
    _, client = client_for("factory")
    project_id, other_id = await _create_project(client), await _create_project(client)
    for target in (project_id, other_id):
        _seed(db_uri, target, namespace=namespace)
    assert all(_factory_rows(db_uri, project_id).values())

    response = await client.delete(f"/v1/projects/{project_id}")

    assert response.status_code == 200
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 404
    # A project that was turned off still leaves nothing behind; other projects keep theirs.
    assert set(_factory_rows(db_uri, project_id).values()) == {0}
    assert all(_factory_rows(db_uri, other_id).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["failing", "slow"])
async def test_a_beta_store_in_trouble_never_holds_up_a_project_delete(
    client_for: Any,
    db_uri: str,
    beta_doc_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    trouble: str,
) -> None:
    """The beta step is best effort: the project and its core data go regardless, and
    the deleted-project sweep removes the beta rows later."""
    monkeypatch.setattr(runtime_module, "PROJECT_DELETE_BETA_SECONDS", 0.2)
    app, client = client_for("factory")
    factory = app.state.factory
    project_id, other_id = await _create_project(client), await _create_project(client)
    for target in (project_id, other_id):
        _seed(db_uri, target, namespace="on")
    beta_rows = _factory_rows(db_uri, project_id)["beta_factory_docs"]
    assert beta_rows
    original = SqlAlchemyBetaFactoryStore.delete_project
    release = threading.Event()

    def in_trouble(self: SqlAlchemyBetaFactoryStore, _project_id: str) -> int:
        if trouble == "failing":
            raise sa.exc.OperationalError("DELETE", {}, Exception("beta tables missing"))
        release.wait(5)
        return 0

    monkeypatch.setattr(SqlAlchemyBetaFactoryStore, "delete_project", in_trouble)
    started = time.monotonic()
    response = await client.delete(f"/v1/projects/{project_id}")
    assert response.status_code == 200, response.text
    assert time.monotonic() - started < 3
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 404
    left = _factory_rows(db_uri, project_id)
    assert left.pop("beta_factory_docs") == beta_rows
    assert set(left.values()) == {0}
    if trouble == "failing":
        assert factory.beta_cleanup_left == Counter(failed=1)
    else:
        # A second delete while the first cleanup still runs skips it rather than queueing.
        assert (await client.delete(f"/v1/projects/{other_id}")).status_code == 200
        assert factory.beta_cleanup_left == Counter(timed_out=1, skipped=1)
        release.set()
        factory._beta_cleanup.join(5)

    monkeypatch.setattr(SqlAlchemyBetaFactoryStore, "delete_project", original)
    sweeper = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True)
    try:
        run_sweep(sweeper, holder="test-sweep")
    finally:
        sweeper.close()
    assert _factory_rows(db_uri, project_id)["beta_factory_docs"] == 0


def test_the_beta_cleanup_runs_in_the_deleting_workspace(db_uri: str, beta_doc_kind: str) -> None:
    project_id = uuid.uuid4().hex
    beta = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True)
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _owner: True, access_provider=OwnerOnlyProjectAccessProvider()
    )
    try:
        for workspace in (0, 7):
            with workspace_scope(workspace):
                assert beta.put_doc(project_id, beta_doc_kind, "k", {"v": workspace})
        with workspace_scope(7):
            runtime._delete_beta_rows(project_id)
        assert runtime.beta_cleanup_left == Counter()
        with get_or_create_engine(db_uri).connect() as conn:
            left = conn.execute(
                sa.text(
                    "SELECT workspace_id, COUNT(*) FROM beta_factory_docs"
                    " WHERE project_id = :project GROUP BY workspace_id"
                ),
                {"project": bytes.fromhex(project_id)},
            ).all()
        # Only workspace 7's rows went; the worker kept the caller's scope.
        assert [workspace for workspace, _count in left] == [0]
    finally:
        beta.close()
        runtime.close()


def test_a_factory_project_needs_the_flag_and_the_opt_in() -> None:
    allowed: set[str | None] = {"pilot@example.com"}
    runtime = FactoryRuntime(
        "sqlite://",
        enabled_for=lambda owner: owner in allowed,
        access_provider=DefaultProjectAccessProvider(),
    )

    def project(owner: str, config: dict[str, Any]) -> Project:
        return Project(id=uuid.uuid4().hex, name="P", user_id=owner, created_at=0, config=config)

    on = {"factory": {"enabled": True}}
    assert runtime.project_active(project("pilot@example.com", on))
    assert not runtime.project_active(project("other@example.com", on))
    assert not runtime.project_active(project("pilot@example.com", {"factory": {}}))
    assert not runtime.project_active(project("pilot@example.com", {}))
    # Only the gates were asked; nothing was opened.
    assert runtime._stores == {}


@pytest.mark.asyncio
async def test_a_large_board_is_removed_over_retries_before_its_project(
    client_for: Any, db_uri: str, beta_doc_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "PROJECT_DELETE_MAX_BATCHES", 1)
    _, client = client_for("factory")
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace="on")
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    for index in range(150):
        tickets.create_ticket(
            project_id, title=f"t{index}", description="", stage_id="open", actor=EventActor()
        )

    # One batch can't clear 151 tickets, so the project stays and the client retries.
    first = await client.delete(f"/v1/projects/{project_id}")
    assert first.status_code == 409
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 200
    second = await client.delete(f"/v1/projects/{project_id}")
    assert second.status_code == 200
    assert set(_factory_rows(db_uri, project_id).values()) == {0}


class _PilotOnlyFlags(FeatureFlags):
    """An embedded deployment that turns Factory on per user, not deployment-wide."""

    def enabled(self, feature: Feature) -> bool:
        return False if feature is Feature.FACTORY else super().enabled(feature)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("flags", "started"),
    [
        (resolve_feature_flags({"OMNIGENT_FEATURES": ""}), False),
        (_PilotOnlyFlags(), False),
        (resolve_feature_flags({"OMNIGENT_FEATURES": "factory"}), True),
    ],
    ids=["flag-off", "per-user-flag", "deployment-wide"],
)
async def test_beta_retention_starts_only_where_factory_is_on_deployment_wide(
    db_uri: str, flags: FeatureFlags, started: bool
) -> None:
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _owner: True, access_provider=DefaultProjectAccessProvider()
    )
    task = runtime.start_beta_retention(enabled=lambda: factory_enabled(flags))
    assert (task is not None) is started and runtime._stores == {}
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize(("features", "started"), [("", False), ("factory", True)])
async def test_the_server_starts_and_stops_beta_retention_with_the_flag(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, started: bool
) -> None:
    app = _app(db_uri, tmp_path, features)
    async with app.router.lifespan_context(app):
        task = app.state.factory_retention_task
        assert (task is not None) is started
    assert task is None or task.done()


@pytest.mark.asyncio
async def test_retention_asks_the_gate_before_each_run(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.beta import workers

    runs: list[str] = []
    monkeypatch.setattr(workers, "run_purge", lambda store, holder: runs.append("purge") or 0)
    monkeypatch.setattr(workers, "run_sweep", lambda store, holder: runs.append("sweep") or 0)
    gate = {"on": False}
    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _owner: True, access_provider=DefaultProjectAccessProvider()
    )
    task = asyncio.create_task(
        runtime.run_beta_retention(enabled=lambda: gate["on"], interval_seconds=0.01)
    )
    await asyncio.sleep(0.05)
    assert runs == [] and runtime._stores == {}
    gate["on"] = True
    await asyncio.sleep(0.05)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    runtime.close()
    assert runs[:2] == ["purge", "sweep"]


@pytest.mark.asyncio
async def test_a_manager_cant_delete_a_factory_project_its_owner_can(
    runtime_init: None, db_uri: str, tmp_path: Path, beta_doc_kind: str
) -> None:
    """Deleting a project is owner-only: it checks ``projects.user_id``, never MANAGE."""
    app = _app(
        db_uri,
        tmp_path,
        "factory",
        auth_provider=UnifiedAuthProvider(source="header"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
    )
    owner, manager = {"X-Forwarded-Email": OWNER}, {"X-Forwarded-Email": MANAGER}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        try:
            project_id = await _create_project(client, headers=owner)
            _seed(db_uri, project_id, namespace="on", owner=OWNER)
            project = SqlAlchemyProjectStore(db_uri).get(project_id, user_id=OWNER)
            assert project is not None
            SqlProjectShareProvider(db_uri).grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
            assert app.state.project_access_provider.level(project, MANAGER) == LEVEL_MANAGE

            refused = await client.delete(f"/v1/projects/{project_id}", headers=manager)
            assert refused.status_code == 404
            assert all(_factory_rows(db_uri, project_id).values())
            deleted = await client.delete(f"/v1/projects/{project_id}", headers=owner)
            assert deleted.status_code == 200
            assert set(_factory_rows(db_uri, project_id).values()) == {0}
        finally:
            app.state.factory.close()
