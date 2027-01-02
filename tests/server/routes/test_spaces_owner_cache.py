"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import io
import itertools
import json
import os
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import jwt
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import omnigent.stores.space_store.local as local_module
from omnigent.db.utils import get_or_create_engine
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, UnifiedAuthProvider
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.server.spaces import (
    SPACE_UPDATES_MAX_IDS_PER_COLLECTION,
    SPACE_UPDATES_MAX_LIMIT,
    SPACE_UPDATES_MAX_SNAPSHOT_ITEMS,
    _client_message,
    _Close,
    _parse_subscribe,
)
from omnigent.spaces.ownership import SpaceOwnership
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.space_store.cache import SpaceCache
from tests._helpers.file_access import posix_path, record_file_access
from tests._helpers.polling import poll_until, poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests._helpers.websocket import receive_json_before
from tests.server.routes import test_spaces_routes as spaces_routes_tests
from tests.server.routes.test_spaces_routes import ALICE, BOB, _app, _as, _published, _rpc
from tests.spaces.grant_store import SpaceGrantStore

pytestmark = pytest.mark.asyncio

_CARDS_SCHEMA = {"cards": {"type": "object", "properties": {"title": {"type": "string"}}}}
_TWO_COLLECTIONS_SCHEMA = {
    "cards": {"type": "object", "properties": {"title": {"type": "string"}}},
    "notes": {"type": "object", "properties": {"title": {"type": "string"}}},
}


@pytest.fixture(autouse=True)
def _no_flag_warmup(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    # Most cases exercise the cache right after the flag is on; the warm-up has its own test.
    from omnigent.server import spaces as spaces_routes

    if "rollout_clock" not in request.fixturenames:
        monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)


@pytest.fixture
def rollout_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    # Advance only the router clock. Real entry ages keep expiry from masking a missed reset.
    return _shifted_clock(monkeypatch)


# The space routes' store fixture, shared with those tests.
stores = spaces_routes_tests.stores


@pytest.fixture
def before_each_statement(stores: SimpleNamespace) -> Iterator[Callable[[Any], None]]:
    """Register a ``before_cursor_execute`` listener on the stores' engine; every one registered
    is removed when the test ends, however it ends."""
    engine = get_or_create_engine(stores.db_uri)
    registered: list[Any] = []

    def listen(listener: Any) -> None:
        sa.event.listen(engine, "before_cursor_execute", listener)
        registered.append(listener)

    yield listen
    for listener in registered:
        sa.event.remove(engine, "before_cursor_execute", listener)


_ROUTING_KEY = re.compile(r"[0-9a-f]{32}")


_TOKEN = "runner-binding-token"


def _shifted_clock(monkeypatch: pytest.MonkeyPatch, *, process_wide: bool = False) -> list[float]:
    """Seconds added to the monotonic clock the space routes read; a test moves time forward by
    adding to it. With *process_wide*, every module's clock moves, the cache's max age too."""
    from omnigent.server import spaces as spaces_routes

    real = time.monotonic
    offset = [0.0]

    def shifted() -> float:
        return real() + offset[0]

    if process_wide:
        monkeypatch.setattr(time, "monotonic", shifted)
    else:
        monkeypatch.setattr(spaces_routes, "time", SimpleNamespace(monotonic=shifted))
    return offset


class _Ownership(SpaceOwnership):
    """The public provider interface with explicit state: the fields a test sets are the answers.
    It implements only ``owns``, ``cache_epoch`` and ``writers_fenced``, and overrides no route or
    service logic."""

    def __init__(self, answer: bool | None, epoch: int | None = 1, attested: bool = True) -> None:
        self.answer = answer
        self.epoch = epoch
        self.attested = attested
        self.asked: list[str] = []
        self.fence_checks = 0
        # Run once, at the next attestation check: a test's event at that moment of a decision.
        self.at_next_fence_check: Callable[[], None] | None = None

    def owns(self, space_id: str) -> bool | None:
        self.asked.append(space_id)
        return self.answer

    def cache_epoch(self) -> int | None:
        return self.epoch

    def writers_publish(self) -> bool:
        return True

    def writers_fenced(self) -> bool:
        self.fence_checks += 1
        if self.at_next_fence_check is not None:
            event, self.at_next_fence_check = self.at_next_fence_check, None
            event()
        return self.attested


async def test_an_owned_space_through_unknown_and_lost_ownership(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One space through owned, lost, unknown and not-owned answers, then under a zero epoch.
    offset = _shifted_clock(monkeypatch)

    class _Keyed(_Ownership):
        def routing_key(self, workspace_id: str | None, space_id: str) -> str:
            return "f" * 32

    owner = _Keyed(True)

    def failing(space_id: str) -> None:
        raise RuntimeError("synthetic listener failure")

    # Listeners ahead of the server's: one fails, and one that would end the ownership is
    # unsubscribed before any change. Neither may change what the server makes of a loss.
    owner.on_lost(failing)
    owner.on_lost(lambda _space_id: setattr(owner, "answer", False))()
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as owned,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        info = (await owned.get("/v1/info", headers=_as(ALICE))).json()
        assert info["space_routing_key"] is True
        space = await _published(owned)
        base = f"/v1/spaces/{space['id']}"
        rpc = f"{base}/rpc"

        # Owned: the write persists, every response names the key, and reads are cached.
        created = await owned.post(
            rpc,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        assert created.status_code == 200, created.text
        assert created.json()["routing_key"] == "f" * 32
        record = created.json()["result"]
        metadata = await owned.get(base, headers=_as(ALICE))
        assert metadata.json()["routing_key"] == "f" * 32
        listed = await owned.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        assert [item["value"] for item in listed.json()["result"]["items"]] == [{"title": "v1"}]
        await owned.post(rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        owned_rename = await owned.patch(base, json={"name": "Owned"}, headers=_as(ALICE))
        assert owned_rename.status_code == 200, owned_rename.text
        assert (await other.get(base, headers=_as(ALICE))).json()["name"] == "Owned"
        # A publish through the owner is seen at once: the cached metadata is replaced.
        before = (await owned.get(base, headers=_as(ALICE))).json()
        revision = await owned.post(
            f"{base}/revisions",
            json={
                "html": "<main>Board v2</main>",
                "sdk_version": 1,
                "capabilities": ["data.read", "data.write"],
                "collections": {
                    "cards": {"type": "object", "properties": {"title": {"type": "string"}}}
                },
                "actions": [],
            },
            headers=_as(ALICE),
        )
        published = await owned.post(
            f"{base}/publish",
            json={"revision_id": revision.json()["id"], "if_version": before["version"]},
            headers=_as(ALICE),
        )
        assert published.status_code == 200, published.text
        after = (await owned.get(base, headers=_as(ALICE))).json()
        assert after["published_revision"] == revision.json()["id"]
        assert after["version"] != before["version"]
        space = {**space, "published_revision": after["published_revision"]}

        # Another writer changes the record and the name behind the owner's cache.
        replaced = await other.post(
            rpc,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        renamed = await other.patch(base, json={"name": "Elsewhere"}, headers=_as(ALICE))
        assert renamed.status_code == 200, renamed.text

        # A loss notification drops what the owner cached before any answer changes: while
        # ownership still reads as held, the next read is fresh, past the failing listener.
        cached = await owned.post(
            rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert cached.json()["result"]["value"] == {"title": "v1"}
        await _notified(owner.notify_lost, space["id"])
        after_loss = await owned.post(
            rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert after_loss.json()["result"]["value"] == {"title": "v2"}

        # Unknown: reads come from the store, so they are fresh; writes are refused, retryably.
        owner.answer = None
        fresh = await owned.post(rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        assert fresh.json()["result"]["value"] == {"title": "v2"}
        fresh_list = await owned.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        assert [item["value"] for item in fresh_list.json()["result"]["items"]] == [
            {"title": "v2"}
        ]
        assert (await owned.get(base, headers=_as(ALICE))).json()["name"] == "Elsewhere"
        # A frame-error report writes no space storage, so it is still taken.
        reported = await owned.post(
            f"{base}/frame-errors",
            json={"category": "script_error", "detail": "TypeError"},
            headers=_as(ALICE),
        )
        assert reported.status_code == 204, reported.text
        refused_rename = await owned.patch(base, json={"name": "Refused"}, headers=_as(ALICE))
        refused_create = await owned.post(
            rpc,
            json=_rpc(space, "create", value={"title": "refused"}, operation_id="c2"),
            headers=_as(ALICE),
        )
        # A principal whose ID ends like a route: its revoke is a write like any other, refused at
        # the gate before its handler runs.
        refused_revoke = await owned.delete(f"{base}/permissions/group/rpc", headers=_as(ALICE))
        for refused in (refused_rename, refused_create, refused_revoke):
            assert refused.status_code == 503, refused.text
            details = refused.json()["error"]["details"]
            assert details["reason"] == "ownership_unknown" and details["retryable"] is True
        # Neither refused write reached the store.
        stored_list = await other.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        assert [item["value"] for item in stored_list.json()["result"]["items"]] == [
            {"title": "v2"}
        ]

        # Not owned: metadata and RPC reads are refused, naming the deployment's key.
        owner.answer = False
        moved = await owned.get(base, headers=_as(ALICE))
        moved_rpc = await owned.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        for refused in (moved, moved_rpc):
            assert refused.status_code == 400, refused.text
            assert refused.json()["error"]["code"] == "wrong_replica"
            assert refused.json()["error"]["details"] == {"routing_key": "f" * 32}
        stored = await other.get(base, headers=_as(ALICE))
        assert stored.json()["name"] == "Elsewhere"

        # A zero cache epoch stops caching, not ownership. The space is acquired again and its
        # grace passes, so a positive epoch would cache it now; under a zero one a write
        # elsewhere is seen at once. A read elsewhere still names the key, and an unknown
        # owner's write is still refused, retryably, leaving the store unchanged.
        owner.answer = True
        await _notified(owner.notify_acquired, space["id"])
        offset[0] += 46
        owner.epoch = 0
        for _ in range(2):  # the catch-up, then a read a positive epoch would fill the cache with
            await owned.post(rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        v3 = await other.post(
            rpc,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=replaced.json()["result"]["version"],
                value={"title": "v3"},
                operation_id="r3",
            ),
            headers=_as(ALICE),
        )
        assert v3.status_code == 200, v3.text
        uncached = await owned.post(
            rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert uncached.json()["result"]["value"] == {"title": "v3"}
        owner.answer = False
        not_owned = await owned.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        assert not_owned.status_code == 400, not_owned.text
        assert not_owned.json()["error"]["details"] == {"routing_key": "f" * 32}
        owner.answer = None
        unknown_write = await owned.post(
            rpc,
            json=_rpc(space, "create", value={"title": "refused"}, operation_id="c3"),
            headers=_as(ALICE),
        )
        assert unknown_write.status_code == 503, unknown_write.text
        assert unknown_write.json()["error"]["details"]["reason"] == "ownership_unknown"
        still = await other.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
        assert [item["value"] for item in still.json()["result"]["items"]] == [{"title": "v3"}]


async def test_losses_applied_before_their_notifier_returns_leave_no_bookkeeping(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each loss is applied by the event loop before the notifying call has returned, and no
    # request ever comes for the spaces: what the router keeps for them must still end, so many
    # distinct losses leave its bookkeeping as it was.
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        await _published(client)  # the router now knows its event loop
        loop = asyncio.get_running_loop()
        loop_thread = threading.current_thread()
        real_schedule = loop.call_soon_threadsafe

        def drained_before_return(callback: Any, *args: Any, **keywords: Any) -> Any:
            # A notifier thread's wake-up runs its drain before the notifier carries on.
            if threading.current_thread() is loop_thread or (
                getattr(callback, "__name__", "") != "_drain"
            ):
                return real_schedule(callback, *args, **keywords)
            ran = threading.Event()

            def run_then_signal(*inner: Any) -> None:
                try:
                    callback(*inner)
                finally:
                    ran.set()

            handle = real_schedule(run_then_signal, *args, **keywords)
            assert ran.wait(10)
            return handle

        monkeypatch.setattr(loop, "call_soon_threadsafe", drained_before_return)

        before = _gate_bookkeeping(app)
        await asyncio.to_thread(
            lambda: [owner.notify_lost(f"{index:032x}") for index in range(2000)]
        )
        after = _gate_bookkeeping(app)

    assert {"ownership_stamps", "acquired_at", "inbox.latest"} <= before.keys(), before
    assert after == before


@pytest.mark.parametrize("history", ["always-off", "after-a-first-attestation-without-an-epoch"])
async def test_the_off_path_makes_no_ownership_call(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, history: str
) -> None:
    # Off requests perform no ownership calls or fencing, including after an earlier attestation.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_WRITE_DEADLINE_SECONDS", 0.0)
    owner = _Ownership(True) if history == "always-off" else _Ownership(True, epoch=None)
    app = _app(stores, tmp_path, features="spaces", ownership=owner)
    opened, scanned = record_file_access(monkeypatch, tmp_path, binary_reads_only=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        if history != "always-off":
            off = app.state.feature_flags
            app.state.feature_flags = resolve_feature_flags(
                {"OMNIGENT_FEATURES": "spaces,space_owner_cache"}
            )
            for attested in (False, True):
                owner.attested = attested
                seen = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
                assert seen.status_code == 200, seen.text
            owner.attested = False
            app.state.feature_flags = off
            owner.answer = False  # another process owns it now; the off path must not ask
            owner.asked.clear()
            owner.fence_checks = 0
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        assert created.status_code == 200, created.text
        record = created.json()["result"]
        replaced = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        opened.clear()
        scanned.clear()
        with recorded_statements(stores.db_uri) as off_statements:
            readback = await client.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            listed = await client.post(base, json=_rpc(space, "list"), headers=_as(ALICE))
        # What the off-path reads touched, before the cached app below reads the same root.
        off_opened, off_scanned = list(opened), list(scanned)
        info = (await client.get("/v1/info", headers=_as(ALICE))).json()

    # The same reads with the owner cache on and warm run the same database statements: the cache
    # changes where space files are read, not the permission checks each request makes.
    cached_app = _app(stores, tmp_path / "cached", features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=cached_app), base_url="http://test"
    ) as cached:
        await cached.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        await cached.post(base, json=_rpc(space, "list"), headers=_as(ALICE))  # warm
        with recorded_statements(stores.db_uri) as on_statements:
            await cached.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            await cached.post(base, json=_rpc(space, "list"), headers=_as(ALICE))
    assert not any(is_write_statement(statement) for statement in off_statements)

    def inventory(statements: list[str]) -> collections.Counter[str]:
        """The read pair's queries by what they ask, without a dialect's connection setup."""
        shapes: collections.Counter[str] = collections.Counter()
        for statement in statements:
            if statement.lstrip().upper().startswith("PRAGMA"):
                continue  # SQLite's per-connection setup
            if "users.created_at" in statement:
                shapes["account registration"] += 1
            elif "deleted_at IS NOT NULL" in statement:
                shapes["deleted account check"] += 1
            else:
                shapes[statement] += 1
        return shapes

    # A fixed budget for the get and list pair, on and off: a query added to both shows here.
    # An account's registration and whether it is gone come from one read, so no separate
    # deleted-account check.
    expected = {"account registration": 4}
    assert inventory(off_statements) == inventory(on_statements) == expected

    assert readback.json()["result"]["value"] == {"title": "v2"}
    assert "routing_key" not in readback.json()
    assert info["space_routing_key"] is False  # clients aren't told to send a routing key
    assert [item["id"] for item in listed.json()["result"]["items"]] == [record["id"]]
    # The read and the listing went to the store's files, not to memory.
    assert any(path.endswith(".json") for path in off_opened)
    assert off_scanned
    # The provider boundary: no ownership lookup and no fence check.
    assert owner.asked == []
    assert owner.fence_checks == 0


@pytest.mark.parametrize("case", ["cached", "resetting", "nothing-cached", "notifier-waiting"])
async def test_a_refusal_keeps_the_event_loop_running_while_another_thread_holds_the_cache_lock(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # A refusal for a space with cached entries drops them in a worker, which waits for the lock,
    # as does the whole-cache reset of the first refusal after the feature is back during a
    # drain; a refusal for a space with nothing cached answers without waiting for it at all, also
    # while an ownership notification for another space waits on the lock. The loop never takes
    # a lock a worker thread holds.
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    notifier: threading.Thread | None = None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if case in ("cached", "resetting"):
            space = await _published(client)
            path = f"/v1/spaces/{space['id']}/rpc"
            body = _rpc(space, "list")
            await client.post(path, json=body, headers=_as(ALICE))  # warm
            if case == "resetting":
                features = app.state.feature_flags
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
                await client.post(path, json=body, headers=_as(ALICE))  # the drain starts
                app.state.feature_flags = features
        else:
            notified = await _published(client) if case == "notifier-waiting" else None
            path, body = "/v1/spaces/" + "a" * 32 + "/rpc", {}
            # The epoch change takes the lock, so this first request runs before it is held.
            await client.get("/v1/spaces/" + "a" * 32, headers=_as(ALICE))
        ticks: list[float] = []

        async def ticker() -> None:
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        ticking = asyncio.create_task(ticker())
        await asyncio.sleep(0.05)  # the ticker runs before the lock is taken
        holder, release = _hold_lock(_owner_cache_of(app))
        if case == "notifier-waiting":
            space_id = notified["id"]  # type: ignore[index]
            notifier = threading.Thread(
                target=lambda: (owner.notify_lost(space_id), owner.notify_acquired(space_id))
            )
            notifier.start()
        owner.answer = False
        started = time.monotonic()
        try:
            response = await client.post(path, json=body, headers=_as(ALICE))
            elapsed = time.monotonic() - started
            await asyncio.sleep(0.05)  # one more tick after the response
        finally:
            ticking.cancel()
            release.set()
            holder.join(10)
            if notifier is not None:
                notifier.join(10)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "wrong_replica"
    gaps = [later - earlier for earlier, later in itertools.pairwise(ticks)]
    assert ticks[-1] > started, "the event loop did not run after the refusal"
    assert max(gaps) < 1.0, f"the event loop stalled for {max(gaps):.2f}s"
    if case in ("nothing-cached", "notifier-waiting"):
        # The lock is held for up to 5 s; a refusal that waited for it would take that long.
        assert elapsed < 2.0, f"the refusal waited {elapsed:.2f}s for the cache lock"


async def test_a_newly_acquired_space_is_served_uncached_until_its_grace_period_passes(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The router reads the clock when it is built, so the offset applies from here on.
    offset = _shifted_clock(monkeypatch, process_wide=True)
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space, base, record = await _published_record(client)
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        await _notified(owner.notify_acquired, space["id"])
        # A read inside the grace period: it must not fill the cache, or the next read would be
        # served from it.
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        replaced = await _replace(other, space, record, record["version"], "v2", "r2")
        assert replaced.status_code == 200, replaced.text

        # Inside the grace period the owner reads the store, not a cached copy.
        during = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert during.json()["result"]["value"] == {"title": "v2"}

        offset[0] += 46
        after = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert after.json()["result"]["value"] == {"title": "v2"}

        # Another acquisition whose grace passes before any request: the grace is measured from
        # the notification, so the first request after it catches up and caches at once.
        await _notified(owner.notify_acquired, space["id"])
        offset[0] += 46
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=replaced.json()["result"]["version"],
                value={"title": "v3"},
                operation_id="r3",
            ),
            headers=_as(ALICE),
        )
        cached = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert cached.json()["result"]["value"] == {"title": "v2"}


class _ObservedPool(ThreadPoolExecutor):
    """Observe submissions from the loop without inspecting the executor queue."""

    def __init__(self, max_workers: int | None = None) -> None:
        super().__init__(max_workers=max_workers)
        self.submitted: list[Any] = []

    def submit(self, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
        job = super().submit(fn, *args, **kwargs)
        self.submitted.append(job)
        return job

    def queued(self) -> int:
        return sum(not job.running() and not job.done() for job in self.submitted)

    async def wait_for_one_queued(self) -> None:
        await poll_until_async(lambda: self.queued() == 1, timeout_s=5, interval_s=0.01)


async def test_a_rejected_catch_up_can_be_retried(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space, base, record = await _published_record(client)
        await _notified(owner.notify_acquired, space["id"])
        offset[0] += 46
        get = _rpc(space, "get", id=record["id"])
        loop = asyncio.get_running_loop()
        stopped = ThreadPoolExecutor(max_workers=1)
        stopped.shutdown()
        loop.set_default_executor(stopped)
        try:
            with pytest.raises(RuntimeError, match="cannot schedule new futures"):
                await client.post(base, json=get, headers=_as(ALICE))
        finally:
            loop.set_default_executor(ThreadPoolExecutor())
        assert _gate_bookkeeping(app)["catching_up"] == 0
        assert _gate_bookkeeping(app)["acquired_at"] == 1
        fetched = await client.post(base, json=get, headers=_as(ALICE))
        assert fetched.status_code == 200, fetched.text
        assert _gate_bookkeeping(app)["acquired_at"] == 0
        replaced = await _replace(other, space, record, record["version"], "v2", "r2")
        assert replaced.status_code == 200, replaced.text
        cached = await client.post(base, json=get, headers=_as(ALICE))
        assert cached.json()["result"]["value"] == {"title": "v1"}


async def test_a_catch_up_cancelled_before_its_job_starts_still_releases_its_reservation(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    offset = _shifted_clock(monkeypatch, process_wide=True)
    owner = _Ownership(True)
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    # One worker, occupied: the catch-up's job queues behind the blocker and is cancelled first.
    executor = _ObservedPool(max_workers=1)
    release_blocker = threading.Event()
    loop = asyncio.get_running_loop()
    loop.set_default_executor(executor)
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
            ) as owned,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=other_app), base_url="http://test"
            ) as other,
        ):
            space = await _published(owned)
            base = f"/v1/spaces/{space['id']}/rpc"
            created = await owned.post(
                base,
                json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
                headers=_as(ALICE),
            )
            record = created.json()["result"]
            await _notified(owner.notify_acquired, space["id"])
            offset[0] += 46  # grace is over; the next read starts the catch-up

            blocker_running = threading.Event()

            def blocker() -> None:
                blocker_running.set()
                release_blocker.wait(10)

            executor.submit(blocker)
            assert blocker_running.wait(10)  # the worker took the blocker; the queue is empty
            queued = asyncio.create_task(
                owned.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            )
            # The catch-up, the request's first worker job, waits behind the blocker.
            await executor.wait_for_one_queued()
            queued.cancel()
            # The request has ended, cancelled, while its catch-up job still waits for the worker.
            with contextlib.suppress(asyncio.CancelledError):
                await queued
            assert executor.queued() == 1
            release_blocker.set()
            # One FIFO worker: once this job runs, the reset ran and its report reached the loop.
            await loop.run_in_executor(None, lambda: None)

            await owned.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            await other.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers=_as(ALICE),
            )
            cached = await owned.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
    finally:
        release_blocker.set()
        executor.shutdown(wait=True)  # the loop is per-test, so its default executor goes with it

    # Cached serving resumed: the owner answers from the value it cached before the external write.
    assert cached.json()["result"]["value"] == {"title": "v1"}


async def test_an_agents_lost_access_is_refused_at_once_with_a_warm_owner_cache(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # Revoking session access in the real permission store must also deny warm-cache reads.
    owned_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache")
    plain_app = _app(stores, tmp_path / "plain", features="spaces")
    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent_headers = _as(
        ALICE, **{ORCHESTRATION_SOURCE_HEADER: session.id, RUNNER_TUNNEL_TOKEN_HEADER: _TOKEN}
    )
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owned_app), base_url="http://test"
        ) as owned,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=plain_app), base_url="http://test"
        ) as plain,
    ):
        space = await _published(owned)
        rpc = f"/v1/spaces/{space['id']}/rpc"
        created = await owned.post(
            rpc,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record_id = created.json()["result"]["id"]
        for _ in range(2):  # the second read is served from the owner's cache
            warm = await owned.post(
                rpc, json=_rpc(space, "get", id=record_id), headers=agent_headers
            )
        assert warm.status_code == 200, warm.text
        assert warm.json()["result"]["value"] == {"title": "v1"}

        assert stores.permissions.revoke(ALICE, session.id) is True
        owned_after = await owned.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=agent_headers
        )
        plain_after = await plain.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=agent_headers
        )
        # The owner herself, outside any session, still reads her space.
        direct = await owned.post(rpc, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))

    assert owned_after.status_code == plain_after.status_code
    assert owned_after.status_code in {403, 404}, owned_after.text
    assert owned_after.json()["error"]["code"] == plain_after.json()["error"]["code"]
    assert "result" not in owned_after.json()
    assert direct.json()["result"]["value"] == {"title": "v1"}


async def test_a_replaced_account_loses_its_old_space_at_once_with_a_warm_owner_cache(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # The owner reads her space until the owner process has its metadata and data cached. Her
    # account is then deleted and its name registered again: the new account is someone else,
    # and its reads of the old space are refused at once, whatever the cache holds. The real
    # account registrations and owner check decide it; no grant is involved.
    from omnigent.server.accounts_store import SqlAlchemyAccountStore

    accounts = SqlAlchemyAccountStore(stores.db_uri)
    owned_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=owned_app), base_url="http://test"
    ) as owned:
        space = await _published(owned)
        rpc = f"/v1/spaces/{space['id']}/rpc"
        created = await owned.post(
            rpc,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record_id = created.json()["result"]["id"]
        for _ in range(2):  # metadata and data, the second time from the owner's cache
            metadata = await owned.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
            read = await owned.post(rpc, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))
        assert metadata.status_code == 200, metadata.text
        assert read.json()["result"]["value"] == {"title": "v1"}

        assert accounts.delete_user(ALICE) is True
        accounts.create_user_with_password(ALICE, "replacement-hash")
        metadata_after = await owned.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
        read_after = await owned.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=_as(ALICE)
        )

    for refused in (metadata_after, read_after):
        assert refused.status_code in {403, 404}, refused.text
        assert "result" not in refused.json() and "v1" not in refused.text


