"""Peer delivery across a live HTTP boundary when an accepted write loses its acknowledgement."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.session_message import execute_message_tool
from tests._helpers.live_server import reserve_port
from tests._helpers.server_runner import server_runner
from tests.e2e.test_session_message_keeps_server_responsive_e2e import _openai_agents_session


@pytest.fixture
def peers(
    tmp_path: Path, isolated_mock_llm_server_url: str
) -> Iterator[tuple[httpx.Client, str, str]]:
    token = secrets.token_urlsafe()
    with server_runner(tmp_path, binding_token=token) as stack:
        stack.start_runner()
        with httpx.Client(base_url=stack.base_url, trust_env=False) as client:

            def create(label: str) -> str:
                return _openai_agents_session(
                    client,
                    runner_id=stack.runner_id,
                    mock_url=isolated_mock_llm_server_url,
                    model=label,
                )

            source, target = create("sender"), create("receiver")
            client.headers[RUNNER_TUNNEL_TOKEN_HEADER] = token
            yield client, source, target


def _only_user_message(client: httpx.Client, target: str) -> dict:
    history = client.get(f"/v1/sessions/{target}/items")
    history.raise_for_status()
    (message,) = [
        item
        for item in history.json()["data"]
        if item["type"] == "message" and item["role"] == "user"
    ]
    return message


def test_peer_envelope_and_hop_guard(peers: tuple[httpx.Client, str, str]) -> None:
    client, source, target = peers
    info = client.get("/v1/info")
    info.raise_for_status()
    assert info.json()["peer_message_idempotency"] is True
    path = f"/v1/sessions/{target}/events"
    headers = {ORCHESTRATION_SOURCE_HEADER: source}
    data = {
        "message": "Work",
        "idempotency_key": "send",
        "correlation_id": "job",
        "reply_to": source,
        "hop_count": 1,
    }
    for duplicate in (False, True):
        response = client.post(
            path, headers=headers, json={"type": "session_message", "data": data}
        )
        assert response.status_code == 202, response.text
        assert response.json()["queued"] is True
        assert response.json().get("deduplicated", False) is duplicate
    invalid = client.post(
        path,
        headers=headers,
        json={
            "type": "session_message",
            "data": {**data, "idempotency_key": "invalid", "hop_count": 9},
        },
    )
    assert invalid.status_code == 400, invalid.text
    assert invalid.json()["error"]["code"] == "invalid_input"
    message = _only_user_message(client, target)
    assert (
        message["content"][0]["text"]
        == f'[Message from session {source} correlation_id="job" reply_to="{source}"]\nWork'
    )
    assert message["peer_message"] == {
        "source_session_id": source,
        "correlation_id": "job",
        "reply_to": source,
        "hop_count": 1,
    }


@pytest.mark.parametrize("advertised", [True, False], ids=["capable", "legacy"])
async def test_lost_peer_acknowledgement(
    peers: tuple[httpx.Client, str, str], advertised: bool
) -> None:
    client, source, target = peers
    path = f"/v1/sessions/{target}/events"
    calls = []
    keys = []
    acknowledgements = []
    async with httpx.AsyncClient(base_url=client.base_url, trust_env=False) as upstream:

        async def forward(request: Request) -> Response:
            calls.append((request.method, request.url.path))
            response = await upstream.request(
                request.method,
                request.url.path,
                headers=request.headers,
                content=await request.body(),
            )
            body = response.json()
            if request.method == "GET" and not advertised:
                body.pop("peer_message_idempotency")
            if request.method == "POST":
                keys.append((await request.json())["data"]["idempotency_key"])
                acknowledgements.append((response.status_code, body))
                if len(keys) == 1 and response.status_code == 202:
                    return Response(status_code=503)
            return JSONResponse(body, status_code=response.status_code)

        app = Starlette(
            routes=[Route(path, forward, methods=["POST"]), Route("/v1/info", forward)]
        )
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning"))
        with reserve_port() as listener:
            listener.listen()
            port = listener.getsockname()[1]
            task = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{port}",
                    headers={
                        RUNNER_TUNNEL_TOKEN_HEADER: client.headers[RUNNER_TUNNEL_TOKEN_HEADER]
                    },
                    trust_env=False,
                ) as runner:
                    result = json.loads(
                        await execute_message_tool(
                            {"session_id": target, "message": "Work"}, runner, source
                        )
                    )
            finally:
                server.should_exit = True
                await task
    post = ("POST", path)
    assert calls == [post, ("GET", "/v1/info")] + ([post] if advertised else [])
    assert keys[0] and len(set(keys)) == 1
    status, first = acknowledgements[0]
    assert status == 202 and first["queued"] is True and not first.get("deduplicated")
    if advertised:
        assert acknowledgements[1] == (202, result)
        assert result["queued"] is True and result["deduplicated"] is True
    else:
        assert result["delivery"] == "unconfirmed"
    assert (
        _only_user_message(client, target)["content"][0]["text"]
        == f"[Message from session {source}]\nWork"
    )
