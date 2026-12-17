"""A refreshed OAuth credential is stored even when the request that asked for it is cancelled.

A provider can rotate the refresh token on every refresh, so a refresh whose
result is dropped can leave the stored credential unusable. Requests are
cancelled when their client disconnects (an abandoned session read here, any
request in an embedding that cancels on disconnect), so the refresh and its
persist must finish together once the provider has been asked.

Each case uses the real connection store and the real OAuth client; only the
provider's token endpoint is faked, at the HTTP boundary.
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
from omnigent.connections.github import GithubConnectionStore
from omnigent.db.utils import now_epoch
from omnigent.server.databricks_app import DatabricksConfig, DatabricksTokenSet
from omnigent.server.databricks_app_client import DatabricksAppClient
from omnigent.server.databricks_identity import resolve_databricks_token
from omnigent.server.github_app import GitHubTokenSet
from omnigent.server.github_app_client import GitHubAppClient
from omnigent.server.github_identity import resolve_access_token
from tests._helpers.polling import poll_until_async
from tests.server.github_app_fixtures import make_config

_WS = "https://workspace.example.test"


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
    """A provider's OAuth token endpoint, answering a refresh once released."""

    def __init__(self, access_token: str, refresh_token: str) -> None:
        self.asked = asyncio.Event()
        self.release = asyncio.Event()
        self._payload = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": 3600,
            "scope": "all-apis",
            "token_type": "bearer",
        }

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        self.asked.set()
        await self.release.wait()
        return httpx.Response(200, json=self._payload)


def _databricks(
    db_uri: str,
) -> tuple[DatabricksConnectionStore, _TokenEndpoint, DatabricksAppClient]:
    store = DatabricksConnectionStore(db_uri, _MemoryCipher())
    store.upsert(
        "alice",
        workspace_host=_WS,
        databricks_user="alice",
        databricks_user_id="1",
        tokens=DatabricksTokenSet("stale", "original", now_epoch() + 30, None, "all-apis"),
    )
    endpoint = _TokenEndpoint("fresh", "rotated")
    config = DatabricksConfig(
        client_id="client",
        client_secret=uuid.uuid4().hex,
        redirect_uri=f"{_WS}/callback",
        scopes="all-apis",
    )
    return store, endpoint, DatabricksAppClient(config, transport=httpx.MockTransport(endpoint))


def _stored_databricks(store: DatabricksConnectionStore) -> tuple[str | None, str | None]:
    connection = store.get("alice", with_tokens=True)
    assert connection is not None
    return connection.access_token, connection.refresh_token


async def test_databricks_refresh_is_stored_when_cancelled_during_the_provider_call(
    db_uri: str,
) -> None:
    store, endpoint, client = _databricks(db_uri)

    request = asyncio.create_task(resolve_databricks_token("alice", store=store, client=client))
    await endpoint.asked.wait()
    request.cancel()
    endpoint.release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    assert _stored_databricks(store) == ("fresh", "rotated")


async def test_databricks_refresh_is_stored_when_cancelled_with_its_persist_queued(
    db_uri: str,
) -> None:
    store, endpoint, client = _databricks(db_uri)
    # One worker, held busy, so the persist waits in the executor queue.
    pool = ThreadPoolExecutor(max_workers=1)
    blocking, busy = threading.Event(), threading.Event()

    def hold_the_worker() -> None:
        blocking.set()
        busy.wait(5)

    asyncio.get_running_loop().set_default_executor(pool)
    try:
        request = asyncio.create_task(
            resolve_databricks_token("alice", store=store, client=client)
        )
        # The connection read has finished once the provider is asked. Hold the
        # worker, then let the provider answer so the persist queues behind it.
        await endpoint.asked.wait()
        pool.submit(hold_the_worker)
        await poll_until_async(blocking.is_set, timeout_s=5)
        endpoint.release.set()
        await poll_until_async(lambda: pool._work_queue.qsize() >= 1, timeout_s=5)
        request.cancel()
        busy.set()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert _stored_databricks(store) == ("fresh", "rotated")
    finally:
        busy.set()
        pool.shutdown(wait=True)


async def test_github_refresh_is_stored_when_cancelled_during_the_provider_call(
    db_uri: str,
) -> None:
    store = GithubConnectionStore(db_uri, _MemoryCipher())
    store.upsert(
        "alice",
        github_login="octocat",
        github_user_id=42,
        tokens=GitHubTokenSet("ghu_stale", "ghr_original", now_epoch() + 30, None, "repo"),
    )
    endpoint = _TokenEndpoint("ghu_fresh", "ghr_rotated")
    client = GitHubAppClient(make_config(), transport=httpx.MockTransport(endpoint))

    request = asyncio.create_task(resolve_access_token("alice", store=store, client=client))
    await endpoint.asked.wait()
    request.cancel()
    endpoint.release.set()
    with pytest.raises(asyncio.CancelledError):
        await request

    connection = store.get("alice", with_tokens=True)
    assert connection is not None
    assert (connection.access_token, connection.refresh_token) == ("ghu_fresh", "ghr_rotated")
