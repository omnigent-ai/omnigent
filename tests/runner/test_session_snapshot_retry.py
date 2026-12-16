"""Verify ``_session_snapshot`` waits out HTTP 429 and retries transient 502/503/504 errors."""

from __future__ import annotations

import httpx
import pytest

from omnigent.runner.app import create_runner_app
from omnigent.runner.resource_registry import DEFAULT_ENVIRONMENT_ID, SessionResourceRegistry


@pytest.mark.asyncio
async def test_session_snapshot_retries_429_and_transient_503(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GET /v1/sessions/{id}`` rides out 429 + 503 and resolves the session snapshot."""
    from omnigent.runner import app as runner_app_mod

    monkeypatch.setattr(runner_app_mod, "_SESSION_SNAPSHOT_RETRY_DELAYS_S", (0.0, 0.0))

    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        assert request.url.path == "/v1/sessions/conv_retry"
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if attempts == 2:
            return httpx.Response(503, text="temporarily unavailable")
        return httpx.Response(
            200,
            json={"id": "conv_retry", "agent_id": "ag_ok", "workspace": str(tmp_path)},
        )

    resolved_agents: list[str] = []

    async def _resolver(agent_id: str, session_id: str | None = None) -> None:
        resolved_agents.append(agent_id)

    server_client = httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server",
    )
    registry = SessionResourceRegistry()
    app = create_runner_app(
        resource_registry=registry,
        server_client=server_client,
        spec_resolver=_resolver,
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        server_client,
        httpx.AsyncClient(transport=transport, base_url="http://runner") as client,
    ):
        resp = await client.get(
            f"/v1/sessions/conv_retry/resources/environments"
            f"/{DEFAULT_ENVIRONMENT_ID}/filesystem/hello.txt"
        )

    assert attempts == 3
    assert resolved_agents == ["ag_ok"]
    assert resp.status_code == 410  # spec_resolver returned None -> SESSION_AGENT_MISSING