def _route_gate(app: Any) -> Callable[..., Any]:
    """The owner gate *app*'s spaces router installed on its routes."""
    from omnigent.planes.routes import iter_effective_routes, original_route
    from omnigent.server import spaces as spaces_routes

    [gate] = {
        type(original_route(route))._owner_gate
        for route in iter_effective_routes(app.routes)
        if getattr(type(original_route(route)), "_owner_gate", spaces_routes._no_owner_gate)
        is not spaces_routes._no_owner_gate
    }
    return gate


def _owner_cache_of(app: Any) -> SpaceCache:
    """The owner cache *app*'s spaces router built, found by inspecting its route gate's
    closures: nothing is patched or called, so a test can hold that cache's real lock."""
    seen: set[int] = set()
    pending = [_route_gate(app)]
    while pending:
        function = pending.pop()
        for cell in getattr(function, "__closure__", None) or ():
            value = cell.cell_contents
            if isinstance(value, SpaceCache):
                return value
            if callable(value) and id(value) not in seen:
                seen.add(id(value))
                pending.append(value)
    raise AssertionError("the router built no owner cache")


def _gate_bookkeeping(app: Any) -> dict[str, int]:
    """How many entries each container *app*'s spaces router keeps per space holds, by name:
    the dictionaries, sets and queues its route gate reaches through closures, and those of its
    ownership inbox. Found by inspection, as :func:`_owner_cache_of` finds the cache."""
    from omnigent.server import spaces as spaces_routes

    sizes: dict[str, int] = {}
    seen: set[int] = set()
    pending = [_route_gate(app)]
    while pending:
        function = pending.pop()
        names = getattr(getattr(function, "__code__", None), "co_freevars", ())
        for name, cell in zip(names, getattr(function, "__closure__", None) or (), strict=False):
            value = cell.cell_contents
            if isinstance(value, spaces_routes._OwnershipInbox):
                sizes[f"{name}.latest"] = len(value._latest)
                sizes[f"{name}.reports"] = len(value._reports)
            elif isinstance(value, (dict, set, collections.deque)):
                sizes[name] = len(value)
            elif callable(value) and id(value) not in seen:
                seen.add(id(value))
                pending.append(value)
    return sizes


async def _notified(notify: Callable[[str], None], space_id: str) -> None:
    """Deliver an ownership notification from a thread of its own, as a provider's notifier
    does: its listeners may wait for the cache lock, which the event loop never takes. A thread
    of its own, so a test that holds the loop's executor can still notify."""
    loop = asyncio.get_running_loop()
    delivered: asyncio.Future[None] = loop.create_future()

    def deliver() -> None:
        try:
            notify(space_id)
        except BaseException as error:  # raised to the awaiting test
            loop.call_soon_threadsafe(delivered.set_exception, error)
        else:
            loop.call_soon_threadsafe(delivered.set_result, None)

    threading.Thread(target=deliver).start()
    await delivered


def _hold_lock(cache: SpaceCache) -> tuple[threading.Thread, threading.Event]:
    """Hold *cache*'s lock on another thread until the returned event is set (bounded at 5s, so
    a loop blocked on the lock still gets it back). Returns once the lock is held."""
    held = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with cache._lock:
            held.set()
            release.wait(5)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(10)
    return holder, release


async def _reached(event: threading.Event, write: asyncio.Task) -> None:
    """Wait (bounded) until the write reaches a filesystem boundary. A write that fails first
    surfaces its own exception instead of leaving the test waiting."""
    for _ in range(1000):
        if event.is_set():
            return
        if write.done():
            write.result()  # raises the write's exception, if it failed
            raise AssertionError("the write finished without reaching the boundary")
        await asyncio.sleep(0.01)
    raise AssertionError("the write never reached the boundary")


@pytest.mark.parametrize(("transition", "operation"), [("enable", "replace"), ("grace", "rename")])
async def test_uncached_write_spanning_cache_activation(
    stores: SimpleNamespace,
    tmp_path: Path,
    rollout_clock: list[float],
    monkeypatch: pytest.MonkeyPatch,
    transition: str,
    operation: str,
) -> None:
    # Hold an uncached write on both sides of its filesystem commit. Eligibility changes
    # during the first pause. No read may cache the old value while the write is pending.
    owner = _Ownership(True)
    enabled = "spaces,space_owner_cache"
    features = "spaces" if transition == "enable" else enabled
    app = _app(stores, tmp_path, features=features, ownership=owner)
    entered = threading.Event()
    resume = threading.Event()
    committed = threading.Event()
    finish = threading.Event()
    rename = operation == "rename"
    syscall = "replace" if rename else "link"
    commit = getattr(os, syscall)

    def held_commit(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        path = posix_path(target)
        matches = (
            path.endswith("/space.json")
            if rename
            else ("/data/cards/" in path and "/.creates/" not in path)
        )
        if not matches or entered.is_set():
            return commit(source, target, *args, **kwargs)
        entered.set()
        assert resume.wait(10)
        result = commit(source, target, *args, **kwargs)
        committed.set()
        assert finish.wait(10)
        return result

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space, base, record = await _published_record(client)
        metadata = f"/v1/spaces/{space['id']}"
        if transition == "grace":
            rollout_clock[0] += 301
            await _notified(owner.notify_acquired, space["id"])

        async def read() -> Any:
            if rename:
                return (await client.get(metadata, headers=_as(ALICE))).json()["name"]
            result = await client.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            return result.json()["result"]["value"]

        monkeypatch.setattr(os, syscall, held_commit)
        write = asyncio.create_task(
            client.patch(metadata, json={"name": "Gamma"}, headers=_as(ALICE))
            if rename
            else _replace(client, space, record, record["version"], "v2", "r2")
        )
        try:
            await _reached(entered, write)
            if transition == "enable":
                app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": enabled})
                await read()  # start the flag warm-up
                rollout_clock[0] += 301
            else:
                rollout_clock[0] += 46
            assert await read() == ("Board" if rename else {"title": "v1"})
            resume.set()
            await _reached(committed, write)
            expected = "Gamma" if rename else {"title": "v2"}
            assert await read() == expected
        finally:
            resume.set()
            finish.set()
            response = await asyncio.wait_for(write, 10)
        assert response.status_code == 200, response.text
        assert await read() == expected


async def test_a_read_during_a_fallback_write_held_at_commit_is_not_admitted_to_the_cache(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The catch-up is queued behind a blocked executor while the space changes hands; it finds
    # the acquisition moved and falls back to a tracked write, held at its filesystem commit. A
    # read during the hold must add nothing to the owner cache, and the read after it sees v2.
    # Only the router's clock moves; the write deadline keeps real time.
    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    owner_cache = _owner_cache_of(app)
    # Both workers are blocked, so the catch-up queues; the write's own worker call runs after it.
    executor = _ObservedPool(max_workers=2)
    release_blocker = threading.Event()
    workers_started: list[int] = []
    entered = threading.Event()
    resume_commit = threading.Event()
    armed = {"on": False}
    real_link = os.link

    def held_link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if armed["on"] and "/data/cards/" in posix_path(target):
            armed["on"] = False
            entered.set()
            resume_commit.wait(10)
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "link", held_link)
    asyncio.get_running_loop().set_default_executor(executor)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            space = await _published(client)
            base = f"/v1/spaces/{space['id']}"
            rpc = f"{base}/rpc"
            created = await client.post(
                rpc,
                json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
                headers=_as(ALICE),
            )
            record = created.json()["result"]
            await _notified(owner.notify_acquired, space["id"])
            offset[0] += 92  # grace and warm-up are over: the write's catch-up is reserved

            def hold_a_worker() -> None:
                workers_started.append(1)
                release_blocker.wait(10)

            executor.submit(hold_a_worker)
            executor.submit(hold_a_worker)
            for _ in range(500):  # both workers are running the blockers
                if len(workers_started) == 2:
                    break
                await asyncio.sleep(0.01)
            assert len(workers_started) == 2
            write = asyncio.create_task(
                client.post(
                    rpc,
                    json=_rpc(
                        space,
                        "replace",
                        id=record["id"],
                        if_version=record["version"],
                        value={"title": "v2"},
                        operation_id="r2",
                    ),
                    headers=_as(ALICE),
                )
            )
            # The write's catch-up is the only job queued, behind both blocked workers. The
            # acquisition moves only once that catch-up has reserved its generation.
            await executor.wait_for_one_queued()
            assert executor.queued() == 1
            await _notified(owner.notify_lost, space["id"])
            await _notified(
                owner.notify_acquired, space["id"]
            )  # a new acquisition, inside its grace period
            offset[0] += (
                46  # the new acquisition's grace is over: only the write keeps reads uncached
            )
            armed["on"] = True
            release_blocker.set()
            if not await asyncio.to_thread(entered.wait, 10):
                done = await asyncio.wait_for(write, 5)
                raise AssertionError(f"no commit: {done.status_code} {done.text}")

            # The write is held before its commit.
            cached_before = owner_cache.cached_bytes()
            during = await client.post(
                rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            assert owner_cache.cached_bytes() == cached_before
            resume_commit.set()
            assert (await write).status_code == 200
            after = await client.post(
                rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
    finally:
        resume_commit.set()
        release_blocker.set()
        executor.shutdown(wait=True)

    assert during.json()["result"]["value"] == {"title": "v1"}
    assert after.json()["result"]["value"] == {"title": "v2"}


async def test_requests_overlapping_a_drain_completion_do_not_start_another_drain(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        assert (await client.get(base, headers=_as(ALICE))).status_code == 200  # warm
        app.state.feature_flags = off
        await client.get(base, headers=_as(ALICE))  # starts the drain
        offset[0] += 301  # the drain is over

        # The completing request resets the epoch in a worker that waits for the cache lock. Its
        # admission marks the drain as completing before it queues that worker, so the next
        # requests overlap the completion once that job is queued.
        pool = _ObservedPool()
        asyncio.get_running_loop().set_default_executor(pool)
        holder, release = _hold_lock(_owner_cache_of(app))
        try:
            completing = asyncio.create_task(client.get(base, headers=_as(ALICE)))
            await poll_until_async(lambda: bool(pool.submitted), timeout_s=10, interval_s=0.01)
            # Requests overlapping the completion must not start another drain. Each is admitted
            # and queues its own job behind the held lock before the lock is released.
            admitted = len(pool.submitted)
            pending = [asyncio.create_task(client.get(base, headers=_as(ALICE))) for _ in range(3)]
            await poll_until_async(
                lambda: len(pool.submitted) >= admitted + 3, timeout_s=10, interval_s=0.01
            )
        finally:
            release.set()
            holder.join(10)
        overlapping = await asyncio.gather(*pending)
        assert (await completing).status_code == 200
        assert all(result.status_code == 200 for result in overlapping)

        # Feature off: an unknown owner's write is accepted; a second drain would refuse it.
        owner.answer = None
        write = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "late"}, operation_id="late"),
            headers=_as(ALICE),
        )

    assert write.status_code == 200, write.text


async def test_an_uncached_rpc_bars_cached_serving_only_until_its_body_shows_a_read(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A request that may write and is admitted uncached holds the write barrier from its
    # admission: a read right after it is served fresh, not from the cache. An RPC's method is in
    # its body, so one holds the barrier until its body arrives; once it shows a read, the barrier
    # goes back and cached serving resumes, while that read is still running.
    offset = _shifted_clock(monkeypatch, process_wide=True)
    real_open = io.open
    hold = {"armed": False}
    reading, finish_reading = threading.Event(), threading.Event()

    def held_store_read(file: Any, *args: Any, **keywords: Any) -> Any:
        if hold["armed"] and "/data/cards/" in posix_path(file):
            hold["armed"] = False
            reading.set()
            finish_reading.wait(10)
        return real_open(file, *args, **keywords)

    monkeypatch.setattr(io, "open", held_store_read)
    gate = asyncio.Event()
    owner = _Ownership(True)
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    held = _HeldBodies(owner_app, gate)
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=held), base_url="http://test"
        ) as owned,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(owned)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await owned.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await _notified(owner.notify_acquired, space["id"])
        # A read that is still waiting for its body, inside the grace period: it reads the store.
        slow_read = asyncio.create_task(
            owned.post(
                base,
                json=_rpc(space, "get", id=record["id"]),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await held.entered.wait()  # admitted, and waiting for its body
        offset[0] += 46  # the grace period is over; the RPC in flight is still unclassified

        async def get() -> dict:
            read = await owned.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            return read.json()["result"]["value"]

        async def written_elsewhere(title: str, version: str, operation: str) -> str:
            replaced = await other.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=version,
                    value={"title": title},
                    operation_id=operation,
                ),
                headers=_as(ALICE),
            )
            return replaced.json()["result"]["version"]

        # Barred: a write behind the owner's back is read from the store.
        await get()
        v2 = await written_elsewhere("v2", record["version"], "r2")
        while_barred = await get()
        # Its body arrives and shows a read, which is then held at its store read.
        hold["armed"] = True
        gate.set()
        assert await asyncio.to_thread(reading.wait, 10)
        try:
            # Cached serving has resumed: a later write behind the owner's back is not seen
            # until the owner's cache entry is dropped or expires.
            await get()  # fills the cache with v2
            await written_elsewhere("v3", v2, "r3")
            cached = await get()
        finally:
            finish_reading.set()
        assert (await slow_read).status_code == 200

    assert while_barred == {"title": "v2"}
    assert cached == {"title": "v2"}


async def test_a_warm_list_and_get_read_no_setup_or_data_files(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Once warm, a list and a get open no files and scan no directories under the space store.
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache")
    )
    opened, scanned = record_file_access(monkeypatch, tmp_path, binary_reads_only=True)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        created = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record_id = created.json()["result"]["id"]
        for method, params in (("list", {}), ("get", {"id": record_id})):
            await client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, method, **params),
                headers=_as(ALICE),
            )

        opened.clear()
        scanned.clear()
        listed = await client.post(
            f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
        )
        fetched = await client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "get", id=record_id),
            headers=_as(ALICE),
        )

    assert [item["id"] for item in listed.json()["result"]["items"]] == [record_id]
    assert fetched.json()["result"]["value"] == {"title": "Ship"}
    assert opened == []
    assert scanned == []


async def test_an_old_catch_up_does_not_end_a_newer_acquisitions_grace_period(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    # Only the router's clock moves; the write deadline keeps real time.
    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        # Both workers are blocked, so the first catch-up queues instead of running.
        executor = _ObservedPool(max_workers=2)
        release = threading.Event()
        loop = asyncio.get_running_loop()
        loop.set_default_executor(executor)
        executor.submit(release.wait, 10)
        executor.submit(release.wait, 10)
        await _notified(owner.notify_acquired, space["id"])
        offset[0] += 46
        catching = asyncio.create_task(
            client.post(base, json=_rpc(space, "list"), headers=_as(ALICE))
        )
        # The first catch-up is queued behind the two blocked workers, and nothing else is queued.
        await executor.wait_for_one_queued()
        assert executor.queued() == 1
        # The space is lost and taken again while the first catch-up is still queued.
        await _notified(owner.notify_lost, space["id"])
        await _notified(owner.notify_acquired, space["id"])
        release.set()
        await catching

        # Still inside the newer acquisition's grace period: the owner reads the store.
        first = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert first.json()["result"]["value"] == {"title": "v1"}
        replaced = await other.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r2",
            ),
            headers=_as(ALICE),
        )
        assert replaced.status_code == 200, replaced.text
        second = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert second.json()["result"]["value"] == {"title": "v2"}
    executor.shutdown(wait=True)


async def test_nothing_read_during_the_flag_warm_up_is_served_once_it_is_over(
    stores: SimpleNamespace, tmp_path: Path, rollout_clock: list[float]
) -> None:

    offset = rollout_clock
    owner_app = _app(stores, tmp_path, features="spaces,space_owner_cache")
    other_app = _app(stores, tmp_path, features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space, base, record = await _published_record(client)
        # Read during the warm-up: must go to the store, and must leave nothing to be served later.
        during = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert during.json()["result"]["value"] == {"title": "v1"}
        replaced = await _replace(other, space, record, record["version"], "v2", "r2")
        assert replaced.status_code == 200, replaced.text

        offset[0] += 301
        after = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert after.json()["result"]["value"] == {"title": "v2"}


async def test_a_cache_from_before_a_flag_off_period_is_not_served_after_it_is_on_again(
    stores: SimpleNamespace, tmp_path: Path, rollout_clock: list[float]
) -> None:
    owner = _Ownership(True)
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    elsewhere_app = _app(stores, tmp_path / "elsewhere", features="spaces")
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=elsewhere_app), base_url="http://test"
        ) as elsewhere,
    ):
        space, base, record = await _published_record(client)
        rollout_clock[0] += 301
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        app.state.feature_flags = off
        # Written while the feature is off, so the cache is not involved in this write.
        replaced = await _replace(client, space, record, record["version"], "v2", "r1")
        assert replaced.status_code == 200, replaced.text
        app.state.feature_flags = on
        fetched = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert fetched.json()["result"]["value"] == {"title": "v2"}

        # Re-enabled during the drain. The first request after re-enable is a read this replica
        # does not own: it must be refused, not served from the cache from before the off period.
        app.state.feature_flags = off
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        app.state.feature_flags = on
        owner.answer = False
        refused_read = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert refused_read.status_code == 400, refused_read.text
        assert refused_read.json()["error"]["code"] == "wrong_replica"

        owner.answer = None
        unknown_write = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=fetched.json()["result"]["version"],
                value={"title": "v3"},
                operation_id="r3",
            ),
            headers=_as(ALICE),
        )
        assert unknown_write.status_code == 503, unknown_write.text
        assert unknown_write.json()["error"]["details"]["retryable"] is True
        owner.answer = True

        # Re-enabled during a drain once more, with the whole-cache reset that the first request
        # after it starts queued behind a busy worker. The warm-up ends while the
        # reset still waits, so only that reset prevents a stale cache hit. The first
        # request is cancelled while its reset waits; once the reset runs, the cache serves again.
        other, other_base, other_record = await _published_record(client)
        rollout_clock[0] += 301
        get_other = _rpc(other, "get", id=other_record["id"])
        await client.post(other_base, json=get_other, headers=_as(ALICE))  # cached
        app.state.feature_flags = off
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        written = await _replace(
            elsewhere, other, other_record, other_record["version"], "written meanwhile", "w1"
        )
        assert written.status_code == 200, written.text
        app.state.feature_flags = on
        loop = asyncio.get_running_loop()
        # One worker, occupied: the reset's job queues behind the blocker.
        held = _ObservedPool(max_workers=1)
        release_blocker = threading.Event()
        try:
            loop.set_default_executor(held)
            blocker_running = threading.Event()
            held.submit(lambda: (blocker_running.set(), release_blocker.wait(10)))
            assert blocker_running.wait(10)
            first = asyncio.create_task(
                client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            )
            await held.wait_for_one_queued()
            # Later jobs run at once on another executor; the reset still waits for its worker.
            loop.set_default_executor(ThreadPoolExecutor(max_workers=4))
            rollout_clock[0] += 301
            concurrent = await client.post(other_base, json=get_other, headers=_as(ALICE))
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            assert held.queued() == 1
            release_blocker.set()
            # One FIFO worker: once this job runs, the reset ran and its report reached the loop.
            await loop.run_in_executor(held, lambda: None)

            warmed = await client.post(other_base, json=get_other, headers=_as(ALICE))
            rewritten = await _replace(
                elsewhere,
                other,
                other_record,
                written.json()["result"]["version"],
                "written after",
                "w2",
            )
            assert rewritten.status_code == 200, rewritten.text
            cached = await client.post(other_base, json=get_other, headers=_as(ALICE))
        finally:
            release_blocker.set()
            held.shutdown(wait=True)
    assert concurrent.json()["result"]["value"] == {"title": "written meanwhile"}
    assert warmed.json()["result"]["value"] == {"title": "written meanwhile"}
    # Served from what the owner cached after the reset, not the store's newer value.
    assert cached.json()["result"]["value"] == {"title": "written meanwhile"}


