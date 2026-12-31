"""Factory's lifecycle hooks: the runtime's gates and the project-delete cascade."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import AsyncIterator, Sequence
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import (
    SqlPreference,
    SqlProject,
    SqlProjectShare,
    SqlUser,
    current_workspace_id,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory import runtime as runtime_module
from omnigent.factory.beta import kinds
from omnigent.factory.beta.kinds import DocKind
from omnigent.factory.beta.store import SqlAlchemyBetaFactoryStore
from omnigent.factory.identity_store import SqlAlchemyProjectIdentityStore
from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.runtime import FactoryRuntime
from omnigent.factory.seen import seen_key
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.factory.ticket_store import EventActor, SqlAlchemyProjectTicketStore
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, RESERVED_USER_LOCAL, UnifiedAuthProvider
from omnigent.server.feature_flags import (
    Feature,
    FeatureFlags,
    resolve_feature_flags,
)
from omnigent.server.permissions import session_owner_id
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import LEVEL_MANAGE, DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.factory.conftest import TEST_KEY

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
        project_store=overrides.pop("project_store", None) or SqlAlchemyProjectStore(db_uri),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        project_access_provider=overrides.pop("project_access_provider", None)
        or SqlProjectShareProvider(db_uri),
        **overrides,
    )


@pytest_asyncio.fixture
async def client_for(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    opened: list[tuple[FastAPI, httpx.AsyncClient]] = []

    def make(features: str, **overrides: Any) -> tuple[FastAPI, httpx.AsyncClient]:
        app = _app(db_uri, tmp_path, features, **overrides)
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
    monkeypatch.setitem(kinds.DOC_KINDS, TEST_KIND, DocKind(code=250, cap=10, key=TEST_KEY))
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
async def test_factory_off_server_construction_defers_number_schema_detection(
    client_for: Any, db_uri: str
) -> None:
    engine = get_or_create_engine(db_uri)
    with recorded_statements(engines=[engine]) as statements:
        client_for("")
    assert not any(
        marker in sql
        for sql in statements
        for marker in ("project_tickets", "project_ticket_counters", "pg_index")
    )


@pytest.mark.asyncio
async def test_deletion_scope_shares_number_readiness_across_worker_threads(db_uri: str) -> None:
    reads: list[bool] = []
    now = [0.0]

    def numbers_ready() -> bool:
        ready = bool(reads)
        reads.append(ready)
        return ready

    projects = SqlAlchemyProjectStore(db_uri, ticket_numbers_ready=numbers_ready)
    projects._monotonic = lambda: now[0]
    with projects.project_deletion_scope():
        assert not await asyncio.to_thread(projects.ticket_numbers_ready)
        now[0] = 60.0
        assert not await asyncio.to_thread(projects.ticket_numbers_ready)
    assert await asyncio.to_thread(projects.ticket_numbers_ready)
    assert reads == [False, True]


@pytest.mark.asyncio
async def test_default_project_delete_keeps_its_statements(client_for: Any, db_uri: str) -> None:
    projects = SqlAlchemyProjectStore(db_uri)
    _app, client = client_for("", project_store=projects)
    project_id = await _create_project(client)
    assert projects.ticket_numbers_ready()
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.id == project_id)
            .values(config='{"factory":{}}')
        )
    with recorded_statements(engines=[engine]) as statements:
        response = await client.delete(f"/v1/projects/{project_id}")
    assert response.status_code == 200, response.text
    expected = json.loads(
        (Path(__file__).parent / "fixtures" / "project_delete_statements.json").read_text()
    )
    dialect = "postgresql" if engine.dialect.name == "cockroachdb" else engine.dialect.name
    assert statements == expected[dialect]


@pytest.mark.asyncio
async def test_flag_off_non_owner_project_delete_keeps_its_statements(
    client_for: Any, db_uri: str
) -> None:
    from tests.server.test_factory_access import _factory_for

    app, client = client_for("factory", auth_provider=UnifiedAuthProvider(source="header"))
    owner = {"X-Forwarded-Email": OWNER}
    project_id = await _create_project(client, headers=owner)
    app.state.feature_flags = _factory_for(set(), "factory")
    assert app.state.factory.may_be_enabled()
    assert not app.state.factory.enabled_for(OWNER)
    assert not app.state.factory.enabled_for(MANAGER)
    with recorded_statements(engines=[sa.Engine]) as statements:
        refused = await client.delete(
            f"/v1/projects/{project_id}", headers={"X-Forwarded-Email": MANAGER}
        )
    assert refused.status_code == 404
    # Ownership lookup and delete each read once; the Factory reader stays closed.
    assert sum("FROM projects" in sql for sql in statements) == 2, statements
    if get_or_create_engine(db_uri).dialect.name == "sqlite":
        assert len(statements) == 7, statements
    assert (await client.get(f"/v1/projects/{project_id}", headers=owner)).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "factory"], ids=["flag-off", "flag-on"])
@pytest.mark.parametrize("initially_ready", [False, True])
@pytest.mark.parametrize("initially_sql_ready", [False, True])
async def test_project_delete_reads_table_readiness_once(
    client_for: Any,
    db_uri: str,
    features: str,
    initially_ready: bool,
    initially_sql_ready: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[bool] = []
    sql_reads: list[bool] = []
    number_reads: list[bool] = []

    def ready() -> bool:
        value = initially_ready if not reads else not initially_ready
        reads.append(value)
        return value

    def sql_ready() -> bool:
        value = initially_sql_ready if not sql_reads else not initially_sql_ready
        sql_reads.append(value)
        return value

    def numbers_ready() -> bool:
        value = not number_reads
        number_reads.append(value)
        return value

    projects = SqlAlchemyProjectStore(
        db_uri,
        factory_tables_ready=ready,
        sql_grants_ready=sql_ready,
        ticket_numbers_ready=numbers_ready,
    )
    provider = DefaultProjectAccessProvider()
    notified: list[str] = []
    cleaned: list[str] = []

    def cleanup(project: Project, *, session: sa.orm.Session) -> bool:
        cleaned.append(project.id)
        return True

    def on_deleted(project: Project) -> None:
        assert projects.get(project.id, user_id=None) is None
        notified.append(project.id)

    monkeypatch.setattr(provider, "on_project_deleted", on_deleted)
    monkeypatch.setattr(provider, "cleanup_project_grants", cleanup)
    app, client = client_for(features, project_store=projects, project_access_provider=provider)
    project_id = await _create_project(client)
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.id == project_id)
            .values(config='{"factory":{}}')
        )
    with recorded_statements(engines=[engine]) as statements:
        response = await client.delete(f"/v1/projects/{project_id}")
    assert response.status_code == 200, response.text
    assert notified == [project_id]
    assert reads == [initially_ready]
    assert sql_reads == [initially_sql_ready]
    assert number_reads == ([True] if initially_ready else [])
    assert cleaned == ([project_id] if initially_ready else [])
    assert statements
    tables = {
        table
        for sql in statements
        for table in re.findall(r"(?:FROM|JOIN|UPDATE|INTO) (\w+)", sql)
    }
    if initially_ready:
        assert {"project_tickets", "project_identities"} <= tables
        assert ("project_shares" in tables) is initially_sql_ready
        if not initially_sql_ready:
            assert not any("preferences.user_id IN" in sql for sql in statements)
    else:
        assert tables == {"projects"}
        assert app.state.factory._stores == {}
    assert projects.factory_tables_ready() is not initially_ready
    assert projects.sql_grants_ready() is not initially_sql_ready


@pytest.mark.parametrize("wrapped_provider", [False, True])
def test_direct_project_cleanup_skips_unready_tables(
    runtime_init: None, db_uri: str, tmp_path: Path, wrapped_provider: bool
) -> None:
    projects = SqlAlchemyProjectStore(db_uri, factory_tables_ready=lambda: False)
    app = _app(db_uri, tmp_path, "factory", project_store=projects)
    project = Project(
        id=uuid.uuid4().hex, name="Cleanup", user_id=None, created_at=0, config={"factory": {}}
    )
    factory = app.state.factory
    if not wrapped_provider:
        factory._access_provider = factory._access_provider.inner
    try:
        with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
            assert factory.project_cleanup_users(project) == [RESERVED_USER_LOCAL]
            assert factory.prepare_project_deletion(project)
            assert factory.delete_project_data(project)
    finally:
        factory.close()
    assert statements == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "namespace"),
    [("", None), ("factory", None)],
    ids=["flag-off", "flag-on-project-not-opted-in"],
)
async def test_a_gated_off_project_delete_runs_no_factory_query(
    client_for: Any, db_uri: str, beta_doc_kind: str, features: str, namespace: str | None
) -> None:
    app, client = client_for(features)
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace=namespace)
    before = _factory_rows(db_uri, project_id)
    config = (await client.get(f"/v1/projects/{project_id}")).json()["config"]
    info = await client.get("/v1/info")
    assert info.status_code == 200 and info.json()["factory_ticket_cleanup"] is True
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
        preview = await client.post(f"/v1/projects/{project_id}/tickets:delete-all?dry_run=true")
        assert preview.status_code == 200 and preview.json()["remaining"] == 0
        cleanup = await client.post(f"/v1/projects/{project_id}/tickets:delete-all")
        assert cleanup.status_code == 200
        assert cleanup.json() == {"deleted": 0, "removed_rows": 0, "remaining": 0}
        assert (await client.get(f"/v1/projects/{project_id}")).json()["config"] == config
        response = await client.delete(f"/v1/projects/{project_id}")

    assert response.status_code == 200
    assert statements, "the project delete itself should have run"
    touched = [s for s in statements if any(table in s for table in FACTORY_TABLES)]
    assert touched == [] and not any("beta_factory" in s for s in statements)
    # Never-used cleanup only opens the project reader, with no Factory data stores.
    assert set(app.state.factory._stores) == {"projects"}
    assert _factory_rows(db_uri, project_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "namespace", ["on", "off", "release-off"], ids=["turned-on", "turned-off", "release-off"]
)
async def test_factory_project_deletion_requires_explicit_ticket_cleanup(
    client_for: Any,
    db_uri: str,
    beta_doc_kind: str,
    namespace: str,
) -> None:
    app, client = client_for("factory")
    project_id, other_id = await _create_project(client), await _create_project(client)
    for target in (project_id, other_id):
        _seed(db_uri, target, namespace=namespace)
    marker = uuid.uuid4().hex
    for target in (project_id, other_id):
        app.state.factory.seen.update(
            "member@example.com", target, lambda state, now: state.mark(marker, 1, now)
        )
    project = app.state.factory.project(project_id)
    assert project is not None
    SqlProjectShareProvider(db_uri).revoke(
        project, "member@example.com", actor=cast(str, project.user_id)
    )
    former_member_row = sa.select(SqlPreference.key).where(
        SqlPreference.workspace_id == current_workspace_id(),
        SqlPreference.user_id == "member@example.com",
        SqlPreference.key == seen_key(project_id),
    )
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(former_member_row).first() is None
    before = _factory_rows(db_uri, project_id)
    assert before.pop("project_shares") == 0
    assert all(before.values())
    if namespace == "release-off":
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})

    before = _factory_rows(db_uri, project_id)
    response = await client.delete(f"/v1/projects/{project_id}")
    assert response.status_code == 409
    assert "tickets first" in response.text
    assert _factory_rows(db_uri, project_id) == before
    before_config = app.state.factory.project(project_id).config
    preview = await client.post(f"/v1/projects/{project_id}/tickets:delete-all?dry_run=true")
    assert preview.status_code == 200 and preview.json()["remaining"] == 1
    assert _factory_rows(db_uri, project_id) == before
    assert app.state.factory.project(project_id).config == before_config
    cleanup = await client.post(f"/v1/projects/{project_id}/tickets:delete-all")
    assert cleanup.status_code == 200, cleanup.text
    assert cleanup.json() == {"deleted": 1, "removed_rows": 3, "remaining": 0}
    kept = _factory_rows(db_uri, project_id)
    assert kept["project_identities"] == before["project_identities"]
    assert app.state.factory.project(project_id).config["factory"]["enabled"] is False
    with recorded_statements(engines=[get_or_create_engine(db_uri)]) as deletion_statements:
        response = await client.delete(f"/v1/projects/{project_id}")
    assert not any("beta_factory" in statement for statement in deletion_statements)
    with pytest.raises(OmnigentError) as missing:
        app.state.factory.identities.create_identity(
            project_id, actor_user_id=None, name="After deletion"
        )
    assert missing.value.code == ErrorCode.NOT_FOUND

    assert response.status_code == 200
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 404
    # Core deletion commits independently; the leased sweep removes beta rows later.
    remaining = _factory_rows(db_uri, project_id)
    assert remaining.pop("beta_factory_docs") == before["beta_factory_docs"]
    assert set(remaining.values()) == {0}
    await asyncio.to_thread(app.state.factory._retention_run, "delete-test")
    assert set(_factory_rows(db_uri, project_id).values()) == {0}
    assert all(_factory_rows(db_uri, other_id).values())
    with get_or_create_engine(db_uri).connect() as connection:
        assert connection.execute(former_member_row).first() is None
    assert app.state.factory.seen.get("member@example.com", other_id).read_past(marker, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("residual_shares", "external_provider"),
    [(0, False), (200, False), (201, False), (200, True), (201, True)],
)
async def test_a_large_board_is_removed_over_retries_before_its_project(
    client_for: Any,
    db_uri: str,
    beta_doc_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    residual_shares: int,
    external_provider: bool,
) -> None:
    monkeypatch.setattr(runtime_module, "PROJECT_DELETE_MAX_BATCHES", 1)
    _app, client = client_for(
        "factory",
        **(
            {"project_access_provider": DefaultProjectAccessProvider()}
            if external_provider
            else {}
        ),
    )
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace="on")
    if residual_shares:
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.insert(SqlProjectShare),
                [
                    {
                        "workspace_id": current_workspace_id(),
                        "project_id": project_id,
                        "user_id": f"member-{index}@example.com",
                        "level": LEVEL_EDIT,
                        "created_at": 0,
                    }
                    for index in range(residual_shares - 1)
                ],
            )
    # A registered external provider must also drain state left by the SQL provider.
    with get_or_create_engine(db_uri).begin() as connection:
        members = connection.scalars(
            sa.select(SqlProjectShare.user_id).where(
                SqlProjectShare.workspace_id == current_workspace_id(),
                SqlProjectShare.project_id == project_id,
            )
        ).all()
        connection.execute(
            sa.insert(SqlPreference),
            [
                {
                    "workspace_id": current_workspace_id(),
                    "user_id": user,
                    "key": seen_key(project_id),
                    "value": "{}",
                }
                for user in members
            ],
        )
    tickets = SqlAlchemyProjectTicketStore(db_uri)
    for index in range(150):
        tickets.create_ticket(
            project_id, title=f"t{index}", description="", stage_id="open", actor=EventActor()
        )

    # DELETE cannot clear tickets; explicit cleanup precedes share-cleanup retries.
    first = await client.delete(f"/v1/projects/{project_id}")
    assert first.status_code == 409
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 200
    for _ in range(3):
        cleared = await client.post(f"/v1/projects/{project_id}/tickets:delete-all")
        assert cleared.status_code == 200, cleared.text
        if cleared.json()["remaining"] == 0:
            break
    else:
        pytest.fail("ticket cleanup did not finish within its expected batches")
    second = await client.delete(f"/v1/projects/{project_id}")
    if residual_shares >= 200:
        assert second.status_code == 409, second.text
        assert _factory_rows(db_uri, project_id)["project_shares"] == residual_shares - 200
        with get_or_create_engine(db_uri).connect() as connection:
            assert (
                connection.scalar(
                    sa.select(sa.func.count())
                    .select_from(SqlPreference)
                    .where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.key == seen_key(project_id),
                    )
                )
                == residual_shares - 200
            )
        assert (await client.get(f"/v1/projects/{project_id}")).status_code == 200
        assert _factory_rows(db_uri, project_id)["project_identities"] == 0
        retried = await client.post(f"/v1/projects/{project_id}/tickets:delete-all")
        assert retried.status_code == 200 and retried.json()["remaining"] == 0
        assert _factory_rows(db_uri, project_id)["project_identities"] == 0
        final = await client.delete(f"/v1/projects/{project_id}")
        assert final.status_code == 200, final.text
    else:
        assert second.status_code == 200, second.text
    assert all(
        count == 0
        for table, count in _factory_rows(db_uri, project_id).items()
        if table != "beta_factory_docs"
    )
    with get_or_create_engine(db_uri).connect() as connection:
        assert not connection.scalars(
            sa.select(SqlPreference.user_id).where(
                SqlPreference.workspace_id == current_workspace_id(),
                SqlPreference.key == seen_key(project_id),
            )
        ).all()


class _PilotOnlyFlags(FeatureFlags):
    """An embedded deployment that turns Factory on per user, not deployment-wide."""

    def enabled(self, feature: Feature) -> bool:
        return False if feature is Feature.FACTORY else super().enabled(feature)


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "factory", "pilot", "background-closed"])
async def test_the_server_starts_and_stops_beta_retention_with_the_flag(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str
) -> None:
    from omnigent.server import session_hooks

    app = _app(
        db_uri,
        tmp_path,
        "" if features == "pilot" else "factory" if features == "background-closed" else features,
    )
    if features == "pilot":
        app.state.feature_flags = _PilotOnlyFlags()
        app.state.factory_background_gate = lambda: True
    elif features == "background-closed":
        app.state.factory_background_gate = lambda: False
    async with app.router.lifespan_context(app):
        task = app.state.factory_retention_task
        assert task is not None and not task.done()
        assert app.state.factory in session_hooks._hooks
    assert task.cancelled()
    assert app.state.factory not in session_hooks._hooks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opens_later", "owned"),
    [(False, True), (True, None), (True, True), (True, False)],
    ids=["closed", "no-hook", "owned", "foreign"],
)
async def test_retention_asks_the_gate_before_each_run(
    db_uri: str, beta_doc_kind: str, opens_later: bool, owned: bool | None
) -> None:
    # Real retention must gate every pass and retire managers before their bindings vanish.
    from omnigent.db.beta_factory_models import SqlBetaFactoryDoc, SqlBetaFactoryEvent
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    expired, orphan = uuid.uuid4().hex, uuid.uuid4().hex
    # Only purge can remove the live project's expired document; sweep owns the orphan.
    SqlAlchemyProjectStore(db_uri).create(expired, "Live retention project", None)
    store = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _project: True)
    for project in (expired, orphan):
        assert store.put_doc(project, beta_doc_kind, "k", {"v": 1})
    assert store.append_events(orphan, "usage", [{"v": 1}]) == 1
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    binding, manager = uuid.uuid4().hex, uuid.uuid4().hex
    tasks.create(
        manager,
        "Slack manager",
        **manager_configuration(orphan, binding, "C0RETENTION"),
        user_id=OWNER,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
    )
    store.put_with_claim(
        orphan,
        "slack_binding",
        binding,
        {
            "v": 1,
            "channel_id": "C0RETENTION",
            "manager_task_id": manager,
            "created_manager_task_id": manager,
            "linked_by": OWNER,
        },
        claim_kind="slack_channel",
    )
    with get_or_create_engine(db_uri).begin() as connection:
        connection.execute(
            sa.update(SqlBetaFactoryDoc)
            .where(SqlBetaFactoryDoc.project_id == expired)
            .values(expires_day=0)
        )
    store.close()

    runtime = FactoryRuntime(
        db_uri, enabled_for=lambda _owner: True, access_provider=DefaultProjectAccessProvider()
    )
    runtime.slack_manager_tasks = lambda: tasks
    runtime.slack_manager_permissions = SqlAlchemyPermissionStore(db_uri)
    closed_ticks, pass_finished = asyncio.Event(), asyncio.Event()
    gate_open, ran, checks = False, False, 0

    def enabled() -> bool:
        nonlocal checks, ran
        checks += 1
        if checks >= 3:
            closed_ticks.set()
        if gate_open and not ran:
            ran = True
            return True
        if ran:
            pass_finished.set()
        return False

    checked = []

    async def owned_projects(project_ids: Sequence[str]) -> set[str]:
        checked.append(list(project_ids))
        return {orphan} if owned else set()

    task = runtime.start_beta_retention(
        enabled=enabled,
        owned_projects=owned_projects if owned is not None else None,
        interval_seconds=0.01,
    )
    try:
        assert task is not None
        with recorded_statements(engines=[sa.Engine]) as statements:
            await asyncio.wait_for(closed_ticks.wait(), 5)
            assert statements == [] and runtime._stores == {} and not checked and not ran
            if opens_later:
                gate_open = True
                await asyncio.wait_for(pass_finished.wait(), 5)
                assert any("beta_factory_docs" in sql for sql in statements)
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        runtime.close()
    with get_or_create_engine(db_uri).connect() as connection:
        remaining = connection.scalar(
            sa.select(sa.func.count())
            .select_from(SqlBetaFactoryDoc)
            .where(
                SqlBetaFactoryDoc.project_id.in_([expired, orphan]),
                SqlBetaFactoryDoc.kind.in_(
                    [kinds.DOC_KINDS[beta_doc_kind].code, kinds.DOC_KINDS["slack_binding"].code]
                ),
            )
        )
        event = connection.scalar(
            sa.select(SqlBetaFactoryEvent.id).where(SqlBetaFactoryEvent.project_id == orphan)
        )
        claim = connection.scalar(
            sa.select(SqlBetaFactoryDoc.doc_key).where(
                SqlBetaFactoryDoc.kind == kinds.DOC_KINDS["slack_channel"].code
            )
        )
    swept = opens_later and owned is not False
    assert checked == ([[orphan]] if opens_later and owned is not None else [])
    assert remaining == int(not opens_later) + 2 * int(not swept)
    assert (event is None) == swept
    assert (claim is None) == opens_later
    saved = tasks.get(manager)
    if swept:
        assert saved is None
    else:
        assert saved is not None and saved.state == "active"
    assert task is not None and task.cancelled()


@pytest.mark.asyncio
async def test_owned_sweep_resumes_after_foreign_pages(
    db_uri: str, beta_doc_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory.background import ProjectOwnership
    from omnigent.factory.beta import store as beta_store
    from omnigent.factory.beta.workers import PROJECT_PAGES_PER_PASS, run_sweep
    from tests.factory._beta_helpers import FakeClock

    clock = FakeClock()
    monkeypatch.setattr(beta_store, "SWEEP_PAGE_MAX", 1)
    store = SqlAlchemyBetaFactoryStore(db_uri, gate=lambda _: True, clock=clock)
    projects = sorted(uuid.uuid4().hex for _ in range(PROJECT_PAGES_PER_PASS + 1))
    for project in projects:
        assert store.put_doc(project, beta_doc_kind, "k", {"v": 1})
    legacy = {"cursor": [1]}
    assert store.acquire_lease("sweep", "other", 120, state=legacy) == legacy
    checked: list[str] = []

    ownership = ProjectOwnership()

    async def owned_projects(project_ids: Sequence[str]) -> set[str]:
        checked.extend(project_ids)
        if projects[0] in project_ids:
            raise RuntimeError("ownership unavailable")
        return {projects[-1]}

    async def sweep() -> None:
        await asyncio.to_thread(
            run_sweep,
            store,
            holder="local",
            filter_projects=ownership.for_sweep(owned_projects),
            sleep=lambda _: None,
        )

    with recorded_statements(db_uri) as statements:
        await sweep()
    assert checked == projects[:-1]
    assert not any("FROM projects" in sql for sql in statements)
    store.release_lease("sweep", "other")
    await sweep()
    assert checked == projects
    assert store.get_doc(projects[-1], beta_doc_kind, "k") is None
    clock.now += runtime_module.BETA_RETENTION_INTERVAL_SECONDS
    assert store.acquire_lease("sweep", "other", 120) == legacy
    await sweep()
    assert checked == projects + projects[:-1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "disabled",
    ["", "deployment", "project", "owner"],
    ids=["on", "deployment-off", "project-off", "owner-off"],
)
async def test_a_manager_deletes_a_factory_project_only_while_factory_is_on(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    beta_doc_kind: str,
    disabled: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A person with Manage deletes a Factory project as its owner; off, only the owner can."""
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

            from omnigent.runner.identity import (
                ORCHESTRATION_SOURCE_HEADER,
                RUNNER_TUNNEL_TOKEN_HEADER,
            )

            path = f"/v1/projects/{project_id}"
            for headers, status in (
                ({"X-Forwarded-Email": "member@example.com"}, 403),
                ({"X-Forwarded-Email": "outsider@example.com"}, 404),
                ({**manager, RUNNER_TUNNEL_TOKEN_HEADER: "agent"}, 403),
            ):
                assert (await client.delete(path, headers=headers)).status_code == status
            refused = await client.delete(path, headers=manager)
            assert refused.status_code == 409 and "tickets first" in refused.text
            assert all(_factory_rows(db_uri, project_id).values())
            # A grant on a project without Factory never lets a non-owner delete it.
            plain_id = await _create_project(client, headers=owner)
            plain = cast(Project, SqlAlchemyProjectStore(db_uri).get(plain_id, user_id=OWNER))
            SqlProjectShareProvider(db_uri).grant(plain, MANAGER, LEVEL_MANAGE, actor=OWNER)
            with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
                refused = await client.delete(f"/v1/projects/{plain_id}", headers=manager)
            assert refused.status_code == 404
            assert not any("project_shares" in sql for sql in statements)
            assert (await client.get(f"/v1/projects/{plain_id}", headers=owner)).status_code == 200
            cleanup_path = f"/v1/projects/{project_id}/tickets:delete-all"
            for source_header in (ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER):
                refused = await client.post(
                    cleanup_path, headers={**owner, source_header: "agent"}
                )
                assert refused.status_code == 403
            refused = await client.post(
                cleanup_path, headers={"X-Forwarded-Email": "member@example.com"}
            )
            assert refused.status_code == 403
            if disabled in ("deployment", "project"):
                app.state.factory.settings.update(
                    project_id, actor_user_id=OWNER, changes={"enabled": False}
                )
            if disabled == "deployment":
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
            elif disabled == "owner":
                from tests.server.test_factory_access import _factory_for

                app.state.feature_flags = _factory_for({MANAGER}, "factory")
            if disabled in ("project", "owner"):
                assert app.state.factory.may_be_enabled()
                assert app.state.factory.enabled_for(MANAGER)
                assert app.state.factory.enabled_for(OWNER) is (disabled != "owner")
            from omnigent.server.auth import SharingMode

            for mode in (SharingMode.OFF, SharingMode.READ_ONLY):
                app.state.factory_sharing_mode = lambda mode=mode: mode
                before = _factory_rows(db_uri, project_id)
                refused = await client.post(cleanup_path, headers=manager)
                assert refused.status_code in (403, 404)
                assert _factory_rows(db_uri, project_id) == before
            app.state.factory_sharing_mode = lambda: SharingMode.ON
            cleared = await client.post(cleanup_path, headers=manager)
            assert cleared.status_code == 200 and cleared.json()["remaining"] == 0
            assert app.state.factory.project(project_id).config["factory"]["enabled"] is (
                disabled not in ("deployment", "project")
            )
            if disabled:
                with recorded_statements(engines=[get_or_create_engine(db_uri)]) as statements:
                    refused = await client.delete(path, headers=manager)
                assert refused.status_code == 404
                assert (await client.get(path, headers=owner)).status_code == 200
                assert not any(table in sql for sql in statements for table in FACTORY_TABLES)
            from omnigent.factory import share_provider

            monkeypatch.setattr(share_provider, "DELETE_BATCH", 2)
            if not disabled:
                SqlProjectShareProvider(db_uri).grant(
                    project, "another@example.com", LEVEL_EDIT, actor=OWNER
                )
                monkeypatch.setattr(
                    app.state.project_access_provider, "on_project_deleted", lambda _project: None
                )
            deleting_user = owner if disabled else manager
            partial = await client.delete(path, headers=deleting_user)
            assert partial.status_code == 409, partial.text
            if not disabled:
                assert _factory_rows(db_uri, project_id)["project_shares"] == 1
            assert _factory_rows(db_uri, project_id)["project_identities"] == 0
            if disabled:
                with pytest.raises(OmnigentError) as ordinary_settings:
                    app.state.factory.settings.update(
                        project_id, actor_user_id=OWNER, changes={"enabled": False}
                    )
                assert ordinary_settings.value.code == ErrorCode.CONFLICT
                retry = await client.post(cleanup_path, headers=owner)
                assert retry.status_code == 200 and retry.json()["remaining"] == 0
                assert app.state.factory.project(project_id).config["factory"]["enabled"] is False
                assert _factory_rows(db_uri, project_id)["project_identities"] == 0
            deleted = await client.delete(path, headers=deleting_user)
            assert deleted.status_code == 200, deleted.text
            assert (await client.get(path, headers=owner)).status_code == 404
            assert all(
                count == 0
                for table, count in _factory_rows(db_uri, project_id).items()
                if table != "beta_factory_docs"
            )
        finally:
            app.state.factory.close()


