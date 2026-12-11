"""Background sweep of stored MCP registry OAuth grants."""

from __future__ import annotations

import asyncio
import time
from builtins import ExceptionGroup
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.mcp_grant_sweep import McpGrantSweep
from omnigent.server.mcp_registry import (
    McpGrantRejectedError,
    McpRegistry,
    McpRegistryConfig,
    McpService,
)
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.credential_store.sqlalchemy_store import CredentialStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server.test_credential_store import _FakeCipher

_OAUTH = {
    "authorize_url": "https://auth.example.test/authorize",
    "token_url": "https://auth.example.test/token",
    "client_id": "demo",
}


def _service(service_id: str, **kwargs) -> McpService:
    return McpService.model_validate(
        {
            "id": service_id,
            "title": service_id,
            "url": "https://mcp.example.test/mcp",
            "tools": ["read_ticket"],
            **kwargs,
        }
    )


@pytest.fixture
def registry(db_uri, monkeypatch):
    monkeypatch.setenv("OMNIGENT_MCP_OAUTH_STATE_SECRET", "test-signing-key-32-characters-long")
    services = [
        _service("tracker", auth="oauth", oauth=_OAUTH),
        _service("restricted", auth="oauth", oauth=_OAUTH, allowed_users=["alice"]),
        _service("tokens", auth="bearer"),
    ]
    return McpRegistry(
        McpRegistryConfig(public_url="https://test", services=services),
        CredentialStore(db_uri, _FakeCipher()),
    )


def _store_grant(registry, user_id, service_id, *, expires_at=None):
    registry.store.upsert(
        user_id,
        f"mcp:{service_id}",
        secret={"access_token": f"{user_id}-token", "refresh_token": f"{user_id}-refresh"},
        metadata={"expires_at": expires_at},
    )


def _recording_execute(registry, monkeypatch):
    checked = []

    async def execute(service_id, user_id, app_state, **kwargs):
        checked.append((current_workspace_id(), service_id, user_id, kwargs))

    monkeypatch.setattr(registry, "execute", execute)
    return checked


@pytest.mark.asyncio
async def test_sweep_checks_every_oauth_grant_across_workspaces_and_pages(registry, monkeypatch):
    users = [f"user-{index:03}" for index in range(120)]
    for user_id in users:
        _store_grant(registry, user_id, "tracker")
    _store_grant(registry, "alice", "restricted")
    _store_grant(registry, "bob", "restricted")
    registry.store.upsert("carol", "mcp:tokens", secret={"access_token": "t"}, metadata={})
    with workspace_scope(2):
        _store_grant(registry, "dave", "tracker")
    checked = _recording_execute(registry, monkeypatch)

    result = await McpGrantSweep(
        registry=registry, app_state=None, enabled=lambda: True
    ).sweep_once()

    expected = [(0, "restricted", "alice")] + [(0, "tracker", user_id) for user_id in users]
    expected.append((2, "tracker", "dave"))
    # bob is not allowed to use "restricted"; bearer grants cannot be refreshed.
    assert [(ws, service, user) for ws, service, user, _ in checked] == expected
    assert all(kwargs == {"initialize_only": True} for *_, kwargs in checked)
    assert (result.checked, result.signed_out, result.failed) == (122, 0, 0)


@pytest.mark.asyncio
async def test_sweep_drops_a_refused_grant_and_keeps_one_that_failed(registry, monkeypatch):
    _store_grant(registry, "alice", "tracker", expires_at=0)
    _store_grant(registry, "bob", "tracker")
    monkeypatch.setattr(
        registry, "exchange", AsyncMock(side_effect=McpGrantRejectedError("refused"))
    )

    @asynccontextmanager
    async def unavailable_server(*args, **kwargs):
        request = httpx.Request("POST", "https://mcp.example.test/mcp")
        response = httpx.Response(503, request=request)
        raise ExceptionGroup(
            "transport", [httpx.HTTPStatusError("503", request=request, response=response)]
        )
        yield  # pragma: no cover

    monkeypatch.setattr("omnigent.server.mcp_registry.streamable_http_client", unavailable_server)

    result = await McpGrantSweep(
        registry=registry, app_state=None, enabled=lambda: True
    ).sweep_once()

    assert (result.checked, result.signed_out, result.failed) == (2, 1, 1)
    assert registry.store.get("alice", "mcp:tracker") is None
    assert registry.store.get("bob", "mcp:tracker") is not None