async def _published_record(client: httpx.AsyncClient) -> tuple[dict, str, dict]:
    """A published space with one record, v1, created through *client*: the space, its RPC
    path and the record."""
    space = await _published(client)
    base = f"/v1/spaces/{space['id']}/rpc"
    created = await client.post(
        base,
        json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
        headers=_as(ALICE),
    )
    assert created.status_code == 200, created.text
    return space, base, created.json()["result"]


async def _replace(
    client: httpx.AsyncClient, space: dict, record: dict, version: str, title: str, operation: str
) -> httpx.Response:
    """Replace *record*, at *version*, with ``{"title": title}`` through *client*."""
    return await client.post(
        f"/v1/spaces/{space['id']}/rpc",
        json=_rpc(
            space,
            "replace",
            id=record["id"],
            if_version=version,
            value={"title": title},
            operation_id=operation,
        ),
        headers=_as(ALICE),
    )


async def _cached_then_written_elsewhere(
    owner: httpx.AsyncClient, other: httpx.AsyncClient
) -> tuple[dict, str, str]:
    """Create a record through the owner, read it once so the owner may cache it, and then
    replace it through *other* (a writer that bypasses the owner). Returns the space, the
    record ID and the space's RPC path."""
    space, base, record = await _published_record(owner)
    await owner.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
    await _replace(other, space, record, record["version"], "v2", "r2")
    return space, record["id"], base


@pytest.mark.parametrize(
    ("provider", "seen"),
    [
        ("default-unattested", "v2"),
        ("custom-without-an-epoch", "v2"),
        ("attested-over-a-store-without-the-fence", "v2"),
    ],
)
async def test_the_owner_cache_serves_only_when_the_provider_attests_the_write_fence(
    stores: SimpleNamespace, tmp_path: Path, provider: str, seen: str
) -> None:
    # The flag alone is not enough: the default provider caches only when the operator attests,
    # and a provider that gives no cache epoch, so cannot tell a write made while this replica
    # was off, is read through the store. A store whose writes skip the fence (the volume store,
    # over the fake Files API) is never served cached, whatever the provider attests. (The
    # attested default caching: the warm list and get test; a zero epoch: the ownership journey.)
    from tests.stores import fake_databricks_files

    choice: dict[str, Any] = {"single_process": provider != "default-unattested"}
    if provider == "custom-without-an-epoch":
        choice = {"ownership": _Ownership(True, epoch=None)}
    volume = None
    if provider == "attested-over-a-store-without-the-fence":
        volume, _, _ = fake_databricks_files.make_volume_space_store(maintain=False)
        fake_databricks_files.OPEN_STORES.remove(volume)  # closed below
        stores = SimpleNamespace(**{**vars(stores), "spaces": volume})
    owner_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache", **choice)
    other_app = _app(stores, tmp_path / "other", features="spaces")
    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
            ) as owned,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=other_app), base_url="http://test"
            ) as other,
        ):
            space, record_id, base = await _cached_then_written_elsewhere(owned, other)
            answer = await owned.post(
                base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE)
            )
    finally:
        if volume is not None:
            volume.close()

    # Served from the owner's cache (the stale value) only when the write fence was attested.
    assert answer.json()["result"]["value"] == {"title": seen}


class _UnknownFor(_Ownership):
    """Owns every space but those in ``unknown``, whose ownership it cannot tell."""

    def __init__(self) -> None:
        super().__init__(True, attested=True)
        self.unknown: set[str] = set()

    def owns(self, space_id: str) -> bool | None:
        self.asked.append(space_id)
        return None if space_id in self.unknown else self.answer


@pytest.mark.parametrize("first_after_return", ["a-read", "a-refused-write"])
async def test_withdrawn_attestation_stops_cached_serving_until_a_warm_up_after_it_returns(
    stores: SimpleNamespace,
    tmp_path: Path,
    rollout_clock: list[float],
    first_after_return: str,
) -> None:
    # Only the router clock advances, so the drop when attestation returns
    # keeps a space nobody read while it was withdrawn from serving its old value. The first
    # request after it returns may be a write refused because its own space's owner is unknown:
    # the drop it carries still runs, with the epoch unchanged and with a higher one.
    offset = rollout_clock
    owner = _UnknownFor()
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as owned,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        spaces = {
            "read": await _published(owned),
            "untouched": await _published(owned),
            "unknown": await _published(owned),
        }
        offset[0] += 301  # the first warm-up is over
        records: dict[str, dict] = {}
        for which, space in spaces.items():
            created = await owned.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
                headers=_as(ALICE),
            )
            records[which] = created.json()["result"]

        async def read(which: str = "read") -> dict:
            space, record = spaces[which], records[which]
            got = await owned.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "get", id=record["id"]),
                headers=_as(ALICE),
            )
            return got.json()["result"]["value"]

        async def write_elsewhere(title: str, which: str = "read") -> None:
            space, record = spaces[which], records[which]
            replaced = await other.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": title},
                    operation_id=title,
                ),
                headers=_as(ALICE),
            )
            assert replaced.status_code == 200, replaced.text
            record["version"] = replaced.json()["result"]["version"]

        async def first_request_after_return() -> None:
            if first_after_return == "a-read":
                return
            unknown = spaces["unknown"]["id"]
            owner.unknown.add(unknown)
            refused = await owned.patch(
                f"/v1/spaces/{unknown}", json={"name": "Renamed"}, headers=_as(ALICE)
            )
            owner.unknown.discard(unknown)
            assert refused.status_code == 503, refused.text
            assert refused.json()["error"]["details"]["reason"] == "ownership_unknown"

        await read()  # the owner caches v1 of both spaces
        await read("untouched")
        await write_elsewhere("v2")
        assert await read() == {"title": "v1"}  # served from the cache
        owner.attested = False
        assert await read() == {"title": "v2"}  # withdrawn: read from the store
        await write_elsewhere("u2", "untouched")  # a write the owner never sees
        owner.attested = True  # attestation returns and restarts the warm-up
        await first_request_after_return()
        assert await read() == {"title": "v2"}
        await write_elsewhere("v3")
        assert await read() == {"title": "v3"}  # still uncached during the warm-up
        offset[0] += 301  # the restarted warm-up is over
        assert await read() == {"title": "v3"}  # cached again from here
        await write_elsewhere("v4")
        assert await read() == {"title": "v3"}
        # Cached before the withdrawal, well within its max age, and never read since: dropped
        # when attestation returned, so the write made meanwhile is seen.
        assert await read("untouched") == {"title": "u2"}

        # Withdrawn and restored while no request reached the owner, so it never saw the
        # withdrawal: the provider reports a new epoch before it attests again, and the first read
        # after it sees what an unfenced writer stored meanwhile; the warm-up starts over.
        assert await read() == {"title": "v3"}  # still cached, though the store holds v4
        owner.attested = False
        await write_elsewhere("v5")
        owner.epoch += 1
        owner.attested = True
        await first_request_after_return()
        assert await read() == {"title": "v5"}
        await write_elsewhere("v6")
        assert await read() == {"title": "v6"}  # uncached during the new warm-up
        offset[0] += 301
        assert await read() == {"title": "v6"}
        await write_elsewhere("v7")
        assert await read() == {"title": "v6"}  # cached once it is over


async def test_a_request_for_one_space_reads_and_repairs_no_other_owner_s_space(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Replica A owns S and replica B owns T. A request A admits for S lists the session's spaces,
    # T among them: A reads T from the store each time, so T's owner's rename is seen at once,
    # and a repair T's settings need is left to T's owner rather than made under S's fence.
    class _OwnsSome(_Ownership):
        def __init__(self) -> None:
            super().__init__(True)
            self.owned: set[str] | None = None  # every space until the test assigns them

        def owns(self, space_id: str) -> bool | None:
            self.asked.append(space_id)
            return self.owned is None or space_id in self.owned

    real_replace, real_link = os.replace, os.link
    failing = {"on": False}
    written: list[str] = []

    def replace(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
        if failing["on"] and posix_path(target).endswith("/space.json"):
            failing["on"] = False
            raise OSError("synthetic failure writing the metadata")
        written.append(os.fspath(target))
        real_replace(source, target, *args, **keywords)

    def link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
        written.append(os.fspath(target))
        real_link(source, target, *args, **keywords)

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "link", link)
    a_owner, b_owner = _OwnsSome(), _OwnsSome()
    app_a = _app(stores, tmp_path / "a", features="spaces,space_owner_cache", ownership=a_owner)
    app_b = _app(stores, tmp_path / "b", features="spaces,space_owner_cache", ownership=b_owner)
    session = spaces_routes_tests._own_session(stores, ALICE)
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://test") as a,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app_b), base_url="http://test") as b,
    ):
        s_space, t_space = await _published(a), await _published(b)
        a_owner.owned, b_owner.owned = {s_space["id"]}, {t_space["id"]}
        link_t = await b.put(
            f"/v1/spaces/{t_space['id']}/sessions/{session}",
            json={"linked": True},
            headers=_as(ALICE),
        )
        assert link_t.status_code == 200, link_t.text

        async def names_through_s() -> dict[str, str]:
            listed = await a.put(
                f"/v1/spaces/{s_space['id']}/sessions/{session}",
                json={"linked": True},
                headers=_as(ALICE),
            )
            assert listed.status_code == 200, listed.text
            return {item["id"]: item["name"] for item in listed.json()["items"]}

        await names_through_s()  # a replica that cached T would now hold its name
        renamed = await b.patch(
            f"/v1/spaces/{t_space['id']}",
            json={"name": "Renamed by T's owner"},
            headers=_as(ALICE),
        )
        assert renamed.status_code == 200, renamed.text
        after_rename = await names_through_s()

        # T's owner's next rename writes its settings, then fails writing the metadata: T's
        # settings now need the repair a read makes.
        failing["on"] = True
        with pytest.raises(OSError):
            await b.patch(
                f"/v1/spaces/{t_space['id']}", json={"name": "Half done"}, headers=_as(ALICE)
            )
        written.clear()
        unrepaired = await names_through_s()
        written_through_s = [path for path in written if t_space["id"] in path]
        repaired_by_its_owner = await b.get(f"/v1/spaces/{t_space['id']}", headers=_as(ALICE))

    assert after_rename[t_space["id"]] == "Renamed by T's owner"
    assert unrepaired[t_space["id"]] == "Renamed by T's owner"  # the name T's metadata holds
    assert written_through_s == []  # nothing of T was written under S's fence
    assert repaired_by_its_owner.json()["name"] == "Renamed by T's owner"


async def test_turning_the_cache_off_keeps_fencing_writes_through_the_drain(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Drain outcomes: while draining, writes stay fenced by ownership, so an unknown owner's write
    # is refused; once the drain completes the feature is off and that same write is accepted.
    offset = _shifted_clock(monkeypatch)  # the drain lasts its default 300 s
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space, base, record = await _published_record(client)
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

        def replace(version: str, value: str, operation_id: str) -> Any:
            return _replace(client, space, record, version, value, operation_id)

        app.state.feature_flags = off  # the drain starts with the first request that sees it
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
        owner.answer = None
        during_refused = await replace(record["version"], "unknown", "d1")
        assert during_refused.status_code == 503, during_refused.text
        assert during_refused.json()["error"]["details"]["reason"] == "ownership_unknown"
        owner.answer = True
        during_accepted = await replace(record["version"], "v2", "d2")
        assert during_accepted.status_code == 200, during_accepted.text

        offset[0] += 301  # the drain completes: the epoch goes to 0
        owner.answer = None
        after = await replace(during_accepted.json()["result"]["version"], "v3", "d3")
        assert after.status_code == 200, after.text
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        app.state.feature_flags = on

    assert readback.json()["result"]["value"] == {"title": "v3"}


async def test_an_ownership_loss_during_a_drain_refuses_the_accepted_write(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While the cache drains, a write runs under the ownership fence. Ownership is lost after the
    # write has staged its file and before its commit: the commit is refused and nothing is stored.
    owner = _Ownership(True)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    losing = {"armed": False}
    real_fdopen = os.fdopen

    def fdopen_then_lose_ownership(fd, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        # The staged file is written through this open, and the fence is checked only after it:
        # ownership is lost during the staging, before the commit.
        if losing["armed"] and "w" in mode:
            losing["armed"] = False
            owner.answer = None
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(os, "fdopen", fdopen_then_lose_ownership)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]

        app.state.feature_flags = off
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # drain
        losing["armed"] = True
        refused = await client.post(
            base,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "v2"},
                operation_id="r1",
            ),
            headers=_as(ALICE),
        )
        owner.answer = True
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["details"]["reason"] == "ownership_unknown"
    assert readback.json()["result"]["value"] == {"title": "v1"}


class _HeldBodies:
    """An ASGI app whose marked requests (``X-Delay-Body``) deliver their body only after *gate*
    is set, as a slow client's upload would: the request is admitted before its body arrives."""

    def __init__(self, app: Any, gate: asyncio.Event) -> None:
        self.app = app
        self.gate = gate
        # Set once a held request was admitted and its handler started receiving the body.
        self.entered = asyncio.Event()

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope["type"] == "http" and any(
            name == b"x-delay-body" for name, _ in scope["headers"]
        ):

            async def held_receive() -> dict:
                self.entered.set()
                await self.gate.wait()
                return await receive()

            await self.app(scope, held_receive, send)
            return
        await self.app(scope, receive, send)


@pytest.mark.parametrize("flag_off", ["before-the-body", "during-admission"])
async def test_a_write_admitted_as_owner_is_refused_after_ownership_becomes_unknown(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag_off: str
) -> None:
    # The former owner admits a replace, then its body stalls. Ownership is lost (unknown), the
    # successor acquires the space and serves it past its grace period, and the body completes.
    # The write must be refused, and the successor must read the stored record, not its own cache.
    # The flag turns off before the body completes, or during the admission itself, after its
    # first reading: either way the admitted write keeps its fence.

    offset = _shifted_clock(monkeypatch)
    gate = asyncio.Event()
    former_owner = _Ownership(True)
    successor_owner = _Ownership(True)
    former_app = _app(
        stores, tmp_path / "former", features="spaces,space_owner_cache", ownership=former_owner
    )
    successor_app = _app(
        stores,
        tmp_path / "successor",
        features="spaces,space_owner_cache",
        ownership=successor_owner,
    )
    stored_app = _app(stores, tmp_path / "stored", features="spaces")
    held = _HeldBodies(former_app, gate)
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=held),
            base_url="http://test",
        ) as former,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=successor_app), base_url="http://test"
        ) as successor,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=stored_app), base_url="http://test"
        ) as stored,
    ):
        space = await _published(former)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await former.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]

        off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
        if flag_off == "during-admission":
            # The admission reads the flag, then asks the provider for its attestation: the flag
            # is turned off at that moment, after the reading, as a live flag change lands.
            former_owner.at_next_fence_check = lambda: setattr(
                former_app.state, "feature_flags", off
            )
        write = asyncio.create_task(
            former.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await held.entered.wait()
        await _notified(former_owner.notify_lost, space["id"])
        former_owner.answer = None
        await _notified(successor_owner.notify_acquired, space["id"])
        offset[0] += 46
        assert (
            await successor.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
        ).status_code == 200
        # The feature is off before the body completes, with no request in between.
        former_app.state.feature_flags = off
        gate.set()
        refused = await write
        assert refused.status_code == 503, refused.text
        # The loss retired the generation the write was admitted under, so it is refused as
        # moved, retryably, before its now unknown ownership is even asked.
        assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
        details = refused.json()["error"]["details"]
        assert details["retryable"] is True and details["reason"] == "moved"
        assert _ROUTING_KEY.fullmatch(details["routing_key"])  # where the retry goes
        read = await successor.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        truth = await stored.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert truth.json()["result"]["value"] == {"title": "v1"}
    assert read.json()["result"]["value"] == {"title": "v1"}


@pytest.mark.parametrize(
    ("write", "admitted"),
    [
        ("rpc-replace", "with-the-feature-on"),
        ("rpc-replace", "with-the-feature-on-unattested"),
        ("space-create", "with-the-feature-on"),
        ("template-use", "first-after-it-turns-off"),
    ],
)
async def test_a_delayed_body_uses_up_the_deadline_the_write_was_admitted_with(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    write: str,
    admitted: str,
) -> None:
    # The deadline starts at admission, including creates and requests that start the drain.
    from omnigent.stores.space_store import deadline as deadline_module

    real_monotonic = time.monotonic
    late = [0.0]
    # The write deadline's clock: moved past the deadline while the body is held.
    monkeypatch.setattr(
        deadline_module, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + late[0])
    )
    gate = asyncio.Event()
    owner = _Ownership(True, attested=admitted != "with-the-feature-on-unattested")
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    held = _HeldBodies(app, gate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=held), base_url="http://test"
    ) as client:
        space = await _published(client, as_template=write == "template-use")
        base = f"/v1/spaces/{space['id']}/rpc"
        record: dict = {}
        if write == "rpc-replace":
            created = await client.post(
                base,
                json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
                headers=_as(ALICE),
            )
            record = created.json()["result"]
            path, body = (
                base,
                _rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
            )
        elif write == "space-create":
            path, body = "/v1/spaces", {"name": "Late"}
        else:
            path, body = f"/v1/spaces/templates/{space['template_id']}/use", {}
        listed_before = await client.get("/v1/spaces", headers=_as(ALICE))
        if admitted == "first-after-it-turns-off":
            app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
        request = asyncio.create_task(
            client.post(path, json=body, headers={**_as(ALICE), "X-Delay-Body": "1"})
        )
        await held.entered.wait()
        late[0] += 60  # past the deadline, measured from admission, before the body arrives
        gate.set()
        refused = await request
        listed_after = await client.get("/v1/spaces", headers=_as(ALICE))
        readback = (
            await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            if write == "rpc-replace"
            else None
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    # Nothing was created, and an existing record kept its value.
    ids = [
        [item["id"] for item in listed.json()["items"]] for listed in (listed_before, listed_after)
    ]
    assert ids[0] == ids[1]
    if readback is not None:
        assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_a_space_made_by_a_copy_reads_as_made_once_its_request_answers(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The new space is listed before its publication commits, so a read meanwhile can cache it
    # unpublished. Once the request that makes it has answered, a read agrees with that answer
    # at once, without waiting for the cached entry's max age.
    real_link = os.link
    armed = {"on": False}
    holding, release = threading.Event(), threading.Event()

    def held_link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
        if armed["on"] and "/state/publication/current/" in posix_path(target):
            armed["on"] = False
            holding.set()  # the new space's publication commit is held at the filesystem
            release.wait(10)
        real_link(source, target, *args, **keywords)

    monkeypatch.setattr(os, "link", held_link)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        source = await _published(client)
        path = f"/v1/spaces/{source['id']}/copy"
        listed = await client.get("/v1/spaces", headers=_as(ALICE))
        before = {item["id"] for item in listed.json()["items"]}
        armed["on"] = True
        making = asyncio.create_task(client.post(path, json={}, headers=_as(ALICE)))
        try:
            assert await asyncio.to_thread(holding.wait, 10)
            listed = await client.get("/v1/spaces", headers=_as(ALICE))
            [made_id] = {item["id"] for item in listed.json()["items"]} - before
            while_made = await client.get(f"/v1/spaces/{made_id}", headers=_as(ALICE))
        finally:
            release.set()
        made = await making
        after = await client.get(f"/v1/spaces/{made_id}", headers=_as(ALICE))

    assert made.status_code == 201, made.text
    assert while_made.json()["published_revision"] is None  # read, and cached, while made
    assert made.json()["published_revision"] is not None
    assert after.json()["published_revision"] == made.json()["published_revision"]


async def test_requests_for_many_spaces_leave_no_ownership_state_behind(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # Unauthenticated, nonexistent, another store's and malformed space IDs pass the owner gate
    # on every request; what the gate keeps for them must end with each request, so callers
    # cannot grow it: its bookkeeping is as it was before them.
    app = _app(stores, tmp_path, features="spaces,space_owner_cache")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:

        async def over_http(indexes: Iterable[int]) -> None:
            # Each is admitted by the gate, then refused; the route ends what it admitted.
            for index in indexes:
                space_id = f"{index:064x}"  # the longest space ID a store may use
                assert (await client.get(f"/v1/spaces/{space_id}")).status_code == 401
                missing = await client.get(f"/v1/spaces/{space_id}", headers=_as(ALICE))
                assert missing.status_code == 404
            for malformed in ("x0", "X0"):
                refused = await client.get(f"/v1/spaces/{malformed}", headers=_as(ALICE))
                assert refused.status_code == 404

        await over_http(range(50))  # past the first requests' one-off setup
        before = _gate_bookkeeping(app)
        await over_http(range(1000, 1400))
        after_http = _gate_bookkeeping(app)

    assert {"ownership_stamps", "fenced_requests", "uncached_requests"} <= before.keys(), before
    assert after_http == before


@pytest.mark.parametrize(
    "admitted", ["before-the-notification", "while-it-is-stalled", "queued-at-its-fence"]
)
async def test_a_notifier_stalled_part_way_leaves_the_loop_serving_and_the_fence_closed(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admitted: str
) -> None:
    # A loss notification stalls on its own thread after it has stamped the space and before
    # its change is queued. The event loop never waits on it: a read of the space is served at
    # once. A write admitted before the notification is refused by its fence while it is still
    # stalled; one admitted during the stall, so holding its stamp, is refused once the loss is
    # applied, though the provider still answers that it owns the space. With
    # "queued-at-its-fence", that write's fence is checked once the loss is queued and before
    # the loop applies it: only the queued change refuses it.
    import sys

    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)  # one worker: a job behind it runs after it
    loop.set_default_executor(executor)
    paused, write_resume = threading.Event(), threading.Event()
    record_id: list[str] = []
    real_open = io.open

    def pause_in_the_write(file: Any, *args: Any, **kwargs: Any) -> Any:
        # The write's own worker reads the record before its fence: hold it there once.
        if record_id and record_id[0] in str(file) and not paused.is_set():
            paused.set()
            write_resume.wait(10)
        return real_open(file, *args, **kwargs)

    gate = asyncio.Event()
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    plain_app = _app(stores, tmp_path / "plain", features="spaces")
    held = _HeldBodies(app, gate)
    stalled, resume = threading.Event(), threading.Event()

    def pause_before_queueing(frame: Any, event: str, _arg: Any) -> None:
        # A debugger-style pause on the notifying thread only: the routes' own code runs
        # unchanged, and the thread stops as it enters the call that queues its change.
        if (
            event == "call"
            and frame.f_code.co_name == "_post"
            and frame.f_code.co_filename.endswith(os.path.join("omnigent", "server", "spaces.py"))
        ):
            stalled.set()
            resume.wait(10)

    def notify_lost(space_id: str) -> None:
        sys.settrace(pause_before_queueing)
        try:
            owner.notify_lost(space_id)
        finally:
            sys.settrace(None)

    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=held), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=plain_app), base_url="http://test"
        ) as uncached,
    ):
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]

        def delayed_write() -> asyncio.Task:
            return asyncio.create_task(
                client.post(
                    base,
                    json=_rpc(
                        space,
                        "replace",
                        id=record["id"],
                        if_version=record["version"],
                        value={"title": "v2"},
                        operation_id="r2",
                    ),
                    headers={**_as(ALICE), "X-Delay-Body": "1"},
                )
            )

        notifier = threading.Thread(target=notify_lost, args=(space["id"],))
        try:
            if admitted == "before-the-notification":
                write = delayed_write()
                await held.entered.wait()
                notifier.start()
                await _reached(stalled, write)
            else:
                notifier.start()
                assert await asyncio.to_thread(stalled.wait, 10)
                write = delayed_write()
                await held.entered.wait()
            served = await asyncio.wait_for(
                client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE)), timeout=5
            )
            if admitted == "while-it-is-stalled":
                resume.set()
                await asyncio.to_thread(notifier.join, 10)
                # A request for the space applies its queued change: the loss is applied now.
                await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
            elif admitted == "queued-at-its-fence":
                monkeypatch.setattr(io, "open", pause_in_the_write)
                record_id.append(record["id"])
                gate.set()
                await _reached(paused, write)  # bounded; a write failing first raises here

                def hold_the_loop() -> None:
                    # On the event loop thread: no queued change is applied until this returns.
                    resume.set()
                    notifier.join(10)  # the loss is queued
                    write_resume.set()  # the write goes on to its fence
                    executor.submit(lambda: None).result(timeout=10)  # and has finished

                loop.call_soon(hold_the_loop)
            gate.set()
            refused = await asyncio.wait_for(write, timeout=10)
        finally:
            resume.set()
            write_resume.set()
            gate.set()
            notifier.join(10)  # the per-test loop shuts its default executor down at the end
        readback = await uncached.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert served.status_code == 200
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_a_write_admitted_before_a_reacquisition_is_refused_after_it(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # Ownership is lost and taken back while the body is still to arrive: the write was admitted
    # under the earlier acquisition, so it is refused even though ownership is confirmed now. A
    # loss alone is the unknown-owner test's; a change still queued when the write reaches its
    # fence is the stalled-notifier test's.
    gate = asyncio.Event()
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    held = _HeldBodies(app, gate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=held), base_url="http://test"
    ) as client:
        space, base, record = await _published_record(client)
        write = asyncio.create_task(
            client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers={**_as(ALICE), "X-Delay-Body": "1"},
            )
        )
        await held.entered.wait()
        await _notified(owner.notify_lost, space["id"])
        await _notified(owner.notify_acquired, space["id"])
        gate.set()
        refused = await write
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