@pytest.mark.asyncio
async def test_custom_grant_cleanup_refuses_manager_delete_before_any_cleanup(
    client_for: Any, db_uri: str, beta_doc_kind: str
) -> None:
    engine = get_or_create_engine(db_uri)
    cleaned: list[int] = []

    class Provider(DefaultProjectAccessProvider):
        def level(self, project: Project, user_id: str | None) -> int | None:
            if user_id == project.user_id:
                return LEVEL_MANAGE
            with engine.connect() as connection:
                grant = connection.scalar(
                    sa.select(SqlPreference.value).where(
                        SqlPreference.workspace_id == current_workspace_id(),
                        SqlPreference.user_id == user_id,
                        SqlPreference.key == f"project-grant:{project.id}",
                    )
                )
            return LEVEL_MANAGE if grant is not None else None

        def cleanup_project_grants(self, project: Project, *, session: sa.orm.Session) -> bool:
            removed = session.execute(
                sa.delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == MANAGER,
                    SqlPreference.key == f"project-grant:{project.id}",
                )
            ).rowcount
            cleaned.append(removed)
            return removed == 0

    provider = Provider()
    app, client = client_for(
        "factory",
        auth_provider=UnifiedAuthProvider(source="header"),
        project_access_provider=provider,
    )
    owner, manager = {"X-Forwarded-Email": OWNER}, {"X-Forwarded-Email": MANAGER}
    project_id = await _create_project(client, headers=owner)
    _seed(db_uri, project_id, namespace="on", owner=OWNER)
    with engine.begin() as connection:
        connection.execute(
            sa.insert(SqlPreference).values(
                workspace_id=current_workspace_id(),
                user_id=MANAGER,
                key=f"project-grant:{project_id}",
                value="true",
            )
        )
    path = f"/v1/projects/{project_id}"
    assert (await client.post(f"{path}/tickets:delete-all", headers=manager)).status_code == 200
    project = app.state.factory.project(project_id)
    assert project.config["factory"]["enabled"] is True
    assert provider.level(project, MANAGER) == LEVEL_MANAGE
    before = _factory_rows(db_uri, project_id)
    with recorded_statements(engines=[engine]) as statements:
        refused = await client.delete(path, headers=manager)
    assert refused.status_code == 404, refused.text
    assert cleaned == []
    assert not any(is_write_statement(sql) for sql in statements)
    assert _factory_rows(db_uri, project_id) == before
    assert provider.level(project, MANAGER) == LEVEL_MANAGE

    partial = await client.delete(path, headers=owner)
    assert partial.status_code == 409, partial.text
    assert cleaned == [1]
    assert provider.level(project, MANAGER) is None
    assert (await client.get(path, headers=owner)).status_code == 200
    deleted = await client.delete(path, headers=owner)
    assert deleted.status_code == 200, deleted.text
    assert cleaned == [1, 0]
    assert (await client.get(path, headers=owner)).status_code == 404


