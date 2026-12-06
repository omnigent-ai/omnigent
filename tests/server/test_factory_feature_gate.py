"""The Factory release gate: the per-owner helper and ``GET /v1/info`` exposure."""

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
        if feature is Feature.FACTORY:
            return _current_user.get() == "pilot@example.com"
        return super().enabled(feature)

    def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
        if feature is Feature.FACTORY:
            return user_id == "pilot@example.com"
        return feature in self.enabled_features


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
