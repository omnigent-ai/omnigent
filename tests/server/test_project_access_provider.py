"""The pluggable project access provider: levels, the default provider, and darkness.

While ``factory`` is off, project and session access stay owner-only and no
route consults the injected provider.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from fastapi import FastAPI

from omnigent.db.db_models import SqlPreference, SqlProject, current_workspace_id
from omnigent.entities import Project
from omnigent.errors import OmnigentError
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.factory.sharing_policy import SharingPolicyProvider
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.access import (
    GRANTABLE_LEVELS,
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    MAX_LEVELS_BATCH,
    DefaultProjectAccessProvider,
    Grant,
    Page,
    ProjectAccessProvider,
    ProjectGrantCleanup,
    session_level_via_project,
)
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

ALICE = "alice@example.com"
BOB = "bob@example.com"
AGENT_ID = "087b7cb7ac30abf4debfaa578d052ec6"
_PROVIDER_METHODS = (
    "level",
    "levels",
    "shared_with_me",
    "grants",
    "grant",
    "revoke",
    "session_levels",
    "on_project_created",
    "on_project_deleted",
)


def _project(owner: str | None) -> Project:
    return Project(id="a" * 32, name="Board", user_id=owner, created_at=0)


def test_projects_have_three_levels_all_grantable() -> None:
    # Share rows store these numbers, so they must never change.
    assert (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE) == (1, 2, 3)
    assert GRANTABLE_LEVELS == (LEVEL_READ, LEVEL_EDIT, LEVEL_MANAGE)


@pytest.mark.parametrize(
    ("project_level", "session_level"),
    [
        (LEVEL_MANAGE, LEVEL_EDIT),
        (LEVEL_EDIT, LEVEL_EDIT),
        (LEVEL_READ, LEVEL_READ),
        (None, None),
        (0, None),
        (-1, None),
        # The session owner level is not a project level.
        (LEVEL_OWNER, None),
        (9, None),
    ],
)
def test_session_level_via_project_caps_at_edit_and_unknown_levels_confer_nothing(
    project_level: int | None, session_level: int | None
) -> None:
    assert session_level_via_project(project_level) == session_level


def test_default_provider_gives_the_owner_manage_and_nobody_else_a_level() -> None:
    provider = DefaultProjectAccessProvider()

    assert isinstance(provider, ProjectAccessProvider)
    assert isinstance(provider, ProjectGrantCleanup)
    assert provider.level(_project(ALICE), ALICE) == LEVEL_MANAGE
    assert provider.level(_project(ALICE), BOB) is None
    assert provider.level(_project(ALICE), None) is None
    # Single-user mode: the reserved owner scope owns its projects.
    assert provider.level(_project(None), None) == LEVEL_MANAGE
    assert provider.levels(["a" * 32], BOB) == {}
    assert provider.session_levels(BOB, ["s" * 32]) == {}
    assert provider.shared_with_me(BOB, after=None, limit=50) == Page(items=[])
    assert provider.grants(_project(ALICE), after=None, limit=50) == Page(items=[])
    provider.revoke(_project(ALICE), BOB, actor=ALICE)
    provider.on_project_created(_project(ALICE))
    provider.on_project_deleted(_project(ALICE))


@pytest.mark.parametrize("level", GRANTABLE_LEVELS)
@pytest.mark.parametrize("grantee", [BOB, ALICE])
def test_default_provider_refuses_every_grant_and_never_lists_the_owner(
    level: int, grantee: str
) -> None:
    provider = DefaultProjectAccessProvider()
    project = _project(ALICE)

    with pytest.raises(OmnigentError, match="doesn't support sharing projects"):
        provider.grant(project, grantee, level, actor=ALICE)
    assert provider.level(project, BOB) is None
    # The owner's MANAGE isn't a grant: a grant can't lower it and it's never listed.
    assert provider.level(project, ALICE) == LEVEL_MANAGE
    assert ALICE not in [g.user_id for g in provider.grants(project, after=None, limit=50).items]


def test_default_provider_bounds_its_inputs() -> None:
    provider = DefaultProjectAccessProvider()

    with pytest.raises(ValueError, match="limit must be positive"):
        provider.shared_with_me(BOB, after=None, limit=0)
    with pytest.raises(ValueError, match="limit must be positive"):
        provider.grants(_project(ALICE), after=None, limit=0)
    assert provider.levels(["a" * 32] * MAX_LEVELS_BATCH, BOB) == {}
    with pytest.raises(ValueError, match=f"at most {MAX_LEVELS_BATCH}"):
        provider.levels(["a" * 32] * (MAX_LEVELS_BATCH + 1), BOB)


class _RecordingProvider(DefaultProjectAccessProvider):
    """The default provider's answers, recording every call made to the provider."""

    def __init__(self) -> None:
        self.calls: list[str] = []


