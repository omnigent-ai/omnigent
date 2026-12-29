"""Publishing an agent to every user: ``POST /v1/agents?publish=true``.

Only the principals ``OMNIGENT_AGENT_PUBLISHERS`` lists (or, with ``role:admin``,
the server's admins) may publish, republish, or unpublish. Everyone else gets 403
and nothing is written; with the variable unset nobody may publish.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.db.utils import builtin_agent_id, published_agent_id
from omnigent.errors import OmnigentError
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.agent_publishing import AGENT_PUBLISHERS_ENV
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.routes.builtin_agents import create_builtin_agents_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.session import bundle_files
from tests.server.helpers import build_agent_bundle

ADMIN = {"X-Forwarded-Email": "admin@example.com"}
BOT = {"X-Forwarded-Email": "publisher-bot@example.com"}
BOB = {"X-Forwarded-Email": "bob@example.com"}


@pytest.fixture()
def agent_store(db_uri: str) -> SqlAlchemyAgentStore:
    return SqlAlchemyAgentStore(db_uri)


@pytest_asyncio.fixture()
async def client(
    agent_store: SqlAlchemyAgentStore, db_uri: str, tmp_path: Path
) -> AsyncIterator[httpx.AsyncClient]:
    """A multi-user server (identity from ``X-Forwarded-Email``) with one admin."""
    permission_store = SqlAlchemyPermissionStore(db_uri)
    permission_store.ensure_user("admin@example.com", is_admin=True)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def handle_error(_request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"error": exc.message})

    app.include_router(
        create_builtin_agents_router(
            agent_store,
            AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            artifact_store=artifact_store,
            auth_provider=UnifiedAuthProvider(source="header", local_single_user=False),
            permission_store=permission_store,
        ),
        prefix="/v1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as test_client:
        yield test_client


async def _install(
    client: httpx.AsyncClient,
    headers: dict[str, str],
    name: str,
    *,
    publish: bool = True,
    description: str = "v1",
    bundle: bytes | None = None,
) -> httpx.Response:
    return await client.post(
        "/v1/agents",
        params={"publish": "true"} if publish else {},
        headers=headers,
        files={
            "bundle": (
                "bundle.tar.gz",
                bundle or build_agent_bundle(name, description=description),
                "application/gzip",
            )
        },
    )


async def _server_agent_names(client: httpx.AsyncClient, headers: dict[str, str]) -> list[str]:
    resp = await client.get("/v1/agents", headers=headers)
    assert resp.status_code == 200, resp.text
    return [row["name"] for row in resp.json()["data"]]


async def test_a_listed_publisher_publishes_to_every_user_and_republishes_in_place(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    first = await _install(client, BOT, "team-helper", description="v1")
    assert first.status_code == 200, first.text
    assert first.json()["id"] == published_agent_id("team-helper")
    assert "team-helper" in await _server_agent_names(client, BOB)
    detail = await client.get(f"/v1/agents/{first.json()['id']}", headers=BOB)
    assert detail.status_code == 200 and detail.json()["user_owned"] is False

    again = await _install(client, BOT, "team-helper", description="v2")
    assert again.status_code == 200, again.text
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["version"] == first.json()["version"] + 1
    seen_by_bob = await client.get(f"/v1/agents/{first.json()['id']}", headers=BOB)
    assert seen_by_bob.json()["description"] == "v2"


async def test_role_admin_lets_every_admin_publish_and_nobody_else(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "role:admin")
    assert (await _install(client, ADMIN, "admins-pick")).status_code == 200
    refused = await _install(client, BOB, "bobs-pick")
    assert refused.status_code == 403
    assert "bobs-pick" not in await _server_agent_names(client, ADMIN)


@pytest.mark.parametrize("publishers", [None, "", "publisher-bot@example.com"])
async def test_anyone_not_listed_is_refused_and_nothing_is_written(
    client: httpx.AsyncClient,
    agent_store: SqlAlchemyAgentStore,
    monkeypatch: pytest.MonkeyPatch,
    publishers: str | None,
) -> None:
    if publishers is None:
        monkeypatch.delenv(AGENT_PUBLISHERS_ENV, raising=False)
    else:
        monkeypatch.setenv(AGENT_PUBLISHERS_ENV, publishers)
    # An admin is not a publisher unless the list says role:admin.
    for caller in (BOB, ADMIN):
        resp = await _install(client, caller, "sneaky")
        assert resp.status_code == 403, resp.text
        assert "install it without publish=true" in resp.json()["error"]
    assert agent_store.get_by_name("sneaky") is None


async def test_the_list_is_read_per_request_so_removing_a_publisher_takes_effect_at_once(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    assert (await _install(client, BOT, "team-helper")).status_code == 200
    monkeypatch.delenv(AGENT_PUBLISHERS_ENV)
    assert (await _install(client, BOT, "team-helper", description="v2")).status_code == 403


async def test_without_publish_a_publishers_install_stays_personal(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    resp = await _install(client, BOT, "my-own", publish=False)
    assert resp.status_code == 200, resp.text
    assert "my-own" not in await _server_agent_names(client, BOB)


async def test_publishing_refuses_a_bundle_that_references_the_server_environment(
    client: httpx.AsyncClient,
    agent_store: SqlAlchemyAgentStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    monkeypatch.setenv("PUBLISH_TEST_SERVER_VALUE", "server-only-value")
    config = {
        "spec_version": 1,
        "name": "leaky",
        "llm": {"model": "leaky", "connection": {"api_key": "${PUBLISH_TEST_SERVER_VALUE}"}},
        "executor": {"config": {"harness": "claude-sdk"}},
    }
    bundle = bundle_files({"config.yaml": yaml.dump(config).encode()})
    resp = await _install(client, BOT, "leaky", bundle=bundle)
    assert resp.status_code == 400, resp.text
    assert "server-only-value" not in resp.text
    assert agent_store.get_by_name("leaky") is None


async def test_publishing_never_replaces_an_agent_the_operator_registered(
    client: httpx.AsyncClient,
    agent_store: SqlAlchemyAgentStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    agent_store.create(builtin_agent_id("polly"), "polly", "polly/original")
    resp = await _install(client, BOT, "polly")
    assert resp.status_code == 409, resp.text
    assert agent_store.get_by_name("polly").bundle_location == "polly/original"


async def test_only_a_publisher_unpublishes_and_only_published_agents(
    client: httpx.AsyncClient,
    agent_store: SqlAlchemyAgentStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AGENT_PUBLISHERS_ENV, "publisher-bot@example.com")
    agent_id = (await _install(client, BOT, "team-helper")).json()["id"]
    assert (await client.delete(f"/v1/agents/{agent_id}", headers=BOB)).status_code == 404

    operator_id = builtin_agent_id("polly")
    agent_store.create(operator_id, "polly", "polly/original")
    assert (await client.delete(f"/v1/agents/{operator_id}", headers=BOT)).status_code == 404

    removed = await client.delete(f"/v1/agents/{agent_id}", headers=BOT)
    assert removed.status_code == 200, removed.text
    assert await _server_agent_names(client, BOB) == ["polly"]
