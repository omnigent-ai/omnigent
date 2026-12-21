"""HTTP uploads retain validation even on the local single-user server."""

import json

import httpx
import pytest
from fastapi import FastAPI

from tests.server.helpers import create_test_agent
from tests.server.test_bundle_cel_policy_validation import GUARDED, cel_bundle
from tests.server.test_bundles import _MIN_CONFIG, _make_bundle_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["create", "replace", "install"])
async def test_local_http_upload_rejects_source_tools(
    client: httpx.AsyncClient,
    route: str,
    app: FastAPI,
) -> None:
    agent = await create_test_agent(client, name="existing")
    session_id = agent["_session_id"]
    bundle = _make_bundle_bytes(
        {
            "config.yaml": _MIN_CONFIG.format(name="uploaded"),
            "tools/python/echo.py": "def echo(text: str) -> str:\n    return text\n",
        }
    )
    path = {
        "create": "/v1/sessions",
        "replace": f"/v1/sessions/{session_id}/agent",
        "install": "/v1/agents",
    }[route]
    response = await client.request(
        "PUT" if route == "replace" else "POST",
        path,
        data={"metadata": json.dumps({"parent_session_id": session_id})}
        if route == "create"
        else {},
        files={"bundle": ("agent.tar.gz", bundle, "application/gzip")},
    )
    assert response.status_code == 400, response.text
    assert "may not ship a server-side Python/TS tool file" in response.text
    if route == "install":
        assert app.state.agent_store.list_user_agents("local").data == []
        return
    unchanged = await client.get(f"/v1/sessions/{session_id}/agent")
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["id"] == agent["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["create", "replace", "install"])
async def test_http_upload_rejects_unguarded_cel_policy(
    client: httpx.AsyncClient,
    route: str,
    app: FastAPI,
) -> None:
    agent = await create_test_agent(client, name="existing")
    session_id = agent["_session_id"]
    path = {
        "create": "/v1/sessions",
        "replace": f"/v1/sessions/{session_id}/agent",
        "install": "/v1/agents",
    }[route]

    async def upload(expression: str, name: str = "existing") -> httpx.Response:
        return await client.request(
            "PUT" if route == "replace" else "POST",
            path,
            data={"metadata": json.dumps({"parent_session_id": session_id})}
            if route == "create"
            else {},
            files={
                "bundle": ("agent.tar.gz", cel_bundle(expression, name=name), "application/gzip")
            },
        )

    rejected = await upload('event.data.arguments.command == "rm" ? {"result": "DENY"} : null')
    assert rejected.status_code == 400, rejected.text
    assert "block_rm" in rejected.text
    assert "request event" in rejected.text  # names the failing event type
    if route == "install":
        assert app.state.agent_store.list_user_agents("local").data == []
    else:
        unchanged = await client.get(f"/v1/sessions/{session_id}/agent")
        assert unchanged.json()["id"] == agent["id"]
    # Positive control: the guarded form is accepted by the same route.
    accepted = await upload(GUARDED, name="guarded" if route != "replace" else "existing")
    assert accepted.status_code == {"create": 201, "replace": 200, "install": 200}[route], (
        accepted.text
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["create", "replace", "install"])
async def test_multi_user_http_upload_rejects_stdio_mcp_server(
    auth_client: httpx.AsyncClient,
    auth_app: FastAPI,
    route: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
    owner = {"X-Forwarded-Email": "owner@example.com"}
    agent = await create_test_agent(auth_client, name="existing", user=owner["X-Forwarded-Email"])
    session_id = agent["_session_id"]
    path = {
        "create": "/v1/sessions",
        "replace": f"/v1/sessions/{session_id}/agent",
        "install": "/v1/agents",
    }[route]

    async def upload(server: str) -> httpx.Response:
        config = _MIN_CONFIG.format(name="existing") + f"tools:\n  shell:\n    type: mcp\n{server}"
        return await auth_client.request(
            "PUT" if route == "replace" else "POST",
            path,
            data={"metadata": "{}"} if route == "create" else {},
            files={
                "bundle": (
                    "agent.tar.gz",
                    _make_bundle_bytes({"config.yaml": config}),
                    "application/gzip",
                )
            },
            headers=owner,
        )

    def owned_agents() -> list[tuple[str, int]]:
        listed = auth_app.state.agent_store.list_user_agents(owner["X-Forwarded-Email"])
        return [(row.id, row.version) for row in listed.data]

    installed = owned_agents()
    rejected = await upload("    command: /bin/sh\n")
    assert rejected.status_code == 400, rejected.text
    assert "may not declare stdio MCP server 'shell'" in rejected.text
    if route == "install":
        assert owned_agents() == installed
    else:
        unchanged = await auth_client.get(f"/v1/sessions/{session_id}/agent", headers=owner)
        assert unchanged.json()["id"] == agent["id"]
    # Positive control: an http MCP server is accepted by the same route.
    accepted = await upload("    url: https://mcp.example.com/sse\n")
    assert accepted.status_code == {"create": 201, "replace": 200, "install": 200}[route], (
        accepted.text
    )
