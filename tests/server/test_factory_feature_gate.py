"""The Factory release gate: the per-owner helper and ``GET /v1/info`` exposure."""

from __future__ import annotations

import asyncio
import contextvars
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from omnigent.factory.notifications import FactoryNotifications
from omnigent.factory.ticket_store import NOTIFICATION_SKIPPED, EventActor
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

_current_user: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "factory_test_user", default=None
)


class _AllowlistFlags(FeatureFlags):
    """An embedded deployment's per-request read: Factory only for allowlisted callers."""

    def enabled(self, feature: Feature) -> bool:
        if feature is Feature.FACTORY:
            return _current_user.get() == "pilot@example.com"
        return super().enabled(feature)

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY:
            return user_id == "pilot@example.com"
        return feature in self.enabled_features


def _build_app(
    db_uri: str,
    tmp_path: Path,
    feature_flags: FeatureFlags,
    permission_store: SqlAlchemyPermissionStore | None = None,
) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=feature_flags,
        permission_store=permission_store,
        auth_provider=UnifiedAuthProvider(source="header")
        if permission_store is not None
        else None,
    )


async def _info_features(app: FastAPI) -> dict[str, bool]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/info")
    assert response.status_code == 200
    return response.json()["features"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("features", "enabled"), [("", False), ("factory", True)])
async def test_factory_gate_follows_the_deployment_flags(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, enabled: bool
) -> None:
    app = _build_app(db_uri, tmp_path, resolve_feature_flags({"OMNIGENT_FEATURES": features}))

    assert app.state.factory_enabled_for("owner@example.com") is enabled
    assert (await _info_features(app))["factory"] is enabled


@pytest.mark.asyncio
async def test_factory_owner_gate_is_independent_of_the_current_users_scope(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path, _AllowlistFlags())

    # The request gate follows its scope; owner checks use the explicit identity.
    for user, expected in (("pilot@example.com", True), ("other@example.com", False)):
        token = _current_user.set(user)
        try:
            assert app.state.factory_enabled_for("pilot@example.com") is True
            assert app.state.factory_enabled_for("other@example.com") is False
            info = await _info_features(app)
        finally:
            _current_user.reset(token)
        assert info["factory"] is expected
    # Without a user scope, the gate stays closed.
    assert app.state.factory_enabled_for(None) is False


@pytest.mark.parametrize("raises", [False, True])
def test_ambient_only_and_failing_owner_flag_providers_fail_closed(
    runtime_init: None, db_uri: str, tmp_path: Path, raises: bool
) -> None:
    class AmbientOnlyFlags(FeatureFlags):
        def enabled(self, feature: Feature) -> bool:
            return True

    class FailingOwnerFlags(AmbientOnlyFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            raise RuntimeError("flag provider unavailable")

    flags = FailingOwnerFlags() if raises else AmbientOnlyFlags()
    app = _build_app(db_uri, tmp_path, flags)
    assert flags.enabled(Feature.FACTORY)
    assert app.state.factory_enabled_for("owner@example.com") is False


@pytest.mark.asyncio
@pytest.mark.parametrize("allowlisted", [False, True])
async def test_notification_discovery_uses_explicit_owner_flags(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    allowlisted: bool,
) -> None:
    flags = _AllowlistFlags() if allowlisted else FeatureFlags()
    permissions = SqlAlchemyPermissionStore(db_uri)
    delivered: list[str] = []

    async def deliver(_app: Any, _inputs: Any, session: Any, _text: str, **_kwargs: Any) -> bool:
        delivered.append(session.id)
        return True

    monkeypatch.setattr("omnigent.server.startup_inputs.deliver_turn", deliver)
    app = _build_app(db_uri, tmp_path, flags, permissions)
    factory = app.state.factory
    sessions = []
    events = []
    for owner in ("pilot@example.com", "other@example.com"):
        project = SqlAlchemyProjectStore(db_uri).create(uuid.uuid4().hex, "Board", owner)
        factory.settings.update(project.id, actor_user_id=owner, changes={"enabled": True})
        session = SqlAlchemyConversationStore(db_uri).create_conversation(project_id=project.id)
        permissions.grant(owner, session.id, LEVEL_OWNER)
        sessions.append(session.id)
        ticket = factory.tickets.create_ticket(
            project.id,
            title="Investigate",
            description="",
            stage_id="todo",
            actor=EventActor(owner),
        )
        factory.tickets.link_session(project.id, ticket.id, session.id)
        events.append(
            factory.tickets.append_event(
                project.id,
                ticket.id,
                kind="comment",
                payload={"text": "Please investigate."},
                actor=EventActor(owner),
            )
        )

    completed = asyncio.Event()
    run_pass = FactoryNotifications.run_pass

    async def record_pass(worker: FactoryNotifications) -> bool:
        result = await run_pass(worker)
        completed.set()
        return result

    monkeypatch.setattr(FactoryNotifications, "run_pass", record_pass)
    assert _current_user.get() is None and not flags.enabled(Feature.FACTORY)
    with recorded_statements(db_uri) as statements:
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(completed.wait(), timeout=5)
    assert delivered == ([sessions[0]] if allowlisted else [])
    assert any("project_ticket_events" in statement for statement in statements) is allowlisted
    if allowlisted:
        other = events[1]
        assert (
            next(
                event
                for event in factory.tickets.list_events(other.project_id, other.ticket_id).items
                if event.id == other.id
            ).notification_state
            == NOTIFICATION_SKIPPED
        )