@pytest.mark.parametrize("write", ["fails-on-a-stale-version", "commits"])
async def test_repeated_cancellation_of_an_uncached_request_still_lets_cached_serving_resume(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, write: str
) -> None:
    # An uncached write stalls in the store and is cancelled twice while it settles. Its count must
    # still be released, so once the grace period is over the owner serves from its cache again.
    # With a stale version it fails once it settles, committing nothing; with the current one it
    # commits once it settles, and the owner then serves what it committed.

    offset = _shifted_clock(monkeypatch)
    stalled = threading.Event()
    release = threading.Event()
    stalling = {"on": False}
    real_open = io.open

    def open_stalls_once(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        # The first data-file read after the stall starts is held before the store opens the file.
        if stalling["on"] and "b" in mode and "/data/" in posix_path(file):
            stalling["on"] = False
            stalled.set()
            release.wait(10)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", open_stalls_once)
    owner = _Ownership(True)
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as client,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space, base, record = await _published_record(client)
        await _notified(owner.notify_acquired, space["id"])  # grace period: this read is uncached

        stalling["on"] = True
        reading = asyncio.create_task(
            client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version="stale-version" if write != "commits" else record["version"],
                    value={"title": "committed while cancelled"},
                    operation_id="stale",
                ),
                headers=_as(ALICE),
            )
        )
        loop = asyncio.get_running_loop()
        unobserved: list[dict] = []
        previous_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: unobserved.append(context))
        try:
            await _reached(stalled, reading)  # the write is stalled in the store
            assert reading.cancel()

            def finish_tasks() -> list[asyncio.Task[Any]]:
                return [
                    task
                    for task in asyncio.all_tasks()
                    if getattr(task.get_coro(), "__name__", None) == "_finish_request"
                ]

            await poll_until_async(lambda: bool(finish_tasks()), timeout_s=5, interval_s=0.01)
            [finishing] = finish_tasks()
            assert not reading.done()
            assert reading.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(reading, 5)
            assert not finishing.done()
            release.set()
            await asyncio.wait_for(asyncio.shield(finishing), 10)
            gc.collect()  # an unretrieved worker failure is reported when its task is freed
        finally:
            release.set()
            loop.set_exception_handler(previous_handler)
        # The worker's failure was retrieved while the cancelled request settled.
        assert [context.get("message") for context in unobserved] == []

        offset[0] += 46  # grace over: the owner serves from its cache again
        first = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        current = first.json()["result"]
        replaced = await _replace(other, space, record, current["version"], "v2", "r2")
        assert replaced.status_code == 200, replaced.text
        second = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    seen = {"title": "committed while cancelled"} if write == "commits" else {"title": "v1"}
    assert first.json()["result"]["value"] == seen
    # Served from the owner's cache: the value written behind its back is not yet seen.
    assert second.json()["result"]["value"] == seen


def _create(
    client: TestClient, space: dict, title: str, operation: str, collection: str = "cards"
) -> dict:
    response = client.post(
        f"/v1/spaces/{space['id']}/rpc",
        json=_rpc(
            space, "create", collection=collection, value={"title": title}, operation_id=operation
        ),
        headers=_as(ALICE),
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


def _statement_values(parameters: Any) -> list[str]:
    """A statement's bound parameter values as text, however the driver passes them."""
    if isinstance(parameters, dict):
        return [str(value) for value in parameters.values()]
    return [str(value) for value in parameters or ()]


def _failing_lookups(listen: Callable[[Any], None], user: str) -> dict[str, str | None]:
    """Arm a database failure for *user*'s account lookup, at the statement boundary; the
    returned control disarms it. The failing statement is the one that probes that user's
    account row, so the store's own logic still runs to it."""
    broken: dict[str, str | None] = {"user": user}

    def fail_that_users_row(conn, cursor, statement, parameters, context, executemany):
        if broken["user"] is None or not statement.lstrip().upper().startswith("SELECT"):
            return
        if broken["user"] in _statement_values(parameters):
            raise OSError("account lookup unavailable")

    listen(fail_that_users_row)
    return broken


def _grant_read(client: TestClient, space: dict, user: str) -> None:

    granted = client.put(
        f"/v1/spaces/{space['id']}/permissions",
        json={"user_id": user, "level": LEVEL_READ},
        headers=_as(ALICE),
    )
    assert granted.status_code == 200, granted.text


@contextlib.contextmanager
def _publish_held_after_its_commit(
    client: TestClient, space: dict, body: dict, monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[Any]]:
    """Publish on a thread, held at the filesystem right after the link that commits the
    publication: the new publication is visible before the store's create returns, so before
    anything the publish runs after that create. Yields the list the publish's answer lands in
    once the hold is released, as the block ends."""
    committed, held, release = threading.Event(), threading.Event(), threading.Event()
    real_link, real_unlink = os.link, os.unlink

    def committing_link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
        real_link(source, target, *args, **keywords)
        if "/state/publication/current/" in posix_path(target):
            committed.set()

    def held_unlink(path: Any, *args: Any, **keywords: Any) -> None:
        # The publication's temp file is removed right after the link that committed it.
        if committed.is_set() and not held.is_set():
            held.set()
            release.wait(10)
        real_unlink(path, *args, **keywords)

    monkeypatch.setattr(os, "link", committing_link)
    monkeypatch.setattr(os, "unlink", held_unlink)
    answers: list[Any] = []
    publisher = threading.Thread(
        target=lambda: answers.append(
            client.post(f"/v1/spaces/{space['id']}/publish", json=body, headers=_as(ALICE))
        )
    )
    publisher.start()
    try:
        assert held.wait(10)
        yield answers
    finally:
        release.set()
        publisher.join(10)
        monkeypatch.setattr(os, "link", real_link)
        monkeypatch.setattr(os, "unlink", real_unlink)


@contextlib.contextmanager
def _one_loop_client(
    stores: SimpleNamespace, tmp_path: Path, **overrides: Any
) -> Iterator[TestClient]:
    """A test client whose requests and websockets share one loop, as one server serves them."""
    import anyio

    with anyio.from_thread.start_blocking_portal() as portal:
        client = TestClient(_app(stores, tmp_path, **overrides))
        client.portal = portal
        yield client


def _published_sync(
    client: TestClient,
    schema: dict | None = None,
    scopes: dict | None = None,
    html: str = "<main>Board</main>",
    defaults: dict | None = None,
) -> dict:
    created = client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
    assert created.status_code == 201, created.text
    space = created.json()
    revision = client.post(
        f"/v1/spaces/{space['id']}/revisions",
        json={
            "html": html,
            "sdk_version": 1,
            "capabilities": ["data.read", "data.write"],
            "collections": schema or _CARDS_SCHEMA,
            "collection_defaults": defaults or {},
            "collection_scopes": scopes or {},
            "actions": [],
        },
        headers=_as(ALICE),
    )
    assert revision.status_code == 201, revision.text
    published = client.post(
        f"/v1/spaces/{space['id']}/publish",
        json={"revision_id": revision.json()["id"], "if_version": None},
        headers=_as(ALICE),
    )
    assert published.status_code == 200, published.text
    return published.json()


def _short_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    # A handover the tests can step through: a 3 s grace over a 2 s write deadline, which the
    # setup's own writes meet on a loaded machine.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_WRITE_DEADLINE_SECONDS", 2.0)
    monkeypatch.setattr(spaces_routes, "WRITE_DEADLINE_MARGIN_SECONDS", 0.0)
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_GRACE_SECONDS", 3.0)


def _socket_path(space: dict) -> str:
    return f"/v1/spaces/{space['id']}/updates"


def _subscribe(space: dict, limit: int = 10, collections: list[str] | None = None) -> dict:
    names = collections or ["cards"]
    return {
        "type": "subscribe",
        "revision_id": space["published_revision"],
        "collections": [{"name": name, "limit": limit} for name in names],
    }


def test_the_socket_is_closed_with_4404_while_the_feature_is_off(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Off at the handshake, the socket is closed before any frame. Once on, a malformed
    # subscribe is closed with 1008, a binary frame with 1003, and a live socket is closed with
    # 4404 at its next heartbeat after the feature turns off again.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.05)
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    with _one_loop_client(stores, tmp_path, features="spaces") as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed_at_the_handshake:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()
        client.app.state.feature_flags = on
        with pytest.raises(WebSocketDisconnect) as malformed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json({**_subscribe(space), "revision_id": "not a revision"})
                socket.receive_json()
        with pytest.raises(WebSocketDisconnect) as binary:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_bytes(b"\x00subscribe")
                socket.receive_json()
        with pytest.raises(WebSocketDisconnect) as closed_once_off:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                snapshot = socket.receive_json()
                # Keepalive runs independently and can send before the snapshot is ready.
                while snapshot["type"] == "heartbeat":
                    snapshot = socket.receive_json()
                assert snapshot["type"] == "snapshot"
                client.app.state.feature_flags = off
                while True:
                    assert socket.receive_json()["type"] == "heartbeat"

    assert closed_at_the_handshake.value.code == 4404
    assert malformed.value.code == 1008
    assert binary.value.code == 1003
    assert closed_once_off.value.code == 4404


def test_a_subscribe_gets_a_snapshot_of_the_listed_records_then_the_pushed_write(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.05)
    opened, scanned = record_file_access(monkeypatch, tmp_path, binary_reads_only=True)
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        first = _create(client, space, "Ship", "c1")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()
            # Keepalive runs independently and can send before the snapshot is ready.
            while snapshot["type"] == "heartbeat":
                snapshot = socket.receive_json()
            second = _create(client, space, "Next", "c2")
            pushed = socket.receive_json()
            while pushed["type"] == "heartbeat":  # heartbeats are frequent in this test
                pushed = socket.receive_json()
            # An idle socket only sends heartbeats, and they read nothing from the store.
            assert socket.receive_json()["type"] == "heartbeat"
            opened.clear()
            scanned.clear()
            assert socket.receive_json()["type"] == "heartbeat"
            assert opened == [] and scanned == []

    assert snapshot["type"] == "snapshot"
    assert "cursor" not in snapshot and "resync" not in snapshot and "partial" not in snapshot
    assert snapshot["collections"]["cards"] == [{"id": first["id"], "version": first["version"]}]
    assert "seq" not in snapshot and "seq" not in pushed  # no position on the wire
    assert pushed["type"] == "changed" and pushed["scope"] == "shared"
    assert pushed["changed"]["cards"] == [
        {"id": second["id"], "version": second["version"], "deleted": False}
    ]


def test_a_later_subscribe_replaces_the_set_and_is_answered_with_its_own_snapshot(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        for number in range(3):
            _create(client, space, f"Card {number}", f"c{number}")
        _create(client, space, "A note", "n1", collection="notes")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            # A page subscribes as it opens, before it watches anything: an empty set.
            socket.send_json({**_subscribe(space), "collections": []})
            empty = socket.receive_json()
            socket.send_json(_subscribe(space, limit=10, collections=["cards"]))
            first = socket.receive_json()
            # A collection the revision does not declare is answered as an error, and the valid
            # one beside it still gets its records.
            socket.send_json(_subscribe(space, limit=1, collections=["notes", "undeclared"]))
            second = socket.receive_json()
            _create(client, space, "After", "c9")
            _create(client, space, "A later note", "n2", collection="notes")
            pushed = socket.receive_json()

    assert empty["type"] == "snapshot" and empty["collections"] == {}
    assert len(first["collections"]["cards"]) == 3
    assert second["type"] == "snapshot" and len(second["collections"]["notes"]) == 1
    assert set(second["errors"]) == {"undeclared"}
    # The replaced set watches notes only, so the cards write is not pushed but the note is.
    assert pushed["type"] == "changed"
    assert list(pushed["changed"]) == ["notes"]


def test_alternating_snapshots_skip_large_defaults(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    from omnigent.spaces.service import _described_revisions

    before = _described_revisions.held_bytes
    defaults = {"cards": [{"id": f"card{i}", "value": {"title": "x" * 3800}} for i in range(500)]}
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        spaces = [_published_sync(client, defaults=defaults) for _ in range(2)]
        assert _described_revisions.held_bytes - before < 100_000
        for space in spaces * 2:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                assert socket.receive_json()["collections"]["cards"] == []


def test_a_warm_subscribe_never_decodes_its_revision_s_frontend(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A revision's frontend can be about a megabyte of HTML, and decoding it holds the
    # interpreter. A socket's authorization and its snapshot's list calls read the revision
    # without it, kept per process once a data call has read it (the setup's creates here), so
    # a subscribe decodes no frontend, however many list calls it makes, while each subscriber
    # is still authorized. The service's real decoder is only observed.
    from omnigent.spaces import service as service_module

    real_json = service_module.json
    decodes: list[int] = []

    class _ObservedJson:
        def __getattr__(self, name: str) -> Any:
            return getattr(real_json, name)

        def loads(self, text: Any, *args: Any, **keywords: Any) -> Any:
            value = real_json.loads(text, *args, **keywords)
            if isinstance(value, dict) and "html" in value:
                decodes.append(1)  # a whole revision, frontend included
            return value

    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(
            client, schema=_TWO_COLLECTIONS_SCHEMA, html="<main>" + "x" * 500_000 + "</main>"
        )
        for number in range(3):
            _create(client, space, f"Card {number}", f"c{number}")
        _create(client, space, "A note", "n1", collection="notes")
        monkeypatch.setattr(service_module, "json", _ObservedJson())
        snapshots = []
        for _ in range(2):
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                # A list call for each collection.
                socket.send_json(_subscribe(space, limit=10, collections=["cards", "notes"]))
                snapshots.append(socket.receive_json())
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as stranger:
                stranger.send_json(_subscribe(space))
                stranger.receive_json()

    assert [len(snapshot["collections"]["cards"]) for snapshot in snapshots] == [3, 3]
    assert [len(snapshot["collections"]["notes"]) for snapshot in snapshots] == [1, 1]
    assert decodes == []
    assert refused.value.code == 4404  # someone who may not read the space is still refused


def test_changes_committed_during_a_snapshot_are_sent_after_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The snapshot's read of the collection is held at the filesystem while a write commits:
    # the snapshot's cursor was taken before that read, so the write is the next frame after
    # the snapshot, whatever the read then saw.
    real_open = io.open
    armed = {"on": False}
    listing = threading.Event()
    release = threading.Event()

    def held_read(file: Any, *args: Any, **keywords: Any) -> Any:
        if armed["on"] and "/.order/cards" in posix_path(file) and not listing.is_set():
            listing.set()
            release.wait(10)
        return real_open(file, *args, **keywords)

    monkeypatch.setattr(io, "open", held_read)
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        armed["on"] = True  # setup's own reads are done
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert listing.wait(10)
            during = _create(client, space, "During", "c1")
            release.set()
            first = socket.receive_json()
            second = socket.receive_json()

    assert first["type"] == "snapshot"
    # The change that committed during the snapshot is the next frame, with its own id
    # and version: an empty or wrong changed frame cannot pass.
    assert second["type"] == "changed"
    assert second["changed"]["cards"] == [
        {"id": during["id"], "version": during["version"], "deleted": False}
    ]


def _limits(*limits: int) -> dict:
    return {
        "type": "subscribe",
        "revision_id": "revision-1",
        "collections": [{"name": f"c{n}", "limit": limit} for n, limit in enumerate(limits)],
    }


_FULL = SPACE_UPDATES_MAX_SNAPSHOT_ITEMS // SPACE_UPDATES_MAX_LIMIT


@pytest.mark.parametrize(
    ("raw", "refused_with"),
    [
        # Under the character bound but over the byte one: the bound counts bytes.
        pytest.param("é" * 3000, 1009, id="over-the-byte-bound"),
        # Each collection's limit is in range: only their sum is over the snapshot's bound.
        pytest.param(
            json.dumps(_limits(*[SPACE_UPDATES_MAX_LIMIT] * _FULL, 1)), 1009, id="one-item-over"
        ),
    ],
)
def test_a_subscribe_frame_is_refused_past_its_bounds(raw: str, refused_with: int) -> None:
    with pytest.raises(_Close) as closed:
        _parse_subscribe(_client_message(raw))
    assert closed.value.code == refused_with


@pytest.mark.parametrize("phase", ["streaming", "held-snapshot", "before-subscribe"])
def test_losing_the_space_closes_its_socket_and_refuses_the_next_with_the_routing_key(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    # This process loses the space while a socket streams, while its first snapshot is held at
    # the filesystem, or once it is registered but before it subscribes. The socket is closed,
    # and a handshake once the space is lost is refused: both with 4409 and the routing key.
    owner = _Ownership(True)
    reached = threading.Event()  # the socket is in the phase the loss lands in
    release = threading.Event()
    armed = {"on": False}
    if phase == "held-snapshot":
        real_open = io.open

        def held_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if armed["on"] and "/.order/cards" in posix_path(file) and not reached.is_set():
                reached.set()  # the snapshot's first read of the collection
                release.wait(10)
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(io, "open", held_open)
    elif phase == "before-subscribe":
        from omnigent.server import spaces as spaces_routes

        # Only a registered socket sends heartbeats: the first shows it is past its handshake.
        monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.2)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        armed["on"] = True  # setup's own reads are done
        try:
            with pytest.raises(WebSocketDisconnect) as closed_live:
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                    if phase != "before-subscribe":
                        socket.send_json(_subscribe(space))
                    if phase == "streaming":
                        assert socket.receive_json()["type"] == "snapshot"
                    elif phase == "before-subscribe":
                        assert socket.receive_json()["type"] == "heartbeat"
                    else:
                        assert reached.wait(10)
                    owner.answer = False
                    owner.notify_lost(space["id"])
                    deadline = time.monotonic() + 10
                    while True:  # heartbeats may come first; the close ends the loop
                        receive_json_before(socket, deadline)
        finally:
            release.set()
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.receive_json()

    for closed in (closed_live, refused):
        assert closed.value.code == 4409
        assert _ROUTING_KEY.fullmatch(closed.value.reason or "")


@pytest.mark.parametrize(
    "reconciliation", ["within-its-page-bound", "past-its-page-bound", "republished-during-it"]
)
def test_an_overflowing_collection_is_reconciled_with_a_snapshot(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reconciliation: str
) -> None:
    # Past its page bound, the collection's re-read fails: rather than a partial snapshot that
    # leaves its watches as they are, the socket reconnects, and the full snapshot it then gets
    # carries the collection's current records. A republish whose publication is visible before
    # its publish has told the sockets makes the re-read find another revision: the socket is
    # closed with 4412 naming its revision, as a snapshot's would be, not refused with 4404, and
    # a socket subscribing to the new revision gets its snapshot.
    from starlette.websockets import WebSocket

    from omnigent.server import spaces as spaces_routes

    released = threading.Event()
    original_send = WebSocket.send

    async def held_send(self: WebSocket, message: dict) -> None:
        # Every changed frame waits, so each socket's burst accumulates in its log
        # before either sender builds its frame.
        if message.get("type") == "websocket.send" and '"changed"' in message.get("text", ""):
            await asyncio.to_thread(released.wait, 30)
        await original_send(self, message)

    monkeypatch.setattr(WebSocket, "send", held_send)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        records = [_create(client, space, f"Card {number}", f"c{number}") for number in range(8)]
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as narrow:
            narrow.send_json(_subscribe(space, limit=3))
            assert narrow.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as wide:
                wide.send_json(_subscribe(space, limit=8))
                assert wide.receive_json()["type"] == "snapshot"

                # More changes than one frame may carry, all below the ring's capacity.
                for number in range(8, 8 + SPACE_UPDATES_MAX_IDS_PER_COLLECTION + 60):
                    records.append(_create(client, space, f"Card {number}", f"c{number}"))
                if reconciliation == "republished-during-it":
                    revision = client.post(
                        f"/v1/spaces/{space['id']}/revisions",
                        json={
                            "html": "<main>Board v2</main>",
                            "sdk_version": 1,
                            "capabilities": ["data.read", "data.write"],
                            "collections": _CARDS_SCHEMA,
                            "actions": [],
                        },
                        headers=_as(ALICE),
                    )
                    assert revision.status_code == 201, revision.text
                    current = client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE)).json()
                    body = {"revision_id": revision.json()["id"], "if_version": current["version"]}
                    with _publish_held_after_its_commit(client, space, body, monkeypatch):
                        released.set()
                        for socket in (narrow, wide):
                            with pytest.raises(WebSocketDisconnect) as closed:
                                while True:
                                    frame = socket.receive_json()
                                    assert frame["type"] != "snapshot", frame  # no partial one
                            assert closed.value.code == 4412
                            assert closed.value.reason == space["published_revision"]
                    republished = {**space, "published_revision": body["revision_id"]}
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(ALICE)
                    ) as again:
                        again.send_json(_subscribe(republished, limit=3))
                        fresh = again.receive_json()
                    assert fresh["type"] == "snapshot"
                    assert fresh["collections"]["cards"] == [
                        {"id": record["id"], "version": record["version"]}
                        for record in records[:3]
                    ]
                    return
                if reconciliation == "past-its-page-bound":
                    # The collection's re-read now takes more pages than a snapshot may read.
                    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES", 0)
                    released.set()
                    for socket in (narrow, wide):
                        with pytest.raises(WebSocketDisconnect) as closed:
                            while True:
                                frame = socket.receive_json()
                                assert frame["type"] != "snapshot", frame  # no partial one
                        assert closed.value.code == 4409
                    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_SNAPSHOT_LIST_PAGES", 8)
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(ALICE)
                    ) as again:
                        again.send_json(_subscribe(space, limit=3))
                        fresh = again.receive_json()
                    assert fresh["type"] == "snapshot"
                    assert fresh["collections"]["cards"] == [
                        {"id": record["id"], "version": record["version"]}
                        for record in records[:3]
                    ]
                    return
                released.set()

                def reconcile(socket: Any) -> dict:
                    # Frames up to the overflow: a changed frame without the collection,
                    # then the reconciliation snapshot with it.
                    while True:
                        frame = socket.receive_json()
                        if frame["type"] == "changed" and "cards" not in frame["changed"]:
                            assert frame["resync"] is True
                            reconciled = socket.receive_json()
                            assert reconciled["type"] == "snapshot"
                            assert "cards" in reconciled["collections"]
                            # It reconciles that collection only, and says so.
                            assert reconciled["partial"] is True
                            return reconciled

                narrow_reconciled = reconcile(narrow)
                wide_reconciled = reconcile(wide)

            # Each socket's reconciliation carries its own limit's first records — the
            # limits are part of what the shared re-read is keyed by.
            assert narrow_reconciled["collections"]["cards"] == [
                {"id": record["id"], "version": record["version"]} for record in records[:3]
            ]
            assert wide_reconciled["collections"]["cards"] == [
                {"id": record["id"], "version": record["version"]} for record in records[:8]
            ]

            # A change committed after the reconciliations still reaches the socket: the
            # sender's cursor retreated to the reconciliation's own frontier.
            late = _create(client, space, "After the reconciliation", "c1000")
            while True:
                frame = narrow.receive_json()
                if frame["type"] == "changed" and "cards" in frame["changed"]:
                    assert frame["changed"]["cards"] == [
                        {"id": late["id"], "version": late["version"], "deleted": False}
                    ]
                    break


def test_a_snapshot_after_the_grace_does_not_wait_for_overlapping_writes_that_push(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On an attested provider with the feature on, one write is admitted just before the space's
    # acquisition grace ends and held at its commit; once the grace is over, a socket subscribes
    # and a second write is admitted and held while the first still is. Both push their commits,
    # so the snapshot arrives while both are held, and their changes follow it.
    # One lock file per name: two records can share a striped one, and the second write would
    # then wait for the held first.
    monkeypatch.setattr(local_module, "_LOCK_STRIPES", 2**32)
    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    real_link = os.link
    entered = [threading.Event(), threading.Event()]
    resume = threading.Event()
    arrivals = {"held": 0, "armed": False}

    def held_link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        path = posix_path(target)
        if arrivals["armed"] and "/data/cards/" in path and "/.creates/" not in path:
            index = arrivals["held"]
            arrivals["held"] += 1
            if index < 2:  # each write's first record commit
                entered[index].set()
                resume.wait(30)
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "link", held_link)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        records = [_create(client, space, title, f"c-{title}") for title in ("A", "B")]
        owner.notify_acquired(space["id"])
        answers: dict[int, Any] = {}

        def replace_record(index: int) -> None:
            record = records[index]
            answers[index] = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "after"},
                    operation_id=f"r{index}",
                ),
                headers=_as(ALICE),
            )

        writers = [threading.Thread(target=replace_record, args=(index,)) for index in (0, 1)]
        arrivals["armed"] = True
        writers[0].start()  # inside the grace
        try:
            assert entered[0].wait(10)
            offset[0] += 46  # the grace is over
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                writers[1].start()  # overlapping the first
                assert entered[1].wait(10)
                snapshot = receive_json_before(socket, time.monotonic() + 10)
                resume.set()
                changed: dict[str, str] = {}
                while len(changed) < 2:
                    frame = receive_json_before(socket, time.monotonic() + 10)
                    for item in frame.get("changed", {}).get("cards", []):
                        changed[item["id"]] = item["version"]
        finally:
            resume.set()
            for writer in writers:
                if writer.ident is not None:  # started
                    writer.join(10)

    # The snapshot has both records as they were before the held writes, and the changes give
    # each one the version its write answered.
    assert snapshot["type"] == "snapshot"
    assert {(item["id"], item["version"]) for item in snapshot["collections"]["cards"]} == {
        (record["id"], record["version"]) for record in records
    }
    committed = {
        answer.json()["result"]["id"]: answer.json()["result"]["version"]
        for answer in answers.values()
    }
    assert committed == changed