class _StructuralProvider:
    """An owner-only provider implementing the original access contract."""

    def __init__(self) -> None:
        self.inner = DefaultProjectAccessProvider()

    def level(self, project: Project, user_id: str | None) -> int | None:
        return self.inner.level(project, user_id)

    def levels(self, project_ids: Sequence[str], user_id: str) -> dict[str, int]:
        return self.inner.levels(project_ids, user_id)

    def shared_with_me(self, user_id: str, *, after: str | None, limit: int) -> Page[str]:
        return self.inner.shared_with_me(user_id, after=after, limit=limit)

    def grants(self, project: Project, *, after: str | None, limit: int) -> Page[Grant]:
        return self.inner.grants(project, after=after, limit=limit)

    def grant(self, project: Project, user_id: str, level: int, *, actor: str) -> None:
        self.inner.grant(project, user_id, level, actor=actor)

    def revoke(self, project: Project, user_id: str, *, actor: str) -> None:
        self.inner.revoke(project, user_id, actor=actor)

    def session_levels(self, user_id: str, session_ids: Sequence[str]) -> dict[str, int]:
        return self.inner.session_levels(user_id, session_ids)

    def on_project_created(self, project: Project) -> None:
        self.inner.on_project_created(project)

    def on_project_deleted(self, project: Project) -> None:
        self.inner.on_project_deleted(project)


def _recording(name: str) -> Callable[..., Any]:
    inner = getattr(DefaultProjectAccessProvider, name)

    def method(self: _RecordingProvider, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(name)
        return inner(self, *args, **kwargs)

    return method


for _name in (*_PROVIDER_METHODS, "cleanup_project_grants"):
    setattr(_RecordingProvider, _name, _recording(_name))


def _build_app(
    db_uri: str,
    tmp_path: Path,
    provider: ProjectAccessProvider | None,
    features: str | FeatureFlags = "",
    *,
    project_store: SqlAlchemyProjectStore | None = None,
    plane: str | None = None,
) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        project_store=project_store or SqlAlchemyProjectStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=UnifiedAuthProvider(source="header"),
        feature_flags=(
            features
            if isinstance(features, FeatureFlags)
            else resolve_feature_flags({"OMNIGENT_FEATURES": features})
        ),
        project_access_provider=provider,
        **({"plane": plane} if plane is not None else {}),
    )


def test_create_app_caps_the_project_shares_provider_or_an_injected_one(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    default = _build_app(db_uri, tmp_path, None).state.project_access_provider
    assert isinstance(default, SharingPolicyProvider)
    assert isinstance(default.inner, SqlProjectShareProvider)
    provider = _RecordingProvider()
    installed = _build_app(db_uri, tmp_path, provider).state.project_access_provider
    assert isinstance(installed, SharingPolicyProvider) and installed.inner is provider


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["store", "http"])
@pytest.mark.parametrize("gate", ["off", "owner-off", "unavailable"])
async def test_project_delete_gates_only_new_provider_work(
    runtime_init: None, db_uri: str, tmp_path: Path, path: str, gate: str
) -> None:
    # Compare real transactions: provider queries can hide behind the historical cleanup.
    class ExternalProvider(_StructuralProvider):
        def cleanup_project_grants(self, project: Project, *, session: sa.orm.Session) -> bool:
            session.execute(
                sa.delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == project.user_id,
                    SqlPreference.key == "external_grants",
                )
            )
            return True

    class OwnerFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return feature == Feature.FACTORY or super().enabled(feature)

        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            if feature != Feature.FACTORY:
                return self.enabled(feature)
            if gate == "unavailable":
                raise RuntimeError("Flag service unavailable")
            return user_id != ALICE

    projects = SqlAlchemyProjectStore(db_uri, sql_grants_ready=lambda: False)
    app = _build_app(db_uri, tmp_path, _StructuralProvider(), "factory", project_store=projects)
    project_id = "b" * 32
    marker = sa.select(SqlPreference.key).where(SqlPreference.key == "external_grants")
    with projects._engine.begin() as connection:
        connection.execute(
            sa.insert(SqlPreference).values(
                workspace_id=current_workspace_id(),
                user_id=ALICE,
                key="external_grants",
                value="1",
            )
        )
    baseline: list[str] = []
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for state in ("baseline", "off", "on"):
                if state == "off":
                    app.state.project_access_provider.inner = ExternalProvider()
                    app.state.feature_flags = (
                        resolve_feature_flags({"OMNIGENT_FEATURES": "-factory"})
                        if gate == "off"
                        else OwnerFlags(enabled_features=app.state.feature_flags.enabled_features)
                    )
                elif state == "on":
                    app.state.feature_flags = resolve_feature_flags(
                        {"OMNIGENT_FEATURES": "factory"}
                    )
                projects.create(project_id, "Delete", ALICE)
                with projects._engine.begin() as connection:
                    connection.execute(
                        sa.update(SqlProject)
                        .where(SqlProject.id == project_id)
                        .values(config='{"factory":{}}')
                    )
                with recorded_statements(engines=[projects._engine]) as statements:
                    if path == "store":
                        assert projects.delete(project_id, user_id=ALICE)
                    else:
                        response = await client.delete(
                            f"/v1/projects/{project_id}", headers={"X-Forwarded-Email": ALICE}
                        )
                        assert response.status_code == 200, response.text
                if state == "baseline":
                    baseline = list(statements)
                elif state == "off":
                    assert statements == baseline
                else:
                    assert len(statements) == len(baseline) + 1
                with projects._engine.connect() as connection:
                    assert (connection.scalar(marker) is not None) is (state != "on")
    finally:
        app.state.factory.close()


