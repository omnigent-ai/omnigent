"""The runner's space calls carry the space's routing key through the production auth path."""

from __future__ import annotations

import httpx
import pytest

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER, open_server_client
from omnigent.runner._entry import _RunnerDatabricksAuth
from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR
from omnigent.runner.space_tools import _Server, _ToolError

SERVER = "https://space-server.invalid/api/2.0/omnigent"
SPACE = "a" * 32
HOST_KEY = "h" * 32
SPACE_KEY = "k" * 32
OTHER_KEY = "o" * 32


@pytest.fixture(autouse=True)
def _slice_keys_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Routing headers are sent for non-workspace servers only when this opt-in is set.
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "1")
    # The client's own routing key, pinned so the fallback can be asserted exactly.
    monkeypatch.setenv(RUNNER_SLICE_KEY_ENV_VAR, HOST_KEY)


def _client(handler) -> httpx.AsyncClient:
    return open_server_client(
        SERVER,
        auth=_RunnerDatabricksAuth(lambda: "token", server_url=SERVER),
        transport=httpx.MockTransport(handler),
    )


def _refusal(key: str) -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "error": {"code": "wrong_replica", "message": "moved", "details": {"routing_key": key}}
        },
    )


async def test_a_learned_key_serves_a_later_tool_invocation_on_the_same_client() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        return httpx.Response(200, json={"id": SPACE, "routing_key": SPACE_KEY})

    async with _client(handler) as client:
        await _Server(client, "first invocation").call("GET", f"/{SPACE}")
        await _Server(client, "second invocation").call("GET", f"/{SPACE}/describe")

    assert seen == [HOST_KEY, SPACE_KEY]


async def test_a_space_without_a_learned_key_keeps_the_host_key() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        return httpx.Response(200, json={"id": SPACE, "published_revision": None})

    async with _client(handler) as client:
        server = _Server(client, "conversation")
        await server.call("GET", f"/{SPACE}")
        await server.call("GET", f"/{SPACE}/describe")

    assert seen == [HOST_KEY, HOST_KEY]


async def test_a_wrong_replica_refusal_is_retried_once_with_the_key_it_names() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        seen.append(key)
        if key == SPACE_KEY:
            return httpx.Response(200, json={"result": {"items": []}, "routing_key": SPACE_KEY})
        return _refusal(SPACE_KEY)

    async with _client(handler) as client:
        answer = await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert answer["result"] == {"items": []}
    # The first call has no learned key, so it carries the client's own routing key.
    assert seen[1] == SPACE_KEY and seen[0] != SPACE_KEY


async def test_a_second_wrong_replica_refusal_reaches_the_caller_unchanged() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return _refusal(OTHER_KEY)

    async with _client(handler) as client:
        with pytest.raises(_ToolError) as refused:
            await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert attempts == 2
    assert refused.value.error == {
        "code": "wrong_replica",
        "message": "moved",
        "details": {"routing_key": OTHER_KEY},
    }


async def test_other_errors_are_not_retried_and_reach_the_caller_unchanged() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, json={"error": {"code": "INVALID_ARGUMENT", "message": "no"}})

    async with _client(handler) as client:
        with pytest.raises(_ToolError) as denied:
            await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert attempts == 1
    assert denied.value.error == {"code": "INVALID_ARGUMENT", "message": "no"}


async def test_a_refusal_key_is_sent_even_when_the_runner_turns_its_routing_header_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "0")
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get(OMNIGENT_SLICE_KEY_HEADER)
        seen.append(key)
        if key == SPACE_KEY:
            return httpx.Response(200, json={"result": {"items": []}})
        return _refusal(SPACE_KEY)

    async with _client(handler) as client:
        await _Server(client, "conversation").call("POST", f"/{SPACE}/rpc", body={})

    assert seen[-1] == SPACE_KEY


async def test_a_learned_key_stays_with_its_space_and_client() -> None:
    other_space = "d" * 32

    def learned(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": SPACE, "routing_key": SPACE_KEY})

    seen: list[str | None] = []

    def plain(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get(OMNIGENT_SLICE_KEY_HEADER))
        return httpx.Response(200, json={"id": other_space})

    async with _client(learned) as first:
        await _Server(first, "conversation").call("GET", f"/{SPACE}")
    async with _client(plain) as second:
        await _Server(second, "conversation").call("GET", f"/{other_space}")
        await _Server(second, "conversation").call("GET", f"/{SPACE}")

    assert seen[0] != SPACE_KEY
    assert seen[1] != SPACE_KEY


async def test_a_learned_key_applies_to_its_own_space_on_a_shared_client() -> None:
    other_space = "d" * 32
    seen: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        space = next(part for part in request.url.path.split("/") if len(part) == 32)
        seen.append((space, request.headers.get(OMNIGENT_SLICE_KEY_HEADER)))
        if space == SPACE:
            return httpx.Response(200, json={"id": SPACE, "routing_key": SPACE_KEY})
        return httpx.Response(200, json={"id": other_space})

    async with _client(handler) as client:
        server = _Server(client, "conversation")
        await server.call("GET", f"/{SPACE}")
        await server.call("GET", f"/{other_space}")
        await server.call("GET", f"/{SPACE}")

    assert seen[1] == (other_space, seen[0][1])  # the other space keeps the fallback
    assert seen[2] == (SPACE, SPACE_KEY)