@pytest.mark.parametrize(
    ("provider", "admitted"),
    [
        ("attested", "with-the-feature-off"),
        ("unattested", "with-the-feature-off"),
        ("unattested", "with-the-feature-on"),
    ],
)
def test_a_socket_s_snapshot_waits_only_for_a_write_that_cannot_push_its_change(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    admitted: str,
) -> None:
    # A write admitted while the feature is off carries no publisher: its change can never be
    # pushed, so the socket's snapshot waits for it to finish, on every provider. One admitted
    # with the feature on pushes its commit, so the snapshot does not wait for it, even when the
    # provider leaves it uncached: its change follows the snapshot.
    ownership = {
        "attested": None,
        "unattested": _Ownership(True, attested=False),
    }[provider]
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    real_link = os.link
    armed = {"on": False}
    entered = threading.Event()
    resume_commit = threading.Event()
    committed = threading.Event()
    resume_after = threading.Event()
    written: dict[str, Any] = {}

    def held_link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if (
            armed["on"]
            and "/data/cards/" in posix_path(target)
            and "/.creates/" not in posix_path(target)
        ):
            armed["on"] = False
            entered.set()
            resume_commit.wait(30)
            result = real_link(source, target, *args, **kwargs)
            committed.set()
            resume_after.wait(30)
            return result
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "link", held_link)
    publishing = admitted == "with-the-feature-on"
    features = "spaces,space_owner_cache" if publishing else "spaces"
    with _one_loop_client(stores, tmp_path, features=features, ownership=ownership) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")

        def write() -> None:
            written["response"] = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "v2"},
                    operation_id="r2",
                ),
                headers=_as(ALICE),
            )

        armed["on"] = True
        writer = threading.Thread(target=write)
        writer.start()
        # Admitted, and held right before its record commit.
        assert entered.wait(10)
        client.app.state.feature_flags = on
        from tests._helpers.websocket import receive_json_before

        try:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                if publishing:
                    # The snapshot does not wait for the held write, and its change follows.
                    before = receive_json_before(socket, time.monotonic() + 10)
                    resume_commit.set()
                    resume_after.set()
                    pushed = receive_json_before(socket, time.monotonic() + 10)
                    while pushed["type"] == "heartbeat":
                        pushed = receive_json_before(socket, time.monotonic() + 10)
                else:
                    resume_commit.set()
                    assert committed.wait(10)
                    # While the request is still held after its commit, no snapshot may arrive:
                    # the barrier waits for the request to end, not only its commit.
                    with pytest.raises(TimeoutError):
                        receive_json_before(socket, time.monotonic() + 0.5)
                    resume_after.set()
                    snapshot = socket.receive_json()
        finally:
            resume_commit.set()
            resume_after.set()
            writer.join(10)
        written["response"].raise_for_status()

    replaced = written["response"].json()["result"]
    assert replaced["version"] != record["version"]
    if publishing:
        assert before["type"] == "snapshot"
        assert before["collections"]["cards"] == [
            {"id": record["id"], "version": record["version"]}
        ]
        assert pushed["type"] == "changed"
        assert pushed["changed"]["cards"] == [
            {"id": record["id"], "version": replaced["version"], "deleted": False}
        ]
    else:
        # The snapshot waited: it lists the version the write committed, not the one replaced.
        assert snapshot["collections"]["cards"] == [
            {"id": record["id"], "version": replaced["version"]}
        ]


@pytest.mark.parametrize(
    "admitted", ["with-the-feature-off", "with-the-feature-on", "with-the-feature-on-left-off"]
)
def test_a_commit_made_while_the_flag_flickers_off_reaches_a_live_socket_by_a_reconnect(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, admitted: str
) -> None:
    # The flag goes off and back on before a live socket's heartbeat. A commit made meanwhile is
    # never pushed: the socket is closed instead (4409, or 4404 if it wakes while the flag is
    # still off), and its next snapshot lists the change. Also for a write admitted with the
    # flag on whose commit lands while it is off. Without the close it would wait for its
    # heartbeat and never see the change. Left off, the close is 4409 at once, a new socket is
    # refused with 4404, and the record is stored.
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    real_link = os.link
    armed = {"on": False}
    entered, resume = threading.Event(), threading.Event()

    def held_link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
        # The record's commit is held at the filesystem once armed.
        path = os.fspath(target)
        if armed["on"] and "/data/cards/" in path and "/.creates/" not in path:
            armed["on"] = False
            entered.set()
            resume.wait(10)
        real_link(source, target, *args, **keywords)

    monkeypatch.setattr(os, "link", held_link)
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["collections"]["cards"] == []
            if admitted == "with-the-feature-off":
                client.app.state.feature_flags = off
                record = _create(client, space, "During", "c1")
            else:
                armed["on"] = True
                answers: list[dict] = []
                writer = threading.Thread(
                    target=lambda: answers.append(_create(client, space, "During", "c1"))
                )
                writer.start()
                try:
                    assert entered.wait(10)  # admitted with the flag on; its commit is held
                    client.app.state.feature_flags = off
                finally:
                    resume.set()
                    writer.join(10)
                record = answers[0]
            left_off = admitted.endswith("left-off")
            if not left_off:
                client.app.state.feature_flags = on  # back before the socket's heartbeat
            frames: list[dict] = []
            deadline = time.monotonic() + 10
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    frames.append(receive_json_before(socket, deadline))
        assert [frame for frame in frames if frame["type"] == "changed"] == []
        if left_off:
            assert closed.value.code == 4409
            with pytest.raises(WebSocketDisconnect) as refused:
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
                    again.send_json(_subscribe(space))
                    again.receive_json()
            assert refused.value.code == 4404
            listed = client.post(
                f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
            )
            assert [item["id"] for item in listed.json()["result"]["items"]] == [record["id"]]
            return
        assert closed.value.code in {4404, 4409}
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
            again.send_json(_subscribe(space))
            snapshot = again.receive_json()

    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]


def test_a_socket_disconnect_while_its_catch_up_is_queued_releases_the_reservation(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _short_grace(monkeypatch)
    owner = _Ownership(True)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        _create(client, space, "Ship", "c1")
        owner.notify_acquired(space["id"])
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            # One executor thread: the catch-up the grace ends with can only queue behind it.
            pool = ThreadPoolExecutor(max_workers=1)
            blocker, blocker_running = threading.Event(), threading.Event()

            def block() -> None:
                blocker_running.set()
                blocker.wait(30)

            blocker_job = pool.submit(block)
            assert blocker_running.wait(10)  # the one worker is busy; the queue is empty
            queued = threading.Event()
            real_submit = pool.submit

            def latching_submit(fn: Any, /, *args: Any, **keywords: Any) -> Any:
                job = real_submit(fn, *args, **keywords)
                queued.set()  # behind the blocker: the pool's one worker is busy
                return job

            pool.submit = latching_submit  # type: ignore[method-assign]
            client.portal.call(lambda: asyncio.get_running_loop().set_default_executor(pool))
            # The grace ends, and the socket's catch-up is the first job it queues: nothing else
            # runs on the pool while the socket waits (its heartbeat is far off). It is the
            # socket's pending reservation when the socket disconnects.
            assert queued.wait(10)
        # The disconnect cancels the queued job before it starts; freeing the executor runs
        # it to its end, as a joined catch-up must.
        fresh = ThreadPoolExecutor()
        client.portal.call(lambda: asyncio.get_running_loop().set_default_executor(fresh))
        blocker.set()
        blocker_job.result(10)
        pool.shutdown(wait=True)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
            again.send_json(_subscribe(space))
            answer = again.receive_json()

    assert answer["type"] == "snapshot"


def test_a_commit_during_a_shared_load_reaches_its_joiner_after_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A joiner shares the leader's load, data AND cursor: the collection is read from storage
    # once for both, and a change that commits between the leader's first collection read and
    # the joiner's join is delivered to the joiner as the next frame, not skipped past a
    # cursor it never saw.
    real_open = io.open
    armed = {"on": False}
    held = threading.Event()
    release = threading.Event()
    # Each read of the cards collection's order while only snapshot walks run.
    cards_order_reads: list[str] = []
    walks_only = {"on": False}

    def held_notes_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        # The leader's second collection read is held at the filesystem — the first open
        # of the notes collection's files — across the joiner's join and the commit that
        # lands in between.
        if walks_only["on"] and "/.order/cards" in posix_path(file):
            cards_order_reads.append(str(file))
        if armed["on"] and "/notes/" in posix_path(file) and not held.is_set():
            held.set()
            release.wait(10)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", held_notes_open)
    # Observe two subscribers awaiting the same asyncio task before releasing the reader.
    joined = threading.Event()
    shield = asyncio.shield
    waiting: set[asyncio.Task[Any]] = set()

    def observe_wait(work: Any) -> Any:
        result = shield(work)
        if (
            isinstance(work, asyncio.Task)
            and getattr(work.get_coro(), "__name__", "") == "shared_load"
        ):
            if work in waiting:
                joined.set()
            waiting.add(work)
        return result

    monkeypatch.setattr(asyncio, "shield", observe_wait)
    wanted = _TWO_COLLECTIONS_SCHEMA
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client, schema=wanted)
        _create(client, space, "Card", "c1")
        _create(client, space, "Note", "n1", collection="notes")

        armed["on"] = walks_only["on"] = True  # setup's own notes writes are done
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as leader:
            leader.send_json(_subscribe(space, collections=["cards", "notes"]))
            assert held.wait(10)  # the leader is between its two collection reads
            walks_only["on"] = False  # the late create reads the order too
            late = _create(client, space, "Late card", "c9")
            walks_only["on"] = True
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as joiner:
                joiner.send_json(_subscribe(space, collections=["cards", "notes"]))
                # Release only once the joiner has provably joined the held load; a
                # subscribe sent earlier is not a join, and a fresh load would correctly
                # include the late card.
                assert joined.wait(10)
                release.set()
                leader_snapshot = leader.receive_json()
                joiner_snapshot = joiner.receive_json()
                walks_only["on"] = False
                # The joiner shared the leader's answer: the late card is not in it, and a
                # second walk would have read every order file again.
                assert joiner_snapshot["collections"] == leader_snapshot["collections"]
                assert cards_order_reads
                assert len(set(cards_order_reads)) == len(cards_order_reads), cards_order_reads
                assert late["id"] not in {
                    record["id"] for record in joiner_snapshot["collections"]["cards"]
                }
                # The shared cursor is the leader's, taken before the late commit: the
                # commit reaches the joiner as the very next frame.
                joiner_change = joiner.receive_json()
                leader_change = leader.receive_json()

    assert joiner_change["type"] == "changed"
    assert joiner_change["changed"]["cards"] == [
        {"id": late["id"], "version": late["version"], "deleted": False}
    ]
    assert leader_change["type"] == "changed"


def test_a_socket_from_unknown_ownership_is_rechecked_when_the_space_is_acquired(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    _short_grace(monkeypatch)
    owner = _Ownership(True, epoch=None)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        owner.answer = None  # ownership can no longer be told
        # Only a registered socket sends heartbeats: the first shows it is past its handshake.
        monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.2)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            # The socket is a registered watcher only after its handshake authorization;
            # the acquisition that follows must reach it.
            assert socket.receive_json()["type"] == "heartbeat"
            owner.answer = True
            owner.notify_acquired(space["id"])
            deadline = time.monotonic() + 10
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:  # heartbeats may come first; the close ends the loop
                    receive_json_before(socket, deadline)
        assert closed.value.code == 4409
        # The re-subscribing socket waits out the grace, then sees the current records.
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
            again.send_json(_subscribe(space))
            snapshot = again.receive_json()
            while snapshot["type"] == "heartbeat":
                snapshot = receive_json_before(again, time.monotonic() + 10)

    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]


