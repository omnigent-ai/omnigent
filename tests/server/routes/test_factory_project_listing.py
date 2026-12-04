"""The project listing includes shared projects only when Factory is available."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from omnigent.factory.project_settings import SqlAlchemyFactorySettingsStore
from omnigent.factory.share_provider import SqlProjectShareProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from tests._helpers.statements import recorded_statements
from tests.server.helpers import seed_native_agents
from tests.server.test_factory_lifecycle import FACTORY_TABLES
from tests.server.test_project_access_provider import _PROVIDER_METHODS, ALICE, _build_app

AS_ALICE = {"X-Forwarded-Email": ALICE}
GATED_TABLES = (*FACTORY_TABLES, "beta_factory_", "factory_seen")


class _RecordingShares(SqlProjectShareProvider):
    """The SQL share provider, recording each call with its arguments."""

    def __init__(self, storage_location: str) -> None:
        super().__init__(storage_location)
        self.calls: list[tuple[str, tuple[Any, ...]]] = []


def _recording(name: str) -> Callable[..., Any]:
    inner = getattr(SqlProjectShareProvider, name)

    def method(self: _RecordingShares, *args: Any, **kwargs: Any) -> Any:
        self.calls.append((name, args))
        return inner(self, *args, **kwargs)

    return method


for _name in _PROVIDER_METHODS:
    setattr(_RecordingShares, _name, _recording(_name))


def _app(
    db_uri: str, tmp_path: Path, features: str | FeatureFlags
) -> tuple[FastAPI, _RecordingShares]:
    provider = _RecordingShares(db_uri)
    app = _build_app(db_uri, tmp_path, provider, features)
    seed_native_agents(db_uri, tmp_path)
    return app, provider


@pytest_asyncio.fixture
async def server(runtime_init: None, db_uri: str, tmp_path: Path) -> AsyncIterator[Any]:
    opened: list[tuple[FastAPI, httpx.AsyncClient]] = []

    async def make(features: str) -> tuple[httpx.AsyncClient, _RecordingShares, FastAPI]:
        app, provider = _app(db_uri, tmp_path, features)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        opened.append((app, client))
        return client, provider, app

    yield make
    for app, client in opened:
        await client.aclose()
        app.state.factory.close()


async def _project(client: httpx.AsyncClient, db_uri: str, *, opted_in: bool = True) -> str:
    name = f"Board {uuid.uuid4().hex[:8]}"
    created = await client.post("/v1/projects", json={"name": name}, headers=AS_ALICE)
    assert created.status_code == 200, created.text
    project_id = created.json()["id"]
    if opted_in:
        SqlAlchemyFactorySettingsStore(db_uri).update(
            project_id, actor_user_id=ALICE, changes={"enabled": True}
        )
    return project_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "caller_enabled"),
    [
        pytest.param(
            "",
            False,
        ),
        ("factory", False),
        ("factory", True),
    ],
    ids=["deployment-off", "deployment-on-caller-off", "deployment-on-caller-on"],
)
async def test_project_listing_adds_shared_projects_only_for_factory(
    server: Any, db_uri: str, features: str, caller_enabled: bool
) -> None:
    class CallerFlags(FeatureFlags):
        def enabled_for(self, feature: Feature, user_id: str | None) -> bool:
            return caller_enabled if feature is Feature.FACTORY else False

        def may_be_enabled(self, feature: Feature) -> bool:
            return bool(features) if feature is Feature.FACTORY else False

    client, provider, app = await server(features)
    app.state.feature_flags = CallerFlags()
    assert app.state.factory.enabled_for(ALICE) is caller_enabled
    assert app.state.factory.may_be_enabled() is bool(features)
    project_id = await _project(client, db_uri)
    owned = (await client.get(f"/v1/projects/{project_id}", headers=AS_ALICE)).json()
    provider.calls.clear()
    with recorded_statements(db_uri) as statements:
        response = await client.get("/v1/projects", headers=AS_ALICE)
    assert response.status_code == 200, response.text
    expected = {"object": "list", "data": [owned]}
    if features:
        expected["shared_projects"] = []
    else:
        assert provider.calls == []
        assert not any(table in sql for sql in statements for table in GATED_TABLES)
    assert response.json() == expected
    schema = app.openapi()["components"]["schemas"]["ProjectList"]
    assert "shared_projects" in schema["properties"]
    assert "shared_projects" not in schema.get("required", [])