@pytest.mark.asyncio
async def test_turning_the_sweep_off_stops_it_before_the_next_grant(registry, monkeypatch):
    for user_id in ("alice", "bob", "carol"):
        _store_grant(registry, user_id, "tracker")
    switch = {"on": True}
    checked = []

    async def execute(service_id, user_id, app_state, **kwargs):
        checked.append(user_id)
        switch["on"] = False

    monkeypatch.setattr(registry, "execute", execute)

    result = await McpGrantSweep(
        registry=registry, app_state=None, enabled=lambda: switch["on"]
    ).sweep_once()

    assert checked == ["alice"]
    assert result.checked == 1


class _ParkedSleep:
    """Records each delay and holds the loop until the test releases it."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._parked: asyncio.Queue[asyncio.Event] = asyncio.Queue()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        release = asyncio.Event()
        self._parked.put_nowait(release)
        await release.wait()

    async def next_parked(self) -> asyncio.Event:
        return await asyncio.wait_for(self._parked.get(), timeout=5)


@pytest.mark.asyncio
async def test_loop_reads_nothing_while_off_and_sweeps_once_turned_on(registry, monkeypatch):
    _store_grant(registry, "alice", "tracker")
    reads = []
    list_keys_page = registry.store.list_keys_page

    def counting_list(*args, **kwargs):
        reads.append(True)
        return list_keys_page(*args, **kwargs)

    monkeypatch.setattr(registry.store, "list_keys_page", counting_list)
    checked = _recording_execute(registry, monkeypatch)
    switch = {"on": False}
    sleep = _ParkedSleep()
    sweep = McpGrantSweep(
        registry=registry, app_state=None, enabled=lambda: switch["on"], sleep=sleep
    )
    await sweep.start()
    try:
        (await sleep.next_parked()).set()  # first, random wait
        (await sleep.next_parked()).set()  # a pass while off
        assert reads == [] and checked == []

        switch["on"] = True
        await sleep.next_parked()
        assert len(reads) == 1
        assert [user for _, _, user, _ in checked] == ["alice"]
        assert 0 <= sleep.delays[0] <= 900
        assert all(810 <= delay <= 990 for delay in sleep.delays[1:]), sleep.delays
    finally:
        await sweep.shutdown()


def _replica_of(registry, db_uri):
    return McpRegistry(registry.config, CredentialStore(db_uri, _FakeCipher()))


@pytest.mark.asyncio
async def test_replicas_sweeping_together_check_each_grant_once(registry, db_uri, monkeypatch):
    users = [f"user-{index}" for index in range(6)]
    for user_id in users:
        _store_grant(registry, user_id, "tracker")
    replicas = [registry, _replica_of(registry, db_uri)]
    checked = [_recording_execute(replica, monkeypatch) for replica in replicas]

    results = await asyncio.gather(
        *(
            McpGrantSweep(registry=replica, app_state=None, enabled=lambda: True).sweep_once()
            for replica in replicas
        )
    )

    swept = sorted(user for calls in checked for _, _, user, _ in calls)
    assert swept == users
    assert sum(result.checked for result in results) == len(users)
    assert sum(result.skipped for result in results) == len(users)


@pytest.mark.asyncio
async def test_a_grant_swept_recently_or_being_refreshed_is_skipped(registry, monkeypatch):
    now = time.time()
    registry.store.upsert(
        "alice", "mcp:tracker", secret={"access_token": "a"}, metadata={"swept_at": now - 60}
    )
    registry.store.upsert(
        "bob",
        "mcp:tracker",
        secret={"access_token": "b"},
        metadata={"refresh_claim": {"id": "other", "until": now + 60}},
    )
    # More than half the 900 s interval ago: due again.
    registry.store.upsert(
        "carol", "mcp:tracker", secret={"access_token": "c"}, metadata={"swept_at": now - 600}
    )
    checked = _recording_execute(registry, monkeypatch)

    result = await McpGrantSweep(
        registry=registry, app_state=None, enabled=lambda: True
    ).sweep_once()

    assert [user for _, _, user, _ in checked] == ["carol"]
    assert (result.checked, result.skipped) == (1, 2)
    assert registry.store.get("carol", "mcp:tracker").metadata["swept_at"] >= now
    assert registry.store.get("bob", "mcp:tracker").metadata["refresh_claim"]["id"] == "other"


# Last in the file: locally, a server lifespan in a test can stall later thread hand-offs.
@pytest.mark.asyncio
@pytest.mark.parametrize("features", ["", "mcp_grant_sweep"])
async def test_the_server_starts_the_sweep_only_with_its_feature_on(
    runtime_init, db_uri, tmp_path, registry, features
):
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        mcp_registry=registry,
    )
    async with app.router.lifespan_context(app):
        assert (app.state.mcp_grant_sweep is not None) == bool(features)