@pytest.mark.parametrize("ending", ["expire", "revoke"])
def test_a_grant_backed_socket_handshake_authenticates_off_the_event_loop(
    ending: str,
    monkeypatch: pytest.MonkeyPatch,
    stores: SimpleNamespace,
    tmp_path: Path,
    before_each_statement: Callable[[Any], None],
) -> None:
    # An OIDC token carrying a grant_id reads its revocation list from the database on
    # every check; the socket handshake must not run that read on the event loop.
    import secrets as secrets_module

    from omnigent.runtime import init as init_runtime
    from omnigent.runtime import telemetry
    from omnigent.runtime.caps import RuntimeCaps

    telemetry.init()
    init_runtime(
        caps=RuntimeCaps(),
        agent_store=SqlAlchemyAgentStore(stores.db_uri),
        conversation_store=stores.conversations,
        agent_cache=AgentCache(
            artifact_store=LocalArtifactStore(str(tmp_path / "oidc-artifacts")),
            cache_dir=tmp_path / "oidc-cache",
        ),
    )
    from omnigent.server.device_grant_store import DeviceGrantStore
    from omnigent.server.oidc import OIDCConfig
    from omnigent.server.routes.device_auth import issue_login_grant

    secret = secrets_module.token_bytes(32)
    issuer = "https://issuer.example"
    config = OIDCConfig(
        issuer=issuer,
        client_id="client",
        client_secret="secret",
        redirect_uri="http://localhost:8000/auth/callback",
        cookie_secret=secret,
        scopes="openid email profile",
        session_ttl_hours=8,
        logout_redirect_uri=None,
        allowed_domains=None,
        provider_type="oidc",
        authorization_endpoint=f"{issuer}/auth",
        token_endpoint=f"{issuer}/token",
        jwks_uri=f"{issuer}/jwks",
        userinfo_endpoint=None,
        allow_invites=False,
    )
    grants = DeviceGrantStore(stores.db_uri)
    app = _app(
        stores,
        tmp_path,
        features="spaces,space_owner_cache",
        auth=UnifiedAuthProvider(source="oidc", oidc_config=config),
    )
    refresh = issue_login_grant(grants, user_id=ALICE, cookie_secret=secret).refresh_token

    sql_threads: list[int] = []
    before_each_statement(
        lambda conn, cursor, statement, parameters, context, executemany: sql_threads.append(
            threading.get_ident()
        )
    )
    with TestClient(app) as client:
        # The client serves every request and socket on its portal's loop.
        loop_thread = client.portal.call(threading.get_ident)
        exchanged = client.post(
            "/oauth/token", data={"grant_type": "refresh_token", "refresh_token": refresh}
        )
        assert exchanged.status_code == 200, exchanged.text
        access = exchanged.json()["access_token"]
        assert jwt.decode(access, options={"verify_signature": False})["grant_id"]

        created = client.post(
            "/v1/spaces", json={"name": "Board"}, headers={"Authorization": f"Bearer {access}"}
        )
        assert created.status_code == 201, created.text
        revision = client.post(
            f"/v1/spaces/{created.json()['id']}/revisions",
            json={
                "html": "<main>Board</main>",
                "sdk_version": 1,
                "capabilities": ["data.read", "data.write"],
                "collections": _CARDS_SCHEMA,
                "actions": [],
            },
            headers={"Authorization": f"Bearer {access}"},
        )
        assert revision.status_code == 201, revision.text
        published = client.post(
            f"/v1/spaces/{created.json()['id']}/publish",
            json={"revision_id": revision.json()["id"], "if_version": None},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert published.status_code == 200, published.text
        space = published.json()

        sql_threads.clear()
        bearer = {"Authorization": f"Bearer {access}"}
        with client.websocket_connect(_socket_path(space), headers=bearer) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["type"] == "snapshot"

            assert sql_threads and all(thread != loop_thread for thread in sql_threads)
            from omnigent.server.oidc import mint_session_token

            token = mint_session_token(ALICE, secret, 7 * 86400, "oidc")
            if ending == "revoke":
                revoked = client.post("/oauth/revoke", data={"refresh_token": refresh})
                assert revoked.status_code == 200
            else:
                from datetime import datetime, timedelta

                class Later(datetime):
                    @classmethod
                    def now(cls, tz: Any = None) -> datetime:
                        return datetime.now(tz) + timedelta(days=2)

                monkeypatch.setattr(jwt.api_jwt, "datetime", Later)
            sql_threads.clear()
            changed = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "After"}, operation_id="after"),
                headers={"Authorization": f"Bearer {token}"},
            )
            assert changed.status_code == 200, changed.text
            assert socket.receive_json()["type"] == "revoked"
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
            assert closed.value.code == 4403

    assert sql_threads
    # The write and delivery checks also stay off the loop.
    assert all(thread != loop_thread for thread in sql_threads)


def test_turning_the_feature_off_stops_a_snapshot_between_its_collections(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    real_open = io.open
    armed = {"on": False}
    opened: list[str] = []
    listing = threading.Event()
    release = threading.Event()

    def held_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if armed["on"]:
            if "/.order/cards" in posix_path(file) and not listing.is_set():
                # The snapshot's first storage read of the collection is held at the filesystem.
                listing.set()
                release.wait(10)
            opened.append(str(file))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", held_open)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        _create(client, space, "A note", "n1", collection="notes")
        armed["on"] = True  # setup's own reads are done
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space, collections=["cards", "notes"]))
                assert listing.wait(10)
                client.app.state.feature_flags = off
                release.set()
                socket.receive_json()

    assert closed.value.code == 4404
    # The disable reached the load between its collections: notes was never read.
    assert any("/.order/cards" in path for path in opened)
    assert not any("/notes" in path for path in opened)


def test_a_viewer_revoked_while_its_snapshot_load_is_held_is_closed_and_cannot_rejoin_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A member's snapshot load is held at the filesystem across a revoke of its grant: the
    # access re-check closes the socket while the load is still held, and a new socket of the
    # revoked viewer for the same set is refused instead of joining that load.
    real_open = io.open
    armed = {"on": False}
    member_held = threading.Event()
    member_release = threading.Event()

    def held_notes_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if armed["on"] and "/.order/notes" in posix_path(file) and not member_held.is_set():
            member_held.set()
            member_release.wait(10)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", held_notes_open)
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        _grant_read(client, space, BOB)
        armed["on"] = True  # setup's own reads are done
        try:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
                member.send_json(_subscribe(space, collections=["notes"]))
                assert member_held.wait(10)
                removed = client.delete(
                    f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
                )
                assert removed.status_code == 204, removed.text
                revoked = member.receive_json()
                with pytest.raises(WebSocketDisconnect) as closed:
                    member.receive_json()
                with pytest.raises(WebSocketDisconnect) as refused:
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(BOB)
                    ) as newcomer:
                        newcomer.send_json(_subscribe(space, collections=["notes"]))
                        newcomer.receive_json()
        finally:
            member_release.set()

    assert revoked["type"] == "revoked"
    assert closed.value.code == 4403
    assert refused.value.code == 4404


def test_a_viewers_http_read_refused_after_its_grant_left_storage_revokes_its_socket(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # The grant is removed in storage, not through a route, so nothing tells the open socket. The
    # viewer's next HTTP read is refused, and that refusal ends the socket: revoked, then 4403.
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert member.receive_json()["type"] == "snapshot"
            assert grants.revoke_for_space(BOB, space["id"])
            read = client.post(
                f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(BOB)
            )
            revoked = receive_json_before(member, time.monotonic() + 10)
            with pytest.raises(WebSocketDisconnect) as closed:
                receive_json_before(member, time.monotonic() + 10)

    assert read.status_code == 404, read.text
    assert revoked["type"] == "revoked"
    assert closed.value.code == 4403


def test_a_snapshot_waits_out_the_flag_warm_up(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 1.0)
    with _one_loop_client(stores, tmp_path, features="spaces") as client:
        # Setup runs with the feature off, so the warm-up starts only at the flip below.
        space = _published_sync(client)
        client.app.state.feature_flags = on
        started = time.monotonic()
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            assert socket.receive_json()["type"] == "snapshot"

    # The subscribe was the first decision after the flip: the snapshot is at least the
    # whole warm-up later.
    assert time.monotonic() - started >= 0.9


def test_a_socket_resuming_from_its_epoch_drop_leaves_a_drain_started_meanwhile_alone(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A socket's decision moves the cache to a new epoch, and that drop waits for the held cache
    # lock. Meanwhile the feature turns off and a request starts the drain. Resuming, the socket
    # finds the feature off and closes with 4404; the drain is left as it was and ends when due,
    # so an unknown owner's write is then accepted rather than fenced by a drain restarted later.
    offset = _shifted_clock(monkeypatch)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    owner = _Ownership(True)
    answers: list[Any] = []
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        rpc = f"/v1/spaces/{space['id']}/rpc"
        client.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))  # epoch 1, cached
        owner.epoch = 2
        holder, release = _hold_lock(_owner_cache_of(client.app))
        starter = threading.Thread(
            target=lambda: answers.append(
                client.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))
            )
        )
        try:
            before = owner.asked.count(space["id"])
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                # The handshake's check, the wait's own and its decision's: its drop now waits.
                poll_until(
                    lambda: owner.asked.count(space["id"]) >= before + 3,
                    timeout_s=5,
                    interval_s=0.01,
                )
                client.app.state.feature_flags = off
                deciding = owner.asked.count(space["id"])
                starter.start()
                # The request's decision starts the drain and asks for the space's owner.
                poll_until(
                    lambda: owner.asked.count(space["id"]) > deciding,
                    timeout_s=5,
                    interval_s=0.01,
                )
                release.set()
                with pytest.raises(WebSocketDisconnect) as closed:
                    receive_json_before(socket, time.monotonic() + 5)
        finally:
            release.set()
            holder.join(10)
            if starter.ident is not None:  # started
                starter.join(10)
        offset[0] += 301  # past the end of the drain the request started
        owner.answer = None
        after = client.post(
            rpc,
            json=_rpc(
                space,
                "replace",
                id=record["id"],
                if_version=record["version"],
                value={"title": "After the drain"},
                operation_id="r1",
            ),
            headers=_as(ALICE),
        )

    assert closed.value.code == 4404
    assert answers[0].status_code == 200, answers[0].text
    assert after.status_code == 200, after.text


def test_a_snapshot_waits_out_a_whole_cache_reset_and_starts_once_it_reports(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # The feature comes back during a drain, so the next request, for another space, starts a
    # whole-cache reset. Its job queues behind a busy worker; while it waits, a socket takes no
    # snapshot, and once the reset reports back the snapshot follows at once, long before the
    # next heartbeat.
    from concurrent.futures import ThreadPoolExecutor

    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    owner = _Ownership(True)
    pool = ThreadPoolExecutor(max_workers=1)
    release_blocker, blocker_running, queued = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    answers: list[Any] = []
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        rpc = f"/v1/spaces/{space['id']}/rpc"
        client.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))  # cached
        other = _published_sync(client)
        other_rpc = f"/v1/spaces/{other['id']}/rpc"
        client.app.state.feature_flags = off
        client.post(rpc, json=_rpc(space, "list"), headers=_as(ALICE))  # the drain starts
        client.app.state.feature_flags = on
        pool.submit(lambda: (blocker_running.set(), release_blocker.wait(30)))
        assert blocker_running.wait(10)
        real_submit = pool.submit

        def latching_submit(fn: Any, /, *args: Any, **keywords: Any) -> Any:
            job = real_submit(fn, *args, **keywords)
            queued.set()  # behind the blocker: the pool's one worker is busy
            return job

        pool.submit = latching_submit  # type: ignore[method-assign]
        client.portal.call(lambda: asyncio.get_running_loop().set_default_executor(pool))
        starter = threading.Thread(
            target=lambda: answers.append(
                client.post(other_rpc, json=_rpc(other, "list"), headers=_as(ALICE))
            )
        )
        try:
            starter.start()
            assert queued.wait(10)  # the request's reset is the pool's first job
            # The socket's own jobs run at once on another executor; the reset still waits.
            fresh = ThreadPoolExecutor(max_workers=4)
            client.portal.call(lambda: asyncio.get_running_loop().set_default_executor(fresh))
            before = owner.asked.count(space["id"])
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                # The handshake's check, then the wait's own and its decision's: it is deciding.
                poll_until(
                    lambda: owner.asked.count(space["id"]) >= before + 3,
                    timeout_s=5,
                    interval_s=0.01,
                )
                with pytest.raises(TimeoutError):
                    receive_json_before(socket, time.monotonic() + 1.0)
                release_blocker.set()
                snapshot = receive_json_before(socket, time.monotonic() + 5)
        finally:
            release_blocker.set()
            starter.join(10)
            pool.shutdown(wait=True)

    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]
    assert answers[0].status_code == 200, answers[0].text


def test_a_direct_revoke_reaches_only_the_affected_principal(
    stores: SimpleNamespace, tmp_path: Path, before_each_statement: Callable[[Any], None]
) -> None:
    carol = "carol@example.com"
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        for user in (BOB, carol):
            _grant_read(client, space, user)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as bob:
            bob.send_json(_subscribe(space))
            assert bob.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(carol)) as other:
                other.send_json(_subscribe(space))
                assert other.receive_json()["type"] == "snapshot"
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                    owner.send_json(_subscribe(space))
                    assert owner.receive_json()["type"] == "snapshot"
                    # BOB's account lookup fails on a storage error from here on.
                    broken = _failing_lookups(before_each_statement, BOB)

                    removed = client.delete(
                        f"/v1/spaces/{space['id']}/permissions/{carol}", headers=_as(ALICE)
                    )
                    assert removed.status_code == 204, removed.text
                    # BOB's access could not be established, so he is closed although his
                    # grant stands; the revoke of carol, whose grant is gone, is still
                    # processed after the failure, and the owner stays connected.
                    assert bob.receive_json()["type"] == "revoked"
                    with pytest.raises(WebSocketDisconnect) as closed:
                        bob.receive_json()
                    assert closed.value.code == 4403
                    assert other.receive_json()["type"] == "revoked"
                    with pytest.raises(WebSocketDisconnect) as other_closed:
                        other.receive_json()
                    assert other_closed.value.code == 4403
                    _create(client, space, "Still shared", "c9")
                    assert owner.receive_json()["type"] == "changed"

        # Storage recovered: BOB, whose grant never left, subscribes again. A grant to someone
        # else closes nothing; removing BOB's grant then revokes him through real permission
        # resolution, with no injected failure, while the owner stays connected and pushes.
        broken["user"] = None
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as bob:
            bob.send_json(_subscribe(space))
            assert bob.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                owner.send_json(_subscribe(space))
                assert owner.receive_json()["type"] == "snapshot"
                _grant_read(client, space, "dave@example.com")
                _create(client, space, "After the grant", "c-granted")
                assert bob.receive_json()["type"] == "changed"
                assert owner.receive_json()["type"] == "changed"
                registration_reads: list[list[str]] = []
                recording = {"on": True}

                def record_registration_reads(
                    conn, cursor, statement, parameters, context, executemany
                ):  # type: ignore[no-untyped-def]
                    if recording["on"] and "users.created_at" in statement:
                        registration_reads.append(_statement_values(parameters))

                before_each_statement(record_registration_reads)
                removed = client.delete(
                    f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
                )
                assert removed.status_code == 204, removed.text
                assert bob.receive_json()["type"] == "revoked"
                with pytest.raises(WebSocketDisconnect) as closed:
                    bob.receive_json()
                assert closed.value.code == 4403
                recording["on"] = False
                _create(client, space, "After the revoke", "c10")
                assert owner.receive_json()["type"] == "changed"

    # The pass read both watchers' registrations, the owner's among them, in one statement.
    about_bob = [values for values in registration_reads if BOB in values]
    assert len(about_bob) == 1 and ALICE in about_bob[0], registration_reads


def test_a_revoke_with_the_feature_off_schedules_no_recheck(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A watcher was admitted while the feature was on; the feature goes off and, before the
    # watcher's socket notices it, a real revoke and a same-mode share request return. No
    # re-check runs: the watcher ends as off (4404), or as reconnected once the revoke's write,
    # admitted with the feature off, ends (4409), never as revoked (4403), and nothing more
    # reads the store or the database after the requests.
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    monkeypatch.setattr("omnigent.server.spaces.SPACE_UPDATES_HEARTBEAT_SECONDS", 0.2)
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as watcher:
            watcher.send_json(_subscribe(space))
            frame = watcher.receive_json()
            while frame["type"] == "heartbeat":
                frame = watcher.receive_json()
            assert frame["type"] == "snapshot"
            client.app.state.feature_flags = off
            revoked = client.delete(
                f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
            )
            assert revoked.status_code == 204, revoked.text
            shared = client.put(
                f"/v1/spaces/{space['id']}/share-mode",
                json={"mode": "space"},
                headers=_as(ALICE),
            )
            assert shared.status_code == 200, shared.text
            opened, scanned = record_file_access(monkeypatch, tmp_path, binary_reads_only=True)
            with recorded_statements(stores.db_uri) as statements:
                # Its next heartbeat, or the revoke's end, closes it; neither revokes it.
                with pytest.raises(WebSocketDisconnect) as closed:
                    deadline = time.monotonic() + 10
                    while True:
                        receive_json_before(watcher, deadline)

    assert closed.value.code in {4404, 4409}
    assert opened == [] and scanned == []
    assert statements == []


def test_revokes_that_arrive_while_a_pass_runs_reach_every_revoked_viewer(
    stores: SimpleNamespace, tmp_path: Path, before_each_statement: Callable[[Any], None]
) -> None:
    # The first revoke's pass checks bob (who still reads), then is held as it checks carol.
    # Bob's and carol's grants are revoked meanwhile: the running pass has already passed bob,
    # so only the one more pass those revokes share can close his socket.
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    carol, dave = "carol@example.com", "dave@example.com"
    armed, held, release = threading.Event(), threading.Event(), threading.Event()
    viewers = (BOB, carol, dave)

    def held_at_carol(conn, cursor, statement, parameters, context, executemany):  # type: ignore[no-untyped-def]
        # The pass's first statement about carol alone (the batch of registrations names every
        # watcher): it is held at the database, with bob already checked.
        named = [user for user in viewers if user in _statement_values(parameters)]
        if armed.is_set() and named == [carol] and not held.is_set():
            held.set()
            release.wait(10)

    before_each_statement(held_at_carol)
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        for user in viewers:
            _grant_read(client, space, user)
        with contextlib.ExitStack() as sockets:
            members = {}
            for user in viewers:
                member = sockets.enter_context(
                    client.websocket_connect(_socket_path(space), headers=_as(user))
                )
                member.send_json(_subscribe(space))
                assert member.receive_json()["type"] == "snapshot"
                members[user] = member
            armed.set()
            try:
                for user in (dave, BOB, carol):
                    removed = client.delete(
                        f"/v1/spaces/{space['id']}/permissions/{user}", headers=_as(ALICE)
                    )
                    assert removed.status_code == 204, removed.text
                    if user == dave:
                        assert held.wait(10)  # the next revokes arrive during this pass
            finally:
                release.set()
            deadline = time.monotonic() + 10
            for user in (carol, dave, BOB):
                assert receive_json_before(members[user], deadline)["type"] == "revoked", user
                with pytest.raises(WebSocketDisconnect) as closed:
                    receive_json_before(members[user], deadline)
                assert closed.value.code == 4403


def test_a_revoke_pass_stops_when_the_feature_turns_off_mid_pass(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The pass is held between its viewers; the feature goes off. The remaining viewer
    # checks stop: their sockets are closed by the flag watcher anyway, and the checks
    # would only add database work after them.
    from omnigent.server import spaces as spaces_routes

    # The flag has no notification: an idle socket sees it off at its next heartbeat.
    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.2)
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    watchers = (BOB, "carol@example.com")
    armed = {"on": False}
    first_check = threading.Event()
    first_viewer: list[str] = []
    # How many database statements had run when the feature went off.
    at_disable: list[int] = []
    statements: list[tuple[str, str]] = []

    def record(_conn: Any, _cursor: Any, statement: str, parameters: Any, *_rest: Any) -> None:
        statements.append((statement, repr(parameters)))
        named = [user for user in watchers if user in repr(parameters)]
        if armed["on"] and len(named) == 1 and not first_viewer:
            # The pass's first statement about one viewer (the revoke names none, and the batch
            # of registrations names them all): the feature goes off on the pass's own thread,
            # before it can reach the next viewer.
            first_viewer.append(named[0])
            client.app.state.feature_flags = off
            at_disable.append(len(statements))
            first_check.set()

    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        for user in watchers:
            _grant_read(client, space, user)
        # The pass only runs for a space with watchers; both grantees watch it.
        carol = "carol@example.com"
        engine = get_or_create_engine(stores.db_uri)
        sa.event.listen(engine, "before_cursor_execute", record)
        try:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as bob:
                bob.send_json(_subscribe(space))
                assert bob.receive_json()["type"] == "snapshot"
                with client.websocket_connect(_socket_path(space), headers=_as(carol)) as other:
                    other.send_json(_subscribe(space))
                    assert other.receive_json()["type"] == "snapshot"
                    armed["on"] = True  # before the revoke, so the pass cannot outrun it
                    removed = client.delete(
                        f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
                    )
                    assert removed.status_code == 204, removed.text
                    assert first_check.wait(10)
                    armed["on"] = False
                    # Both sockets close (revoked, or by the flag watcher); a pass that went on to
                    # the next viewer would have run its statements well before.
                    for socket in (bob, other):
                        with pytest.raises(WebSocketDisconnect):
                            deadline = time.monotonic() + 10
                            while True:
                                receive_json_before(socket, deadline)
        finally:
            sa.event.remove(engine, "before_cursor_execute", record)
        # BOB lost his grant and is closed (revoked), whether the pass reached him
        # before or after the disable.
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as again:
                again.send_json(_subscribe(space))
                again.receive_json()
        assert refused.value.code == 4404

    # The pass stopped at the disable: no statement after it names the viewer it would have
    # checked next. (The first viewer's own check, already under way, finishes.)
    (next_viewer,) = set(watchers) - set(first_viewer)
    after_disable = statements[at_disable[0] :]
    assert after_disable  # the recording ran past the disable
    assert not [sql for sql, parameters in after_disable if next_viewer in parameters]


def test_a_revoke_whose_metadata_read_fails_closes_the_watchers(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The revoke commits, then the re-check's metadata read fails at the filesystem: the
    # pass fails closed and closes the watchers, and a viewer that lost its grant stays
    # out after storage is restored.
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})

    real_open = io.open
    target = ""

    def failing_metadata_open(file: Any, *args: Any, **kwargs: Any) -> Any:
        if target and str(file).endswith("space.json") and not grants.list_for_space(target)[0]:
            raise OSError("metadata read failed")
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", failing_metadata_open)
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert member.receive_json()["type"] == "snapshot"
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                owner.send_json(_subscribe(space))
                assert owner.receive_json()["type"] == "snapshot"

                target = space["id"]
                removed = client.delete(
                    f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
                )
                assert removed.status_code == 204, removed.text

                # Unverifiable access reads as revoked: both watchers are closed.
                assert member.receive_json()["type"] == "revoked"
                with pytest.raises(WebSocketDisconnect) as member_closed:
                    member.receive_json()
                assert member_closed.value.code == 4403
                assert owner.receive_json()["type"] == "revoked"
                with pytest.raises(WebSocketDisconnect) as owner_closed:
                    owner.receive_json()
                assert owner_closed.value.code == 4403

        # Storage restored: the revoked grant stays gone, and the owner watches again.
        target = ""
        _create(client, space, "After the failure", "c9")
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as again:
                again.send_json(_subscribe(space))
                again.receive_json()
        assert refused.value.code == 4404
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
            owner.send_json(_subscribe(space))
            assert owner.receive_json()["type"] == "snapshot"


