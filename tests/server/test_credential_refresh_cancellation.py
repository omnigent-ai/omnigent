"""A refreshed OAuth credential is stored even when the request that asked for it is cancelled.

A provider can rotate the refresh token on every refresh, so a refresh whose
result is dropped can leave the stored credential unusable. Requests are
cancelled when their client disconnects (an abandoned session read here, any
request in an embedding that cancels on disconnect), so the refresh and its
persist must finish together once the provider has been asked.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from omnigent.connections.databricks import DatabricksConnectionStore
from omnigent.db.utils import now_epoch
from omnigent.server import github_identity
from omnigent.server.databricks_app import DatabricksConfig, DatabricksTokenSet
from omnigent.server.databricks_app_client import DatabricksAppClient
from omnigent.server.databricks_identity import resolve_databricks_token
from omnigent.server.github_app import GitHubTokenSet
from tests._helpers.polling import poll_until_async

_WS = "https://ws.cloud.databricks.com"
_CONFIG = DatabricksConfig(
    client_id="client", client_secret="secret", redirect_uri="https://srv/cb", scopes="all-apis"
)


class _MemoryCipher:
    def __init__(self) -> None:
        self.values: dict[str, tuple[str, dict[str, str]]] = {}

    def encrypt(self, plaintext: str, *, context: Mapping[str, str]) -> str:
        ciphertext = uuid.uuid4().hex
        self.values[ciphertext] = (plaintext, dict(context))
        return ciphertext

    def decrypt(self, ciphertext: str, *, context: Mapping[str, str]) -> str | None:
        plaintext, expected = self.values[ciphertext]
        return plaintext if expected == dict(context) else None


class _TokenEndpoint:
    """The workspace's OAuth token endpoint, answering a refresh when released."""

    def __init__(self) -> None:
        self.asked = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/oidc/v1/token")
        self.asked.set()
        await self.release.wait()
        return httpx.Response(
            200,
            json={
                "access_token": "fresh",
                "refresh_token": "rotated",
                "expires_in": 3600,
                "scope": "all-apis",
            },
        )


def _expiring_store(db_uri: str) -> DatabricksConnectionStore:
    store = DatabricksConnectionStore(db_uri, _MemoryCipher())
    store.upsert(
        "alice",
        workspace_host=_WS,
        databricks_user="alice",
        databricks_user_id="1",
        tokens=DatabricksTokenSet("stale", "original", now_epoch() + 30, None, "all-apis"),
    )
    return store


def _stored(store: DatabricksConnectionStore) -> tuple[str | None, str | None]:
    connection = store.get("alice", with_tokens=True)
    assert connection is not None
    return connection.access_token, connection.refresh_token


async def test_databricks_refresh_is_stored_when_cancelled_during_the_provider_call(
    db_uri: str,
) -> None:
    store = _expiring_store(db_uri)
    endpoint = _TokenEndpoint()
    client = DatabricksAppClient(_CONFIG, transport=httpx.MockTransport(endpoint))

    request = asyncio.create_task(resolve_databricks_token("alice", store=store, client=client))
    await endpoint.asked.wait()
    request.cancel()
    endpoint.release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert _stored(store) == ("fresh", "rotated")


async def test_databricks_refresh_is_stored_when_cancelled_with_its_persist_queued(
    db_uri: str,
) -> None:
    store = _expiring_store(db_uri)
    endpoint = _TokenEndpoint()
    client = DatabricksAppClient(_CONFIG, transport=httpx.MockTransport(endpoint))
    # One worker, held busy, so the persist waits in the executor queue.
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=1)
    busy = threading.Event()
    loop.set_default_executor(pool)
    try:
        request = asyncio.create_task(
            resolve_databricks_token("alice", store=store, client=client)
        )
        # The connection read has finished once the provider is asked: hold the
        # worker, then let the provider answer so the persist queues behind it.
        await endpoint.asked.wait()
        pool.submit(busy.wait, 5)
        endpoint.release.set()
        await poll_until_async(lambda: pool._work_queue.qsize() >= 1, timeout_s=5)
        request.cancel()
        busy.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert _stored(store) == ("fresh", "rotated")
    finally:
        busy.set()
        pool.shutdown(wait=True)


async def test_github_refresh_is_stored_when_cancelled_during_the_provider_call() -> None:
    asked, release = asyncio.Event(), asyncio.Event()
    stored: list[GitHubTokenSet] = []
    fresh = GitHubTokenSet("ghu_fresh", "ghr_rotated", now_epoch() + 28800, None, "repo")

    class _Client:
        async def refresh_token(self, refresh_token: str) -> GitHubTokenSet:
            asked.set()
            await release.wait()
            return fresh

    class _Store:
        def update_tokens(self, user_id: str, tokens: GitHubTokenSet) -> None:
            stored.append(tokens)

    request = asyncio.create_task(
        github_identity._try_refresh(
            "alice",
            "ghr_original",
            store=_Store(),  # type: ignore[arg-type]
            client=_Client(),  # type: ignore[arg-type]
        )
    )
    await asked.wait()
    request.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert stored == [fresh]
