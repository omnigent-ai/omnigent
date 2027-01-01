"""Project MCP disables are owner-only and hidden while no harness family is active."""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from omnigent.errors import OmnigentError
from omnigent.mcp_disabled_servers import ServerKey
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes.projects import create_projects_router
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from tests._helpers.statements import recorded_statements

OWNER = "owner@example.test"
OTHER = "other@example.test"


class _Auth:
    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("x-test-user")


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyProjectStore:
    return SqlAlchemyProjectStore(db_uri)


@pytest.fixture
def app(store: SqlAlchemyProjectStore) -> FastAPI:
    app = FastAPI()
    app.state.mcp_enabled = True
    app.include_router(
        create_projects_router(
            store,
            auth_provider=_Auth(),  # type: ignore[arg-type]
            mcp_disabled_servers=lambda: app.state.mcp_enabled,
            feature_flags=FeatureFlags(frozenset({Feature.MCP_DISABLED_SERVERS_CLAUDE})),
        ),
        prefix="/v1",
    )

    @app.exception_handler(OmnigentError)
    async def handle_error(request: Request, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    return app


def _client(app: FastAPI, user: str = OWNER) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        headers={"x-test-user": user},
    )


def _project(store: SqlAlchemyProjectStore) -> str:
    project_id = uuid.uuid4().hex
    store.create(project_id, "work", OWNER)
    return project_id


async def test_put_and_get_round_trip(app: FastAPI, store: SqlAlchemyProjectStore) -> None:
    project_id = _project(store)
    async with _client(app) as client:
        assert (await client.get(f"/v1/projects/{project_id}/mcp-disabled")).json() == {
            "object": "project.mcp_disabled",
            "project_id": project_id,
            "active_harnesses": ["claude"],
            "disabled": [],
        }
        for body in (
            {"harness": "claude", "server": "browser", "disabled": True},
            {"harness": "claude", "server": "files", "plugin": "figma", "disabled": True},
        ):
            response = await client.put(f"/v1/projects/{project_id}/mcp-disabled", json=body)
            assert response.status_code == 200, response.text
        response = await client.put(
            f"/v1/projects/{project_id}/mcp-disabled",
            json={"harness": "claude", "server": "browser", "disabled": False},
        )
        assert response.json()["disabled"] == [
            {"harness": "claude", "server": "files", "plugin": "figma"}
        ]


@pytest.mark.parametrize(
    "body",
    [
        {"harness": "claude", "server": "omnigent", "disabled": True},
        {"harness": "claude", "server": "bad\u0007name", "disabled": True},
    ],
)
async def test_rejects_names_no_harness_can_disable(
    app: FastAPI, store: SqlAlchemyProjectStore, body: dict[str, object]
) -> None:
    project_id = _project(store)
    async with _client(app) as client:
        response = await client.put(f"/v1/projects/{project_id}/mcp-disabled", json=body)
    assert response.status_code == 400
    assert store.get_mcp_disabled(project_id, user_id=OWNER) == []


async def test_other_users_cannot_read_or_write(
    app: FastAPI, store: SqlAlchemyProjectStore
) -> None:
    project_id = _project(store)
    store.set_mcp_disabled(
        project_id,
        user_id=OWNER,
        key=ServerKey("claude", "browser"),
        disabled=True,
    )
    async with _client(app, OTHER) as client:
        assert (await client.get(f"/v1/projects/{project_id}/mcp-disabled")).status_code == 404
        response = await client.put(
            f"/v1/projects/{project_id}/mcp-disabled",
            json={"harness": "claude", "server": "browser", "disabled": False},
        )
        assert response.status_code == 404
    assert len(store.get_mcp_disabled(project_id, user_id=OWNER) or []) == 1


async def test_hidden_and_reads_nothing_while_no_family_is_active(
    app: FastAPI, store: SqlAlchemyProjectStore
) -> None:
    project_id = _project(store)
    async with _client(app) as client:
        # Codex is not active even with the master gate on.
        response = await client.put(
            f"/v1/projects/{project_id}/mcp-disabled",
            json={"harness": "codex", "server": "tickets", "disabled": True},
        )
        assert response.status_code == 404

        app.state.mcp_enabled = False
        with recorded_statements(engines=[store._engine]) as statements:
            get = await client.get(f"/v1/projects/{project_id}/mcp-disabled")
            put = await client.put(
                f"/v1/projects/{project_id}/mcp-disabled",
                json={"harness": "claude", "server": "browser", "disabled": True},
            )
        assert (get.status_code, put.status_code) == (404, 404)
        assert statements == []

        # The gate is read per request, so turning it back on needs no restart.
        app.state.mcp_enabled = True
        assert (await client.get(f"/v1/projects/{project_id}/mcp-disabled")).status_code == 200