@pytest.mark.parametrize(
    "republish",
    [
        "succeeds",
        "fails-after-its-commit-then-is-retried",
        "is-cancelled-before-its-commit",
        "is-held-after-its-commit",
        "succeeds-while-a-snapshot-load-is-held",
    ],
)
def test_a_republish_without_read_ends_the_old_sockets(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, republish: str
) -> None:
    # R1 carries data.read; the socket subscribes. R2 drops read for the same collection:
    # HTTP reads under either revision are refused, and the old socket is re-checked —
    # it reconnects and cannot resubscribe, so no post-R2 metadata reaches it. Also when R2's
    # publish fails at the filesystem after its publication committed, and is then retried;
    # when its request is cancelled before the publication commits, which it then does; when
    # it is held at the filesystem right after its commit while an R2 write lands; and when
    # the socket's snapshot load is still held as another socket asks for the same R1 set.
    from tests._helpers.asgi import cancel_request_task

    read_and_write = ["data.read", "data.write"]
    write_only = ["data.write"]

    def publish_revision(
        client: TestClient,
        space: dict,
        capabilities: list[str],
        if_version: str | None,
        republish: str = "succeeds",
        while_held: Callable[[str], None] | None = None,
    ) -> dict:
        revision = client.post(
            f"/v1/spaces/{space['id']}/revisions",
            json={
                "html": "<main>Board</main>",
                "sdk_version": 1,
                "capabilities": capabilities,
                "collections": _CARDS_SCHEMA,
                "actions": [],
            },
            headers=_as(ALICE),
        )
        assert revision.status_code == 201, revision.text
        body = {"revision_id": revision.json()["id"], "if_version": if_version}
        if republish == "is-cancelled-before-its-commit":
            held, release, committed = threading.Event(), threading.Event(), threading.Event()
            real_link = os.link

            def held_link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
                # The publication's commit is held at the filesystem while its caller leaves.
                if "/state/publication/current/" in posix_path(target) and not held.is_set():
                    held.set()
                    release.wait(10)
                    real_link(source, target, *args, **keywords)
                    committed.set()
                    return
                real_link(source, target, *args, **keywords)

            monkeypatch.setattr(os, "link", held_link)
            cancel_request_task(
                client,
                f"/v1/spaces/{space['id']}/publish",
                method="POST",
                json=body,
                held=held,
                release=release,
                headers=_as(ALICE),
            )
            assert committed.wait(10)  # the cancelled request's worker committed it anyway
            monkeypatch.setattr(os, "link", real_link)
            # The link can precede cache invalidation. Wait for R2 without retrying the publish.
            current: dict = {}

            def new_revision_visible() -> bool:
                nonlocal current
                response = client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
                assert response.status_code == 200, response.text
                current = response.json()
                return current["published_revision"] == body["revision_id"]

            poll_until(new_revision_visible, timeout_s=10, interval_s=0.01)
            return current
        if republish == "is-held-after-its-commit":
            assert while_held is not None
            with _publish_held_after_its_commit(client, space, body, monkeypatch) as answers:
                while_held(body["revision_id"])
            assert answers and answers[0].status_code == 200, answers
            return answers[0].json()
        if republish == "fails-after-its-commit-then-is-retried":
            committed = threading.Event()
            real_link, real_open = os.link, io.open

            def link(source: Any, target: Any, *args: Any, **keywords: Any) -> None:
                real_link(source, target, *args, **keywords)
                if "/state/publication/current/" in posix_path(target):
                    committed.set()  # the publication is committed

            def failing_settings_read(file: Any, *args: Any, **keywords: Any) -> Any:
                if committed.is_set() and "/state/settings/current/" in posix_path(file):
                    raise OSError("synthetic failure reading the settings after the commit")
                return real_open(file, *args, **keywords)

            monkeypatch.setattr(os, "link", link)
            monkeypatch.setattr(io, "open", failing_settings_read)
            with pytest.raises(OSError):
                client.post(f"/v1/spaces/{space['id']}/publish", json=body, headers=_as(ALICE))
            monkeypatch.setattr(os, "link", real_link)
            monkeypatch.setattr(io, "open", real_open)
            assert committed.is_set()
        # A retry of the same publish after a failure is a replay of the committed one.
        published = client.post(f"/v1/spaces/{space['id']}/publish", json=body, headers=_as(ALICE))
        assert published.status_code == 200, published.text
        return published.json()

    # The held case runs uncached (no attestation): a cache would answer R1's publication until
    # the store's create returns, and so hide the window this case is about.
    uncached = republish == "is-held-after-its-commit"
    if uncached:
        # The parked publisher holds two locks while R2 writes: one file per lock name keeps
        # that write's record lock off theirs.
        monkeypatch.setattr(local_module, "_LOCK_STRIPES", 2**32)
    with _one_loop_client(
        stores,
        tmp_path,
        features="spaces,space_owner_cache",
        ownership=_Ownership(True, attested=not uncached),
    ) as client:
        created = client.post("/v1/spaces", json={"name": "Board"}, headers=_as(ALICE))
        assert created.status_code == 201, created.text
        space = created.json()
        r1 = publish_revision(client, space, read_and_write, None)
        space["published_revision"] = r1["published_revision"]
        record = _create(client, space, "Under R1", "c1")

        load_held, load_release = threading.Event(), threading.Event()
        if republish == "succeeds-while-a-snapshot-load-is-held":
            real_open = io.open

            def held_load(file: Any, *args: Any, **keywords: Any) -> Any:
                # The socket's snapshot read of the collection is held at the filesystem.
                if "/.order/cards" in posix_path(file) and not load_held.is_set():
                    load_held.set()
                    load_release.wait(10)
                return real_open(file, *args, **keywords)

            monkeypatch.setattr(io, "open", held_load)

        def while_held(r2_revision_id: str) -> None:
            # The publication has committed and its publisher is held inside the store's create:
            # an R2 write lands now, and the old R1 socket closes without its change metadata.
            under_r2 = {**space, "published_revision": r2_revision_id}
            write = client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(under_r2, "create", value={"title": "During"}, operation_id="held"),
                headers=_as(ALICE),
            )
            assert write.status_code == 200, write.text
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    assert socket.receive_json()["type"] == "heartbeat"
            assert closed.value.code == 4409

        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            if republish == "succeeds-while-a-snapshot-load-is-held":
                assert load_held.wait(10)
            else:
                assert socket.receive_json()["type"] == "snapshot"

            r2 = publish_revision(
                client, space, write_only, r1["version"], republish, while_held=while_held
            )
            if republish == "succeeds-while-a-snapshot-load-is-held":
                # Another socket of the viewer asks for the same R1 set after the republish: it
                # is told R1 was replaced, rather than joining the load still held from before it.
                with pytest.raises(WebSocketDisconnect) as late:
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(ALICE)
                    ) as late_one:
                        late_one.send_json(_subscribe(space))
                        load_release.set()
                        late_one.receive_json()
                assert late.value.code == 4412
            # HTTP reads are refused under R1 (the publication changed) and under R2
            # (no data.read).
            for revision_id in (r1["published_revision"], r2["published_revision"]):
                read = client.post(
                    f"/v1/spaces/{space['id']}/rpc",
                    json={
                        "protocol": 1,
                        "request_id": "req-1",
                        "revision_id": revision_id,
                        "method": "data.v1.get",
                        "params": {"collection": "cards", "id": record["id"]},
                    },
                    headers=_as(ALICE),
                )
                assert read.status_code >= 400, (revision_id, read.text)

            # The old socket is closed by the publication, not left receiving metadata.
            if republish != "is-held-after-its-commit":  # closed while the publisher was held
                with pytest.raises(WebSocketDisconnect) as closed:
                    socket.receive_json()
                assert closed.value.code == 4409

        # Resubscribing under R2 is refused before any frame: no snapshot, and no metadata of
        # a write R2 does allow.
        under_r2 = {**space, "published_revision": r2["published_revision"]}
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as again:
                again.send_json(_subscribe(under_r2))
                write = client.post(
                    f"/v1/spaces/{space['id']}/rpc",
                    json=_rpc(under_r2, "create", value={"title": "Under R2"}, operation_id="w1"),
                    headers=_as(ALICE),
                )
                assert write.status_code == 200, write.text  # R2 approves data.write
                again.receive_json()
        assert refused.value.code == 4404  # R2 does not approve data.read


def test_a_resubscribe_to_a_revision_a_readable_republish_replaced_waits_for_the_new_one(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # R2 still grants data.read. The old socket is closed by the publication; a page that
    # resubscribes before it loads R2 names R1 and is told R1 was replaced (4412, naming R1),
    # which the client does not take as a refusal for good; once it names R2, it gets its
    # snapshot. A socket that names R1 and then R2 before R1's refusal is decided is answered
    # for R2, not closed: the later subscribe replaced the first. The provider does not attest,
    # so the publication is read from storage, where R1's check is held.
    from starlette.websockets import WebSocket

    armed, holding, release, applied = (threading.Event() for _ in range(4))
    real_open = io.open
    original_receive = WebSocket.receive
    later: dict[str, str] = {}

    def held_publication_read(file: Any, *args: Any, **keywords: Any) -> Any:
        if armed.is_set() and "/state/publication/" in posix_path(file) and not holding.is_set():
            holding.set()  # R1's check, under way
            release.wait(10)
        return real_open(file, *args, **keywords)

    async def acknowledged_receive(self: WebSocket) -> Any:
        # The reader applies a frame before its next await, so a callback scheduled now runs
        # once the later subscription is in place.
        message = await original_receive(self)
        if later and later["revision"] in (message.get("text") or ""):
            asyncio.get_running_loop().call_soon(applied.set)
        return message

    monkeypatch.setattr(io, "open", held_publication_read)
    monkeypatch.setattr(WebSocket, "receive", acknowledged_receive)
    with _one_loop_client(
        stores,
        tmp_path,
        features="spaces,space_owner_cache",
        ownership=_Ownership(True, attested=False),
    ) as client:
        r1 = _published_sync(client)
        record = _create(client, r1, "Ship", "c1")
        with client.websocket_connect(_socket_path(r1), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(r1))
            assert socket.receive_json()["type"] == "snapshot"
            revision = client.post(
                f"/v1/spaces/{r1['id']}/revisions",
                json={
                    "html": "<main>Board v2</main>",
                    "sdk_version": 1,
                    "capabilities": ["data.read", "data.write"],
                    "collections": _CARDS_SCHEMA,
                    "actions": [],
                },
                headers=_as(ALICE),
            )
            assert revision.status_code == 201, revision.text
            published = client.post(
                f"/v1/spaces/{r1['id']}/publish",
                json={"revision_id": revision.json()["id"], "if_version": r1["version"]},
                headers=_as(ALICE),
            )
            assert published.status_code == 200, published.text
            with pytest.raises(WebSocketDisconnect) as closed:
                socket.receive_json()
        r2 = published.json()
        with pytest.raises(WebSocketDisconnect) as stale:
            with client.websocket_connect(_socket_path(r1), headers=_as(ALICE)) as again:
                again.send_json(_subscribe(r1))
                again.receive_json()
        with client.websocket_connect(_socket_path(r2), headers=_as(ALICE)) as current:
            current.send_json(_subscribe(r2))
            snapshot = current.receive_json()

        later["revision"] = r2["published_revision"]
        with client.websocket_connect(_socket_path(r2), headers=_as(ALICE)) as both:
            armed.set()
            both.send_json(_subscribe(r1))
            try:
                assert holding.wait(10)
                both.send_json(_subscribe(r2))
                assert applied.wait(10)
            finally:
                release.set()
            answered = both.receive_json()

    assert closed.value.code == 4409
    assert (stale.value.code, stale.value.reason) == (4412, r1["published_revision"])
    expected = [{"id": record["id"], "version": record["version"]}]
    assert snapshot["collections"]["cards"] == expected
    assert answered["type"] == "snapshot" and answered["collections"]["cards"] == expected


def test_an_agent_connection_is_refused_while_the_owner_s_own_socket_works(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # An agent's source session can be shared with an editor after it connects, which only a
    # check on every read would see. So an agent's socket is refused, even from its owner's
    # private session, and the agent reads through HTTP, which checks its session each time.
    from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id

    session = stores.conversations.create_conversation(runner_id=token_bound_runner_id(_TOKEN))
    stores.permissions.grant(ALICE, session.id, LEVEL_OWNER)
    agent_headers = dict(_as(ALICE))
    agent_headers[ORCHESTRATION_SOURCE_HEADER] = session.id
    agent_headers[RUNNER_TUNNEL_TOKEN_HEADER] = _TOKEN
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")

        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as own:
            own.send_json(_subscribe(space))
            assert own.receive_json()["type"] == "snapshot"

        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(_socket_path(space), headers=agent_headers) as agent:
                agent.send_json(_subscribe(space))
                agent.receive_json()
        read = client.post(
            f"/v1/spaces/{space['id']}/rpc",
            json=_rpc(space, "get", id=record["id"]),
            headers=agent_headers,
        )

    assert refused.value.code == 4403
    assert read.status_code == 200, read.text
    assert read.json()["result"]["value"] == {"title": "Ship"}


async def test_encoding_a_frame_of_the_admitted_size_leaves_the_event_loop_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.spaces import SPACE_UPDATES_MAX_SNAPSHOT_ITEMS, _encode_frame

    records = [
        {"id": f"{index:064d}", "version": "v1." + "A" * 116}
        for index in range(SPACE_UPDATES_MAX_SNAPSHOT_ITEMS)
    ]
    frame = {"type": "snapshot", "incarnation": "i", "collections": {"cards": records}}

    # Require the loop to make progress between actual encoder chunks. The one-shot
    # C encoder produces a single chunk, so it cannot satisfy this handshake.
    loop = asyncio.get_running_loop()
    advanced = threading.Event()
    chunks = json.JSONEncoder.iterencode

    def observe(encoder: json.JSONEncoder, value: Any, _one_shot: bool = False) -> Iterator[str]:
        for index, chunk in enumerate(chunks(encoder, value, _one_shot)):
            if value is frame and index == 1:
                loop.call_soon_threadsafe(advanced.set)
                assert advanced.wait(5)
            yield chunk

    monkeypatch.setattr(json.JSONEncoder, "iterencode", observe)
    encoded = await asyncio.to_thread(_encode_frame, frame)
    assert advanced.is_set()
    assert json.loads(encoded) == frame


@pytest.mark.parametrize(
    ("configured", "environment"),
    [
        (None, "nan"),
        (float("inf"), "120"),  # a configured value is checked too, not set aside
    ],
)
def test_a_socket_lifetime_that_is_not_a_finite_positive_number_is_refused(
    monkeypatch: pytest.MonkeyPatch, configured: float | None, environment: str
) -> None:
    # The lifetime bounds how long a socket outlives an access change it is never told of, so
    # one that never ends, or that no timer can schedule, is refused before the router is built.
    from omnigent.server.spaces import SPACE_MAX_LIFETIME_ENV, _socket_lifetime_seconds

    monkeypatch.setenv(SPACE_MAX_LIFETIME_ENV, environment)
    with pytest.raises(ValueError):
        _socket_lifetime_seconds(configured)


@pytest.mark.parametrize("single_process", [True, False], ids=["attested", "unattested"])
def test_a_socket_admission_reads_the_viewers_registration_once(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    single_process: bool,
) -> None:
    # The identity check and the access check of one admission share one registration read;
    # the checks around a snapshot stay fresh, run only after the subscribe, and the socket
    # admitted this way gets its snapshot. Each check (admission, before the load and after it)
    # reads the space's record from storage at most once, and the two after admission read it
    # from the owner cache when the provider attests.
    from omnigent.server import spaces as spaces_routes

    # Only an admitted socket sends heartbeats, and a heartbeat runs no statement: the first
    # one marks the end of admission.
    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.2)
    record_reads: list[str] = []
    real_open = io.open

    def reading(file: Any, *args: Any, **keywords: Any) -> Any:
        if os.fspath(file).endswith(f"/{space['id']}/space.json"):
            record_reads.append(os.fspath(file))
        return real_open(file, *args, **keywords)

    with _one_loop_client(
        stores,
        tmp_path,
        features="spaces,space_owner_cache",
        ownership=_Ownership(True, attested=single_process),
    ) as client:
        space = _published_sync(client)
        record = _create(client, space, "Ship", "c1")
        monkeypatch.setattr(io, "open", reading)
        with (
            recorded_statements(stores.db_uri) as statements,
            client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket,
        ):
            assert socket.receive_json()["type"] == "heartbeat"  # admitted: nothing subscribed
            admitted_after = len(statements)
            socket.send_json(_subscribe(space))
            snapshot = socket.receive_json()
            while snapshot["type"] == "heartbeat":
                snapshot = receive_json_before(socket, time.monotonic() + 10)

    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": record["id"], "version": record["version"]}]
    admission = statements[:admitted_after]
    registration_reads = [sql for sql in admission if "users.created_at" in sql]
    assert len(registration_reads) == 1, admission
    assert len(record_reads) == (1 if single_process else 3), record_reads


def test_a_socket_being_denied_pins_no_stream_capacity(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A socket that cannot read the space is refused before it is registered: while its
    # authorization is still running, held at its read of the space's record, it holds no watcher
    # slot, so with the space's socket cap at one the owner's subscription still gets through,
    # and the slot is still free once it is refused. An account with no access to any real space
    # cannot exhaust the process-wide tables with arbitrary IDs either.
    unreachable = {"id": "c" * 32, "published_revision": "unused"}
    armed, authorizing, release = threading.Event(), threading.Event(), threading.Event()
    real_open = io.open

    def held_record_read(file: Any, *args: Any, **keywords: Any) -> Any:
        if (
            armed.is_set()
            and posix_path(file).endswith("/space.json")
            and not authorizing.is_set()
        ):
            authorizing.set()  # the first record read after arming is BOB's admission check
            release.wait(10)
        return real_open(file, *args, **keywords)

    monkeypatch.setattr(io, "open", held_record_read)
    monkeypatch.setenv("OMNIGENT_SPACES_MAX_SOCKETS_PER_SPACE", "1")
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)  # ALICE's private space; BOB holds no grant
        armed.set()
        with pytest.raises(WebSocketDisconnect) as denied:
            with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as pending:
                assert authorizing.wait(10)  # BOB's check is under way, not finished
                try:
                    with client.websocket_connect(
                        _socket_path(space), headers=_as(ALICE)
                    ) as owner:
                        owner.send_json(_subscribe(space))
                        assert owner.receive_json()["type"] == "snapshot"
                finally:
                    release.set()
                pending.receive_json()
        assert denied.value.code == 4404
        # The refused socket left the one slot free; once it is taken, the configured bound
        # refuses another authorized socket with 4429.
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
            owner.send_json(_subscribe(space))
            assert owner.receive_json()["type"] == "snapshot"
            with pytest.raises(WebSocketDisconnect) as over_the_bound:
                with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as extra:
                    extra.send_json(_subscribe(space))
                    extra.receive_json()
            assert over_the_bound.value.code == 4429

        # A denied subscribe for a space the account cannot reach is refused the same way.
        with pytest.raises(WebSocketDisconnect) as refused:
            with client.websocket_connect(
                _socket_path(unreachable), headers=_as(BOB)
            ) as transient:
                transient.send_json(_subscribe(unreachable))
                transient.receive_json()
        assert refused.value.code == 4404


def test_a_socket_waiting_for_its_space_polls_nothing_between_heartbeats(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # While its space's ownership is unknown, a socket waits on events, not a timer: the
    # provider is asked again only when the space's ownership changes or the heartbeat ticks.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 1.5)
    owner = _Ownership(True)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        owner.answer = None
        before = owner.asked.count(space["id"])
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            # The handshake's check, then the wait's own first one: the socket is now waiting.
            poll_until(
                lambda: owner.asked.count(space["id"]) >= before + 2,
                timeout_s=5,
                interval_s=0.01,
            )
            asked = owner.asked.count(space["id"])
            # A window shorter than the heartbeat: a polling wait would ask again within it.
            time.sleep(1.0)  # custom-lint: disable=sleep-then-assert -- absence over a window
            assert owner.asked.count(space["id"]) == asked
            # Ownership settles with no notification; the next heartbeat lets the wait see it.
            owner.answer = True
            frame = receive_json_before(socket, time.monotonic() + 10)
            while frame["type"] == "heartbeat":
                frame = receive_json_before(socket, time.monotonic() + 10)

    assert frame["type"] == "snapshot"


def test_a_socket_first_process_waits_out_the_acquisition_grace(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The socket is the process's first Spaces request: the lifecycle state must bind and
    # queued ownership notifications apply before readiness, or the grace is skipped and a
    # former owner's write is missed — the provider has no epoch, so the grace is the only
    # defense. The former owner's write lands during the grace.
    _short_grace(monkeypatch)
    owner = _Ownership(True, epoch=None)
    former = _app(stores, tmp_path / "former", features="spaces", ownership=_Ownership(True))
    with _one_loop_client(
        stores, tmp_path / "new", features="spaces,space_owner_cache", ownership=owner
    ) as client:
        # Both apps were built over the shared stores fixture, so writes through either
        # land in the same files: the former process publishes and writes first.
        past = TestClient(former)
        space = _published_sync(past)
        record = _create(past, space, "Before handover", "c1")

        # The new process takes the space; its first Spaces traffic is a socket.
        owner.notify_acquired(space["id"])
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space))
            # While the grace runs, the former owner commits a write through its own app:
            # it has no publisher on the new process, so only the grace ordering protects
            # the new subscriber.
            replaced = past.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=record["version"],
                    value={"title": "Late former-owner write"},
                    operation_id="r9",
                ),
                headers=_as(ALICE),
            )
            assert replaced.status_code == 200, replaced.text
            late = replaced.json()["result"]
            snapshot = socket.receive_json()

    # The snapshot waited out the grace and covers the former owner's write.
    assert snapshot["type"] == "snapshot"
    assert snapshot["collections"]["cards"] == [{"id": late["id"], "version": late["version"]}]


