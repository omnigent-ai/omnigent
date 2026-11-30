"""The Factory release gates: per-owner helpers and ``GET /v1/info`` exposure."""

from __future__ import annotations

import contextvars
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

_current_user: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "factory_test_user", default=None
)


class _AllowlistFlags(FeatureFlags):
    """An embedded deployment's per-request read: Factory only for allowlisted callers."""

    def enabled(self, feature: Feature) -> bool:
        if feature in (Feature.FACTORY, Feature.FACTORY_BETA):
            return _current_user.get() == "pilot@example.com"
        return super().enabled(feature)


def _build_app(db_uri: str, tmp_path: Path, feature_flags: FeatureFlags) -> FastAPI:
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=feature_flags,
    )


async def _info_features(app: FastAPI) -> dict[str, bool]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/v1/info")
    assert response.status_code == 200
    return response.json()["features"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "factory", "beta"),
    [
        ("", False, False),
        ("factory_beta", False, False),
        ("factory", True, False),
        ("factory,factory_beta", True, True),
    ],
)
async def test_factory_gates_follow_the_deployment_flags(
    runtime_init: None, db_uri: str, tmp_path: Path, features: str, factory: bool, beta: bool
) -> None:
    app = _build_app(db_uri, tmp_path, resolve_feature_flags({"OMNIGENT_FEATURES": features}))

    assert app.state.factory_enabled_for("owner@example.com") is factory
    assert app.state.factory_beta_enabled_for("owner@example.com") is beta
    info = await _info_features(app)
    assert info["factory"] is factory
    assert info["factory_beta"] is beta


@pytest.mark.asyncio
async def test_factory_gates_are_evaluated_in_the_current_users_scope(
    runtime_init: None, db_uri: str, tmp_path: Path
) -> None:
    app = _build_app(db_uri, tmp_path, _AllowlistFlags())

    # Background work sets the project owner's scope before asking.
    for user, expected in (("pilot@example.com", True), ("other@example.com", False)):
        token = _current_user.set(user)
        try:
            assert app.state.factory_enabled_for(user) is expected
            assert app.state.factory_beta_enabled_for(user) is expected
            info = await _info_features(app)
        finally:
            _current_user.reset(token)
        assert info["factory"] is expected
        assert info["factory_beta"] is expected
    # Without a user scope, the gate stays closed.
    assert app.state.factory_enabled_for(None) is False
