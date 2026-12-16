"""Verify ``spec_resolver`` retries transient 502/503/504 and transport failures."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from omnigent.runner import _entry as runner_entry


@pytest.mark.asyncio
async def test_spec_resolver_retries_transient_503_and_transport_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient ``ConnectError`` and HTTP 503 retry instead of raising ``AgentSpecFetchError``."""
    monkeypatch.setattr(runner_entry, "_SPEC_FETCH_RETRY_DELAYS_S", (0.0, 0.0))

    attempts = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("transient reset", request=request)
        if attempts == 2:
            return httpx.Response(503, text="restarting")
        return httpx.Response(
            200,
            headers={"X-Agent-Bundle-Redacted": "false"},
            json={"spec_version": 1},
        )

    class _FakeCache:
        async def resolve(self, resp: httpx.Response, agent_id: str) -> str:
            assert resp.status_code == 200
            return f"resolved:{agent_id}"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server",
    ) as client:
        result = await runner_entry._resolve_agent_spec_from_server(
            client,
            _FakeCache(),  # type: ignore[arg-type]
            "ag_1",
            session_id="sess_1",
        )

    assert attempts == 3
    assert result == "resolved:ag_1"


@pytest.mark.asyncio
async def test_spec_resolver_retries_transient_http_499(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Transient HTTP 499 (proxy cancelled request) retries instead of raising RuntimeError."""
    monkeypatch.setattr(runner_entry, "_SPEC_FETCH_RETRY_DELAYS_S", (0.0, 0.0))
    attempts = 0

    async def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(499, text="cancelled")
        return httpx.Response(
            200,
            headers={"X-Agent-Bundle-Redacted": "false"},
            json={"spec_version": 1},
        )

    class _FakeCache:
        async def resolve(self, resp: httpx.Response, agent_id: str) -> str:
            return f"resolved:{agent_id}:{resp.status_code}"

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler),
        base_url="http://server",
    ) as client:
        result = await runner_entry._resolve_agent_spec_from_server(
            client,
            _FakeCache(),  # type: ignore[arg-type]
            "ag_499",
            session_id="sess_499",
        )

    assert attempts == 2
    assert result == "resolved:ag_499:200"