@pytest.mark.asyncio
async def test_wrapped_grant_cleanup_refuses_manager_delete_before_any_cleanup(
    client_for: Any, db_uri: str, beta_doc_kind: str
) -> None:
    from omnigent.server.auth import SharingMode

    engine = get_or_create_engine(db_uri)
    cleaned: list[int] = []

    class Provider(SharingPolicyProvider):
        def cleanup_project_grants(self, project: Project, *, session: sa.orm.Session) -> bool:
            removed = session.execute(
                sa.delete(SqlProjectShare).where(
                    SqlProjectShare.workspace_id == current_workspace_id(),
                    SqlProjectShare.project_id == project.id,
                    SqlProjectShare.user_id == MANAGER,
                )
            ).rowcount
            cleaned.append(removed)
            return False

    shares = SqlProjectShareProvider(db_uri)
    provider = Provider(
        shares,
        state=SimpleNamespace(sharing_mode=lambda: SharingMode.ON),
        conversations=None,
    )
    app, client = client_for(
        "factory",
        auth_provider=UnifiedAuthProvider(source="header"),
        project_access_provider=provider,
    )
    owner, manager = {"X-Forwarded-Email": OWNER}, {"X-Forwarded-Email": MANAGER}
    project_id = await _create_project(client, headers=owner)
    _seed(db_uri, project_id, namespace="on", owner=OWNER)
    project = app.state.factory.project(project_id)
    shares.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    path = f"/v1/projects/{project_id}"
    assert (await client.post(f"{path}/tickets:delete-all", headers=manager)).status_code == 200
    assert provider.level(project, MANAGER) == LEVEL_MANAGE
    before = _factory_rows(db_uri, project_id)
    grants = shares.grants(project, after=None, limit=10)
    with recorded_statements(engines=[engine]) as statements:
        refused = await client.delete(path, headers=manager)
    assert refused.status_code == 404, refused.text
    assert cleaned == []
    assert not any(is_write_statement(sql) for sql in statements)
    assert _factory_rows(db_uri, project_id) == before
    assert shares.grants(project, after=None, limit=10) == grants
    assert provider.level(project, MANAGER) == LEVEL_MANAGE