def test_a_replaced_subscription_during_an_overflow_keeps_the_socket_working(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Overflow cards, then replace the subscription (to notes) while the overflowing
    # batch is being processed: the old names must not index the new set. The socket
    # keeps working and answers the replacement with its own snapshot.
    from starlette.websockets import WebSocket

    snapshot_sent = threading.Event()
    snapshot_release = threading.Event()
    overflow_sent = threading.Event()
    overflow_release = threading.Event()
    original_send = WebSocket.send

    async def latching_send(self: WebSocket, message: dict) -> None:
        # The snapshot's delivery is held so the burst accumulates in the ring; the
        # overflowing changed frame's delivery is then held so the replacement lands
        # while the sender still works that batch.
        text = message.get("text", "").replace(" ", "")
        if message.get("type") == "websocket.send" and '"type":"snapshot"' in text:
            if not snapshot_sent.is_set():
                snapshot_sent.set()
                await asyncio.to_thread(snapshot_release.wait, 30)
        elif message.get("type") == "websocket.send" and '"resync":true' in text:
            if not overflow_sent.is_set():
                overflow_sent.set()
                await asyncio.to_thread(overflow_release.wait, 30)
        await original_send(self, message)

    monkeypatch.setattr(WebSocket, "send", latching_send)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA)
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            socket.send_json(_subscribe(space, collections=["cards"]))
            assert snapshot_sent.wait(30)
            for number in range(SPACE_UPDATES_MAX_IDS_PER_COLLECTION + 60):
                _create(client, space, f"Card {number}", f"c{number}")
            snapshot_release.set()
            # The sender now works one overflowing batch; the replacement lands while
            # it holds the batch's changed frame.
            assert overflow_sent.wait(30)
            socket.send_json(_subscribe(space, collections=["notes"]))
            overflow_release.set()
            # The socket survives: the replacement is answered with its own snapshot.
            deadline = time.monotonic() + 30
            while True:
                frame = receive_json_before(socket, deadline)
                if frame["type"] == "snapshot" and "notes" in frame["collections"]:
                    assert frame["collections"]["notes"] == []
                    break
            _create(client, space, "A note", "n1", collection="notes")
            deadline = time.monotonic() + 30
            while True:
                frame = receive_json_before(socket, deadline)
                if frame["type"] == "changed" and "notes" in frame["changed"]:
                    assert frame["scope"] == "shared"
                    break


def test_a_shared_overflow_re_read_keeps_the_revision_its_batch_was_taken_under(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two sockets of one viewer share an overflowing collection's re-read. Before the re-read's
    # worker runs, the socket that started it resubscribes to an earlier revision: the re-read
    # still runs under the revision both batches were taken under, so the other socket, whose
    # subscription never changed, gets its snapshot instead of being closed.
    from concurrent.futures import ThreadPoolExecutor

    from starlette.websockets import WebSocket

    pool = ThreadPoolExecutor()
    real_submit = pool.submit
    job_held, job_release = threading.Event(), threading.Event()

    def holding_submit(fn: Any, /, *args: Any, **keywords: Any) -> Any:
        inner = fn.args[0] if not hasattr(fn, "__name__") and fn.args else fn
        if getattr(inner, "__name__", "") == "current_records_of" and not job_held.is_set():
            job_held.set()

            def held() -> Any:
                job_release.wait(30)
                return fn(*args, **keywords)

            return real_submit(held)
        return real_submit(fn, *args, **keywords)

    pool.submit = holding_submit  # type: ignore[method-assign]
    original_send = WebSocket.send
    leader: list[str] = []
    snapshots_held: set[str] = set()
    both_held, burst_done = threading.Event(), threading.Event()

    async def ordered_send(self: WebSocket, message: dict) -> None:
        # Each socket's first snapshot is held until the burst below has committed, so the
        # whole burst is each socket's first batch, however slowly it is written. Then the first
        # socket to send its overflow frame starts the shared re-read; the other one is held
        # until that re-read's job is held, so it joins it.
        text = message.get("text", "").replace(" ", "")
        label = dict(self.scope["headers"]).get(b"x-test-socket", b"").decode()
        if message.get("type") != "websocket.send":
            pass
        elif '"type":"snapshot"' in text and label not in snapshots_held:
            snapshots_held.add(label)
            if len(snapshots_held) == 2:
                both_held.set()
            await asyncio.to_thread(burst_done.wait, 30)
        elif '"resync":true' in text:
            if not leader:
                leader.append(label)
            elif label != leader[0]:
                await asyncio.to_thread(job_held.wait, 30)
        await original_send(self, message)

    monkeypatch.setattr(WebSocket, "send", ordered_send)
    replacement_applied = threading.Event()
    original_receive = WebSocket.receive
    earlier: dict = {}

    async def acknowledged_receive(self: WebSocket) -> Any:
        # The reader applies a frame before its next await, so a callback scheduled now runs
        # once the leader's replacement subscription is in place.
        message = await original_receive(self)
        text = message.get("text") or ""
        label = dict(self.scope["headers"]).get(b"x-test-socket", b"").decode()
        if leader and label == leader[0] and earlier["published_revision"] in text:
            asyncio.get_running_loop().call_soon(replacement_applied.set)
        return message

    monkeypatch.setattr(WebSocket, "receive", acknowledged_receive)
    try:
        with _one_loop_client(
            stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
        ) as client:
            client.portal.call(lambda: asyncio.get_running_loop().set_default_executor(pool))
            earlier.update(_published_sync(client))
            revision = client.post(
                f"/v1/spaces/{earlier['id']}/revisions",
                json={
                    "html": "<main>Board 2</main>",
                    "sdk_version": 1,
                    "capabilities": ["data.read", "data.write"],
                    "collections": _CARDS_SCHEMA,
                    "actions": [],
                },
                headers=_as(ALICE),
            )
            space = client.post(
                f"/v1/spaces/{earlier['id']}/publish",
                json={"revision_id": revision.json()["id"], "if_version": earlier["version"]},
                headers=_as(ALICE),
            ).json()
            sockets = {}
            with contextlib.ExitStack() as stack:
                for label in ("a", "b"):
                    socket = stack.enter_context(
                        client.websocket_connect(
                            _socket_path(space), headers={**_as(ALICE), "X-Test-Socket": label}
                        )
                    )
                    socket.send_json(_subscribe(space))
                    sockets[label] = socket
                assert both_held.wait(30)
                for number in range(SPACE_UPDATES_MAX_IDS_PER_COLLECTION + 10):
                    _create(client, space, f"Card {number}", f"c{number}")
                burst_done.set()
                for socket in sockets.values():
                    assert socket.receive_json()["type"] == "snapshot"
                assert job_held.wait(30)
                # The leader resubscribes to the earlier revision before the re-read runs, and
                # the read is released only once the leader's reader has applied it.
                sockets[leader[0]].send_json(_subscribe(earlier))
                assert replacement_applied.wait(10)
                job_release.set()
                other = sockets["b" if leader[0] == "a" else "a"]
                deadline = time.monotonic() + 10
                frame = receive_json_before(other, deadline)
                while frame["type"] != "snapshot":
                    frame = receive_json_before(other, deadline)
    finally:
        burst_done.set()
        job_release.set()
        pool.shutdown(wait=True)

    assert len(frame["collections"]["cards"]) == 10


@pytest.mark.parametrize("revoke", ["through-the-route", "in-the-store-only"])
def test_a_viewer_revoked_during_an_overflow_re_read_receives_no_snapshot(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, revoke: str
) -> None:
    # BOB's overflowing collection is re-read for him, and the re-read is held at the store. A
    # revoke through the route closes his socket while the read is still held; a revoke whose
    # re-check has not reached the socket (made in the store alone) is caught by the socket's
    # own check after the read. Either way no snapshot built for him reaches him.
    from starlette.websockets import WebSocket

    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    snapshot_sent = threading.Event()
    snapshot_release = threading.Event()
    original_send = WebSocket.send
    read_held = threading.Event()
    read_release = threading.Event()
    read_timed_out = threading.Event()
    armed = {"on": False}
    real_open = io.open

    async def latching_send(self: WebSocket, message: dict) -> None:
        text = message.get("text", "").replace(" ", "")
        if message.get("type") == "websocket.send" and '"type":"snapshot"' in text:
            if not snapshot_sent.is_set():
                snapshot_sent.set()  # the burst accumulates while the snapshot is held
                await asyncio.to_thread(snapshot_release.wait, 30)
        await original_send(self, message)

    def held_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if armed["on"] and "b" in mode and "/data/cards/" in posix_path(file):
            armed["on"] = False
            read_held.set()
            if not read_release.wait(10):
                read_timed_out.set()
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(WebSocket, "send", latching_send)
    monkeypatch.setattr(io, "open", held_open)
    with _one_loop_client(
        grouped, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert snapshot_sent.wait(30)
            for number in range(SPACE_UPDATES_MAX_IDS_PER_COLLECTION + 60):
                _create(client, space, f"Card {number}", f"c{number}")
            armed["on"] = True
            snapshot_release.set()
            frames = [member.receive_json()]  # the snapshot that was held
            assert read_held.wait(30)
            try:
                if revoke == "through-the-route":
                    removed = client.delete(
                        f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
                    )
                    assert removed.status_code == 204, removed.text
                else:
                    assert grants.revoke_for_space(BOB, space["id"])
                    read_release.set()
                from tests._helpers.websocket import receive_json_before

                deadline = time.monotonic() + 20
                with pytest.raises(WebSocketDisconnect) as closed:
                    while True:
                        frames.append(receive_json_before(member, deadline))
            finally:
                read_release.set()

    assert closed.value.code == 4403
    assert frames[-1] == {"type": "revoked"}
    # The route's revoke closed the socket while the read was still held.
    assert not read_timed_out.is_set()
    # Only the snapshot from before the revoke reached him; the re-read's never did.
    assert [frame["type"] for frame in frames].count("snapshot") == 1


def test_an_unsubscribe_while_a_snapshot_loads_retires_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The snapshot's store read is held; the client unsubscribes meanwhile. The finished load
    # is not delivered, and a later subscribe still gets its own snapshot.
    from tests._helpers.websocket import receive_json_before

    read_held = threading.Event()
    read_release = threading.Event()
    armed = {"on": False}
    real_open = io.open

    def held_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if armed["on"] and "b" in mode and "/data/cards/" in posix_path(file):
            armed["on"] = False
            read_held.set()
            read_release.wait(10)
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(io, "open", held_open)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        _create(client, space, "First", "c1")
        with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
            armed["on"] = True
            socket.send_json(_subscribe(space))
            assert read_held.wait(10)
            socket.send_json({"type": "unsubscribe"})
            read_release.set()
            with pytest.raises(TimeoutError):
                receive_json_before(socket, time.monotonic() + 1.0)
            socket.send_json(_subscribe(space))
            assert receive_json_before(socket, time.monotonic() + 10)["type"] == "snapshot"


@pytest.mark.parametrize("ending", ["commits", "fails"])
def test_a_cancelled_revoke_still_invalidates_the_sockets(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    ending: str,
) -> None:
    # The revoke's storage call is held, the caller's task is cancelled on the serving
    # loop, and the revoke still commits: the invalidation must run anyway, closing the
    # affected socket. A revoke that fails once its caller is gone is logged, not lost.
    import logging

    caplog.set_level(logging.WARNING, logger="omnigent.server.routes.space_permissions")
    caplog.set_level(logging.WARNING, logger="asyncio")
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    entered = threading.Event()
    release = threading.Event()

    class HeldRows(dict[str, int]):
        def pop(self, *args: Any) -> Any:
            entered.set()
            assert release.wait(10)
            if ending == "fails":
                raise OSError("synthetic grant store failure")
            return super().pop(*args)

    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        rows = grants._space_grants
        monkeypatch.setitem(rows, space["id"], HeldRows(rows[space["id"]]))
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as member:
            member.send_json(_subscribe(space))
            assert member.receive_json()["type"] == "snapshot"

            # The DELETE runs as a task on the serving loop, so it can be cancelled
            # exactly as a disconnecting caller's task is.
            from tests._helpers.asgi import cancel_request_task

            cancel_request_task(
                client,
                f"/v1/spaces/{space['id']}/permissions/{BOB}",
                held=entered,
                release=release,
                headers=_as(ALICE),
            )

            if ending == "fails":
                poll_until(
                    lambda: any(
                        "a space grant revoke failed" in record.getMessage()
                        for record in caplog.records
                    ),
                    timeout_s=10,
                    interval_s=0.01,
                )
                # Nothing was revoked: the grant and the socket are as they were, and the socket
                # still gets the next change. The task's failure was retrieved, not left unseen.
                assert grants.resolve_space_access([BOB], space["id"]) is not None
                created = _create(client, space, "After the failed revoke", "after")
                pushed = receive_json_before(member, time.monotonic() + 10)
                assert pushed["type"] == "changed"
                assert pushed["changed"]["cards"][0]["id"] == created["id"]
                gc.collect()
                assert not any(
                    "exception was never retrieved" in record.getMessage()
                    for record in caplog.records
                )
                return
            # The revoke committed despite the cancelled caller; the socket is told.
            assert member.receive_json()["type"] == "revoked"
            with pytest.raises(WebSocketDisconnect) as closed:
                member.receive_json()
            assert closed.value.code == 4403


def test_a_viewer_scoped_write_reaches_only_its_own_socket(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # Another viewer's own change wakes every socket on the space; one with nothing to send
    # sends nothing for it, and its next frame is the shared change after it. Nothing on the
    # wire counts it either: a snapshot taken after it is the one taken before, and no frame
    # carries a position the change could have moved.
    grants = SpaceGrantStore(stores.db_uri)
    grouped = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(grouped, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client, schema=_TWO_COLLECTIONS_SCHEMA, scopes={"notes": "viewer"})
        _grant_read(client, space, BOB)
        with client.websocket_connect(_socket_path(space), headers=_as(BOB)) as other:
            other.send_json(_subscribe(space, collections=["cards", "notes"]))
            bob_before = other.receive_json()
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner:
                owner.send_json(_subscribe(space, collections=["cards", "notes"]))
                assert owner.receive_json()["type"] == "snapshot"

                note = _create(client, space, "Mine alone", "n1", collection="notes")
                own = owner.receive_json()
                other.send_json(_subscribe(space, collections=["cards", "notes"]))
                bob_after = other.receive_json()
                _create(client, space, "Everyone", "c9", collection="cards")

                everyone_bob = other.receive_json()
                everyone_owner = owner.receive_json()

    # The service's commit hook routed the viewer-scoped write to its own viewer log:
    # only its author's socket sees it; the shared write reaches both sockets.
    assert own["type"] == "changed" and own["scope"] == "viewer"
    assert own["changed"]["notes"] == [
        {"id": note["id"], "version": note["version"], "deleted": False}
    ]
    assert everyone_bob["type"] == "changed" and everyone_bob["scope"] == "shared"
    assert everyone_owner["type"] == "changed" and everyone_owner["scope"] == "shared"
    assert list(everyone_bob["changed"]) == ["cards"]
    assert list(everyone_owner["changed"]) == ["cards"]
    assert bob_before["type"] == "snapshot" and bob_after == bob_before
    for frame in (bob_before, bob_after, everyone_bob, own, everyone_owner):
        assert "seq" not in frame, frame


@pytest.mark.parametrize("ending", ["alone", "with-the-flag-off-at-the-same-heartbeat"])
def test_a_socket_closes_with_4409_at_its_lifetime_bound(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # Exercise the real lifetime timer alone. For the tie, release both sleepers in one
    # loop turn on an idle socket. A sender finishing a snapshot can also observe disable,
    # so subscribing would race the very timers this case is intended to exercise.
    from omnigent.server import spaces as spaces_routes

    together = ending != "alone"
    deadline = 1.0 if together else 0.05
    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_MAX_LIFETIME_SECONDS", deadline)
    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_LIFETIME_JITTER_SECONDS", 0.0)
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    with _one_loop_client(stores, tmp_path, features="spaces,space_owner_cache") as client:
        space = _published_sync(client)
        if together:
            monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", deadline)
            sleeping = threading.Event()
            resume = asyncio.Event()
            real_sleep = asyncio.sleep
            arrivals: set[str] = set()

            async def hold_timers(delay: float, result: Any = None) -> Any:
                task = asyncio.current_task()
                name = getattr(task.get_coro(), "__name__", "") if task else ""
                if name in {"keepalive", "expire"} and delay == deadline:
                    arrivals.add(name)
                    if len(arrivals) == 2:
                        sleeping.set()
                    await resume.wait()
                    return result
                return await real_sleep(delay, result)

            monkeypatch.setattr(asyncio, "sleep", hold_timers)
        started = time.monotonic()
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                if together:
                    assert sleeping.wait(10)
                    client.app.state.feature_flags = off
                    assert client.portal is not None
                    client.portal.call(resume.set)
                else:
                    socket.send_json(_subscribe(space))
                    assert socket.receive_json()["type"] == "snapshot"
                socket.receive_json()
        if not together:
            assert time.monotonic() - started >= deadline
    assert closed.value.code == (4404 if together else 4409)


@pytest.mark.parametrize("ending", ["completes", "refused-by-its-fence"])
def test_a_delete_closes_its_sockets_only_once_the_space_is_gone(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    # A delete that completes closes every socket on the space with 4404. One that removes the
    # space's grants and then stops before the directory moves (refused as its write deadline
    # passes while it reads the metadata) leaves the space intact, so it is not reported gone:
    # the owner's socket keeps receiving changes. The grants are gone, so the former reader's
    # socket is revoked and receives no change metadata.
    from omnigent.stores.space_store import deadline as deadline_module

    late = {"armed": False, "offset": 0.0}
    real_monotonic = time.monotonic
    monkeypatch.setattr(
        deadline_module,
        "time",
        SimpleNamespace(monotonic=lambda: real_monotonic() + late["offset"]),
    )
    real_open = io.open

    def late_at_the_metadata_read(file: Any, *args: Any, **kwargs: Any) -> Any:
        if late["armed"] and ending == "refused-by-its-fence" and str(file).endswith("space.json"):
            late["armed"] = False
            late["offset"] = 3600.0  # the check made under the store's lock now refuses
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", late_at_the_metadata_read)
    grants = SpaceGrantStore(stores.db_uri)
    granted = SimpleNamespace(**{**vars(stores), "permissions": grants})
    with _one_loop_client(
        granted, tmp_path, features="spaces,space_owner_cache", ownership=_Ownership(True)
    ) as client:
        space = _published_sync(client)
        _grant_read(client, space, BOB)
        with (
            client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as owner,
            client.websocket_connect(_socket_path(space), headers=_as(BOB)) as reader,
        ):
            for socket in (owner, reader):
                socket.send_json(_subscribe(space))
                assert socket.receive_json()["type"] == "snapshot"
            late["armed"] = True
            deadline = time.monotonic() + 10
            if ending == "completes":
                deleted = client.delete(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
                assert deleted.status_code in (200, 204), deleted.text
                closes = []
                for socket in (owner, reader):
                    with pytest.raises(WebSocketDisconnect) as gone:
                        while True:
                            receive_json_before(socket, deadline)
                    closes.append(gone.value.code)
                assert closes == [4404, 4404]
                assert (
                    client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE)).status_code == 404
                )
                return
            refused = client.delete(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
            assert refused.status_code == 503, refused.text
            assert refused.json()["error"]["details"]["retryable"] is True
            late["offset"] = 0.0
            frame = receive_json_before(reader, deadline)
            while frame["type"] == "heartbeat":
                frame = receive_json_before(reader, deadline)
            assert frame["type"] == "revoked"
            with pytest.raises(WebSocketDisconnect) as closed:
                receive_json_before(reader, deadline)
            assert closed.value.code == 4403
            created = _create(client, space, "After", "c1")
            frame = receive_json_before(owner, deadline)
            while frame["type"] == "heartbeat":
                frame = receive_json_before(owner, deadline)
        still = client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))

    assert still.status_code == 200
    assert frame["type"] == "changed"
    assert frame["changed"]["cards"] == [
        {"id": created["id"], "version": created["version"], "deleted": False}
    ]


def test_mixed_fleet_keeps_polling(stores: SimpleNamespace, tmp_path: Path) -> None:
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", single_process=False
    ) as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                socket.receive_json()
        assert closed.value.code == 4404


def test_publisher_withdrawal_closes_live_socket(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_UPDATES_HEARTBEAT_SECONDS", 0.1)
    owner = _Ownership(True)
    with _one_loop_client(
        stores, tmp_path, features="spaces,space_owner_cache", ownership=owner
    ) as client:
        space = _published_sync(client)
        with pytest.raises(WebSocketDisconnect) as closed:
            with client.websocket_connect(_socket_path(space), headers=_as(ALICE)) as socket:
                socket.send_json(_subscribe(space))
                assert socket.receive_json()["type"] == "snapshot"
                monkeypatch.setattr(owner, "writers_publish", lambda: False)
                for _ in range(10):
                    assert socket.receive_json()["type"] == "heartbeat"
        assert closed.value.code == 4404
