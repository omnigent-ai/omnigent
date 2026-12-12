"""The runner's space calls carry the space's routing key and retry one wrong-replica refusal."""

from __future__ import annotations

import httpx
import pytest

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.runner.space_tools import _Server, _ToolError

SPACE = "a" * 32
KEY = "b" * 32
OTHER_KEY = "c" * 32


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        base_url="http://test",
        headers={OMNIGENT_SLICE_KEY_HEADER: "host-level-key"},
    )


async def test_a_learned_routing_key_is_sent_with_later_calls_for_that_space() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        return httpx.Response(
            200, json={"id": SPACE, "routing_key": KEY, "published_revision": None}
        )

    async with _client(handler) as client:
        server = _Server(client, "conversation")
        await server.call("GET", f"/{SPACE}")
        await server.call("GET", f"/{SPACE}/describe")

    # The first call predates the learned key, so it keeps the host-level key.
    assert seen == ["host-level-key", KEY]


async def test_a_space_without_a_learned_key_keeps_the_client_key() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        return httpx.Response(200, json={"items": []})

    async with _client(handler) as client:
        await _Server(client, "conversation").call("GET", "")

    assert seen == ["host-level-key"]


async def test_a_wrong_replica_refusal_is_retried_once_with_the_key_it_names() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        if request.headers.get(OMNIGENT_SLICE_KEY_HEADER) == KEY:
            return httpx.Response(200, json={"result": {"items": []}, "routing_key": KEY})
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "wrong_replica",
                    "message": "moved",
                    "details": {"routing_key": KEY},
                }
            },
        )

    async with _client(handler) as client:
        answer = await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert answer["result"] == {"items": []}
    assert seen == ["host-level-key", KEY]


async def test_a_second_wrong_replica_refusal_is_not_retried_again() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            400,
            json={
                "error": {
                    "code": "wrong_replica",
                    "message": "moved",
                    "details": {"routing_key": OTHER_KEY},
                }
            },
        )

    async with _client(handler) as client:
        with pytest.raises(_ToolError):
            await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert attempts == 2


async def test_other_errors_are_not_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(403, json={"error": {"code": "PERMISSION_DENIED", "message": "no"}})

    async with _client(handler) as client:
        with pytest.raises(_ToolError):
            await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert attempts == 1