@pytest.mark.asyncio
async def test_full_final_share_batch_keeps_manager_authorized_for_retry(
    client_for: Any, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.factory import share_provider

    class Provider(SqlProjectShareProvider):
        cleanup_project_grants = DefaultProjectAccessProvider.cleanup_project_grants

    provider = Provider(db_uri)
    app, client = client_for(
        "factory",
        auth_provider=UnifiedAuthProvider(source="header"),
        project_access_provider=provider,
    )
    owner, manager = {"X-Forwarded-Email": OWNER}, {"X-Forwarded-Email": MANAGER}
    project_id = await _create_project(client, headers=owner)
    app.state.factory.settings.update(project_id, actor_user_id=OWNER, changes={"enabled": True})
    project = app.state.factory.project(project_id)
    provider.grant(project, MANAGER, LEVEL_MANAGE, actor=OWNER)
    monkeypatch.setattr(app.state.project_access_provider, "on_project_deleted", lambda _: None)
    monkeypatch.setattr(share_provider, "DELETE_BATCH", 1)
    path = f"/v1/projects/{project_id}"
    partial = await client.delete(path, headers=manager)
    assert partial.status_code == 409 and "share cleanup" in partial.text, partial.text
    assert _factory_rows(db_uri, project_id)["project_shares"] == 1
    assert (await client.get(path, headers=owner)).status_code == 200
    assert app.state.project_access_provider.cleanup_level(project, MANAGER) == LEVEL_MANAGE
    monkeypatch.setattr(share_provider, "DELETE_BATCH", 2)
    deleted = await client.delete(path, headers=manager)
    assert deleted.status_code == 200, deleted.text
    assert _factory_rows(db_uri, project_id)["project_shares"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["clear", "rewind", "native"])
@pytest.mark.parametrize(
    "identity_state",
    ["live", "deleted_identity", "deleted_project", "globally_disabled", "stale", "pending"],
)
async def test_role_continuations_detach_only_deleted_identities(
    client_for: Any,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    identity_state: str,
) -> None:
    from omnigent.factory.role_launch import (
        ROLE_CONTINUATION_SOURCE_LABEL_KEY,
        role_requires_approval,
    )
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
    from omnigent.server.routes._sessions.common import _TURN_LEVEL_CAP_LABEL
    from omnigent.stores.conversation_store import (
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    )
    from tests.server.integration._session_continuation import (
        continue_session,
        create_placed_session,
        install_live_runner,
        message_texts,
    )

    app, client = client_for("factory")
    project_id = await _create_project(client)
    app.state.factory.settings.update(project_id, actor_user_id=None, changes={"enabled": True})
    identities = app.state.factory.identities
    identity = identities.create_identity(project_id, actor_user_id=None, name="Reviewer")
    store = SqlAlchemyConversationStore(db_uri)
    source_id = await create_placed_session(
        client,
        store,
        host=False,
        executor={"config": {"harness": "claude-sdk", "permission_mode": "default"}},
    )
    store.set_conversation_project(source_id, project_id)
    store.update_conversation(
        source_id,
        harness_override="claude-native" if command == "native" else "claude-sdk",
        terminal_launch_args=[],
    )
    store.set_labels(source_id, {PROJECT_IDENTITY_LABEL_KEY: identity.id})
    assert identities.set_active_session(project_id, identity.id, source_id)
    winner = uuid.uuid4().hex
    if identity_state == "deleted_identity":
        assert identities.delete_identity(project_id, identity.id, actor_user_id=None)
    elif identity_state == "deleted_project":
        deleted = await client.delete(f"/v1/projects/{project_id}")
        assert deleted.status_code == 200, deleted.text
        if command == "native":
            store.set_conversation_project(source_id, None)
    elif identity_state == "globally_disabled":
        app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": ""})
    elif identity_state == "stale":
        assert identities.set_active_session(project_id, identity.id, winner, expected=source_id)
    elif identity_state == "pending":
        store.set_labels(source_id, {PROJECT_IDENTITY_PENDING_LABEL_KEY: "1"})
    source = store.get_conversation(source_id)
    assert source is not None

    filed_peer = None
    with recorded_statements(db_uri) as statements:
        async with install_live_runner(app, monkeypatch):
            if command == "native":
                token = f"runner-{uuid.uuid4().hex}"
                store.replace_runner_id(source_id, token_bound_runner_id(token))
                if identity_state == "deleted_project":
                    assert source.project_id is None and role_requires_approval(source.labels)
                    assert _TURN_LEVEL_CAP_LABEL not in source.labels
                    other_project = await _create_project(client)
                    filed_peer = store.create_conversation(
                        agent_id=source.agent_id,
                        project_id=other_project,
                        runner_id=token_bound_runner_id(token),
                    )
                response = await client.post(
                    "/v1/sessions",
                    json={
                        "agent_id": source.agent_id,
                        "labels": {ROLE_CONTINUATION_SOURCE_LABEL_KEY: source_id, **source.labels},
                    },
                    headers={RUNNER_TUNNEL_TOKEN_HEADER: token},
                )
            else:
                response = await continue_session(client, store, source_id, command)
    if identity_state == "globally_disabled":
        assert not any("project_identities" in statement for statement in statements)
    active = identities.get_identity(project_id, identity.id)
    if identity_state in ("stale", "pending"):
        expected = 400 if command == "native" and identity_state == "pending" else 409
        assert response.status_code == expected, response.text
        assert active is not None and active.active_session_id == (
            winner if identity_state == "stale" else source_id
        )
        return
    assert response.is_success, response.text
    successor = store.get_conversation(
        response.json()["id" if command == "native" else "session_id"]
    )
    assert successor is not None
    assert successor.labels[ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
    assert successor.project_id == (None if identity_state == "deleted_project" else project_id)
    if filed_peer is not None:
        assert response.json()["project_id"] is None
        assert _TURN_LEVEL_CAP_LABEL not in successor.labels
        assert store.get_conversation(filed_peer.id).project_id == filed_peer.project_id
    if identity_state == "live":
        assert active is not None and active.active_session_id == successor.id
        assert successor.labels[PROJECT_IDENTITY_LABEL_KEY] == identity.id
    else:
        if identity_state == "globally_disabled":
            assert active is not None and active.active_session_id == source_id
        else:
            assert active is None
        assert PROJECT_IDENTITY_LABEL_KEY not in successor.labels
        assert PROJECT_IDENTITY_PENDING_LABEL_KEY not in successor.labels
    if command != "native":
        assert message_texts(store, successor.id) == ([] if command == "clear" else ["Q1", "A1"])
    refused = await client.patch(
        f"/v1/sessions/{successor.id}", json={"permission_mode": "bypassPermissions"}
    )
    assert refused.status_code == 400, refused.text


@pytest.mark.asyncio
async def test_ticket_cleanup_and_delete_work_without_decrypting(
    client_for: Any, db_uri: str, beta_doc_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.db import envelope
    from tests.db.test_envelope import _XorCipher

    _app, client = client_for("factory")
    project_id = await _create_project(client)
    cipher = _XorCipher()
    monkeypatch.setitem(envelope._ciphers, envelope.DEFAULT_ENVELOPE_DOMAIN, cipher)
    monkeypatch.setitem(envelope._ciphers, envelope.FACTORY_ENVELOPE_DOMAIN, cipher)
    _seed(db_uri, project_id, namespace="on")

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise envelope.EnvelopeCipherUnavailableError("key service offline")

    monkeypatch.setattr(cipher, "decrypt", unavailable)
    monkeypatch.setattr(cipher, "encrypt", unavailable)
    assert (await client.delete(f"/v1/projects/{project_id}")).status_code == 409
    cleared = await client.post(f"/v1/projects/{project_id}/tickets:delete-all")
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["remaining"] == 0
    assert (await client.delete(f"/v1/projects/{project_id}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("race_stage", ["before_files", "after_files"])
async def test_project_delete_rechecks_tickets_before_removing_other_data(
    client_for: Any,
    db_uri: str,
    beta_doc_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    race_stage: str,
) -> None:
    app, client = client_for("factory")
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace="on")
    assert (await client.post(f"/v1/projects/{project_id}/tickets:delete-all")).status_code == 200
    before = _factory_rows(db_uri, project_id)
    count = app.state.factory.tickets.count_project_tickets
    prepare = app.state.factory.prepare_project_deletion
    inserted = False

    def insert_ticket(target: str) -> None:
        nonlocal inserted
        if not inserted:
            inserted = True
            app.state.factory.tickets.create_ticket(
                target,
                title="Concurrent ticket",
                description="",
                stage_id="open",
                actor=EventActor(),
            )

    def insert_after_count(target: str, *, limit: int = 5_000) -> int:
        remaining = count(target, limit=limit)
        insert_ticket(target)
        return remaining

    def insert_after_prepare(project: Project) -> bool:
        ready = prepare(project)
        assert ready
        insert_ticket(project.id)
        return ready

    with monkeypatch.context() as patch:
        if race_stage == "before_files":
            patch.setattr(app.state.factory.tickets, "count_project_tickets", insert_after_count)
        else:
            patch.setattr(app.state.factory, "prepare_project_deletion", insert_after_prepare)
        refused = await client.delete(f"/v1/projects/{project_id}")
    assert refused.status_code == 409
    if race_stage == "after_files":
        assert "tickets first" in refused.text
    after = _factory_rows(db_uri, project_id)
    assert after["project_tickets"] == 1
    assert after["project_identities"] == before["project_identities"]
    assert after["project_shares"] == before["project_shares"]
    assert (await client.get(f"/v1/projects/{project_id}")).status_code == 200
    assert (await client.post(f"/v1/projects/{project_id}/tickets:delete-all")).status_code == 200
    assert (await client.delete(f"/v1/projects/{project_id}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["seen", "provider"])
async def test_post_delete_failure_keeps_success_and_removes_sql_read_markers(
    client_for: Any,
    db_uri: str,
    beta_doc_kind: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
) -> None:
    from omnigent.server.auth import RESERVED_USER_LOCAL
    from omnigent.server.routes import projects as routes

    app, client = client_for("factory")
    project_id = await _create_project(client)
    _seed(db_uri, project_id, namespace="on")
    for user in (RESERVED_USER_LOCAL, "member@example.com"):
        app.state.factory.seen.update(
            user, project_id, lambda state, now: state.mark("ticket", 1, now)
        )
    assert (await client.post(f"/v1/projects/{project_id}/tickets:delete-all")).status_code == 200
    called: list[str] = []
    announced: list[str | None] = []

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("private failure details")

    def provider_deleted(project: Project) -> None:
        assert SqlAlchemyProjectStore(db_uri).get(project.id, user_id=None) is None
        called.append(project.id)
        if failure == "provider":
            unavailable()

    monkeypatch.setattr(app.state.factory._access_provider, "on_project_deleted", provider_deleted)
    monkeypatch.setattr(routes, "announce_projects_changed", announced.append)
    if failure == "seen":
        monkeypatch.setattr(app.state.factory.seen, "delete_project", unavailable)
    response = await client.delete(f"/v1/projects/{project_id}")
    assert response.status_code == 200
    assert called == [project_id] and announced == [None]
    with get_or_create_engine(db_uri).connect() as connection:
        assert (
            connection.execute(
                sa.select(SqlPreference.key).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.key == seen_key(project_id),
                )
            ).first()
            is None
        )
    assert "Post-delete Factory cleanup failed" in caplog.text
    assert "private failure details" not in caplog.text


@pytest.mark.parametrize(
    "owner_state", ["external-owner", "deleted-owner", "reader", "queued-callback"]
)
def test_bounded_session_reads_restore_the_default_policy(db_uri: str, owner_state: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    root = conversations.create_conversation()
    child = conversations.create_conversation(
        kind="sub_agent",
        parent_conversation_id=root.id,
        labels={"needed": "projected", "unrelated": "full read"},
    )
    permissions.grant(OWNER, root.id, LEVEL_EDIT if owner_state == "reader" else LEVEL_OWNER)
    if owner_state == "deleted-owner":
        permissions.ensure_user(OWNER)
        with get_or_create_engine(db_uri).begin() as connection:
            connection.execute(
                sa.update(SqlUser)
                .where(SqlUser.workspace_id == current_workspace_id(), SqlUser.id == OWNER)
                .values(deleted_at=1)
            )
    expected_owner = None if owner_state in {"deleted-owner", "reader"} else OWNER
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: True,
        access_provider=SqlProjectShareProvider(db_uri),
        conversation_store=conversations,
        session_owner=partial(session_owner_id, conversations, permissions),
    )
    try:
        with pytest.raises(RuntimeError, match="End operation"):
            with factory.bounded_session_reads(("needed",)):
                projected = factory.session_conversation(child.id)
                assert projected is not None and projected.labels == {"needed": "projected"}
                with recorded_statements(db_uri) as statements:
                    assert factory.owner_of_session(projected) == expected_owner
                    assert factory.owner_of_session(root) == expected_owner
                owner_reads = [
                    query for query in statements if "FROM session_permissions" in query
                ]
                assert len(owner_reads) == 1
                assert "ORDER BY session_permissions.user_id" in owner_reads[0]
                assert "LIMIT" in owner_reads[0]
                if owner_state == "queued-callback":
                    from omnigent.factory.beta.usage import UsageDelivery

                    delivery = UsageDelivery()
                    try:
                        observed = []
                        delivery.submit(
                            lambda: observed.append(factory.session_conversation(child.id))
                        )
                        assert delivery.flush()
                        assert observed[0].labels == child.labels
                        assert factory.session_conversation(child.id).labels == {
                            "needed": "projected"
                        }
                    finally:
                        delivery.close()
                raise RuntimeError("End operation")
        with recorded_statements(db_uri) as statements:
            complete = factory.session_conversation(child.id)
            assert complete is not None and complete.labels["unrelated"] == "full read"
            assert factory.owner_of_session(complete) == expected_owner
        # The default read ranks grants, so its ORDER BY is the level's rank.
        assert any("ORDER BY CASE session_permissions.level WHEN" in query for query in statements)
    finally:
        factory.close()