@pytest.mark.asyncio
async def test_structural_provider_without_cleanup_supports_project_delete(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    provider = _StructuralProvider()
    assert not hasattr(provider, "cleanup_project_grants")
    assert isinstance(provider, ProjectAccessProvider)
    assert not isinstance(provider, ProjectGrantCleanup)
    projects = SqlAlchemyProjectStore(db_uri, sql_grants_ready=lambda: False)
    app = _build_app(db_uri, tmp_path, provider, "-factory", project_store=projects)
    project = projects.create("c" * 32, "Delete", ALICE)
    with projects._engine.begin() as connection:
        connection.execute(
            sa.update(SqlProject)
            .where(SqlProject.id == project.id)
            .values(config='{"factory":{}}')
        )
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            with recorded_statements(engines=[projects._engine]) as statements:
                response = await client.delete(
                    f"/v1/projects/{project.id}", headers={"X-Forwarded-Email": ALICE}
                )
        assert response.status_code == 200, response.text
        assert projects.get(project.id, user_id=ALICE) is None
        assert statements and not any("project_shares" in sql for sql in statements)
        assert not any("preferences.user_id IN" in sql for sql in statements)
    finally:
        app.state.factory.close()


def _seed_session(db_uri: str, owner: str) -> str:
    agents = SqlAlchemyAgentStore(db_uri)
    if agents.get(AGENT_ID) is None:
        agents.create(agent_id=AGENT_ID, name="test-agent", bundle_location=f"{AGENT_ID}/bundle")
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        title="Alice's session", agent_id=AGENT_ID
    )
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in (ALICE, BOB):
        permissions.ensure_user(user)
    permissions.grant(owner, session.id, LEVEL_OWNER)
    return session.id


async def _exercise_project_and_session_access(app: FastAPI, session_id: str) -> list[Any]:
    """Drive project list/get and session access as the owner and as another user."""
    alice = {"X-Forwarded-Email": ALICE}
    bob = {"X-Forwarded-Email": BOB}
    observed: list[Any] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post("/v1/projects", json={"name": "Board"}, headers=alice)
        assert created.status_code == 200
        project_id = created.json()["id"]
        filed = await client.patch(
            f"/v1/sessions/{session_id}", json={"project_id": project_id}, headers=alice
        )
        observed.append(filed.status_code)
        for headers in (alice, bob):
            listing = await client.get("/v1/projects", headers=headers)
            observed.append((listing.status_code, [p["name"] for p in listing.json()["data"]]))
            fetched = await client.get(f"/v1/projects/{project_id}", headers=headers)
            observed.append(fetched.status_code)
            session = await client.get(f"/v1/sessions/{session_id}", headers=headers)
            observed.append(session.status_code)
            sessions = await client.get(
                "/v1/sessions", params={"project": "Board"}, headers=headers
            )
            observed.append((sessions.status_code, [s["id"] for s in sessions.json()["data"]]))
    return observed


@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "-factory"])
async def test_factory_off_never_consults_the_provider_and_keeps_owner_only_access(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str
) -> None:
    provider = _RecordingProvider()
    app = _build_app(db_uri, tmp_path, provider, features)
    assert app.state.factory_enabled_for(ALICE) is False

    session_id = _seed_session(db_uri, ALICE)

    observed = await _exercise_project_and_session_access(app, session_id)

    assert provider.calls == []
    # Main's owner-only behavior: Alice files, lists and opens; Bob sees nothing.
    assert observed == [
        200,
        (200, ["Board"]),
        200,
        200,
        (200, [session_id]),
        (200, []),
        404,
        404,
        (200, []),
    ]
