"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import collections
import contextlib
import gc
import io
import itertools
import os
import re
import threading
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.feature_flags import resolve_feature_flags
from omnigent.spaces.ownership import SpaceOwnership
from omnigent.stores.space_store.cache import SpaceCache
from tests._helpers.file_access import posix_path, record_file_access
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.routes import test_spaces_routes as spaces_routes_tests
from tests.server.routes.test_spaces_routes import ALICE, _app, _as, _published, _rpc

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _no_flag_warmup(monkeypatch: pytest.MonkeyPatch) -> None:
    # Most cases exercise the cache right after the flag is on; the warm-up has its own test.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)


# The space routes' store fixture, shared with those tests.
stores = spaces_routes_tests.stores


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
    # With the feature off, writes and reads reach the store's files, the provider is never asked,
    # and responses carry no routing key. The write deadline is already over, and writes still
    # succeed: nothing is fenced with the feature off. Also after the feature was on with a
    # provider that gives no epoch, attested for the first time (which owes a reset), withdrew
    # its attestation, and moved the space: the reset waits for the feature, and no drain
    # follows, since nothing was ever cached.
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
    expected = {"account registration": 4, "deleted account check": 2}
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


async def test_a_catch_up_cancelled_before_its_job_starts_still_releases_its_reservation(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    offset = _shifted_clock(monkeypatch, process_wide=True)
    owner = _Ownership(True)
    owner_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    # One worker, occupied: the catch-up's job queues behind the blocker and is cancelled first.
    executor = ThreadPoolExecutor(max_workers=1)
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
            await poll_until_async(
                lambda: executor._work_queue.qsize() == 1, timeout_s=5, interval_s=0.01
            )
            queued.cancel()
            # The request has ended, cancelled, while its catch-up job still waits for the worker.
            with contextlib.suppress(asyncio.CancelledError):
                await queued
            assert executor._work_queue.qsize() == 1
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
    from omnigent.server import spaces as spaces_routes

    [gate] = {
        type(route)._owner_gate
        for route in app.routes
        if getattr(type(route), "_owner_gate", spaces_routes._no_owner_gate)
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


async def test_a_write_started_with_the_feature_off_bars_cached_serving_after_it_turns_on(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write is held before its record commit, the feature turns on, and a read runs. The
    # commit then lands and the write is held again, after it, before the request finishes.
    app = _app(stores, tmp_path, features="spaces")
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    real_link = os.link
    armed = {"on": False}
    entered = threading.Event()
    resume_commit = threading.Event()
    committed = threading.Event()
    resume_after_commit = threading.Event()

    def held_link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if (
            armed["on"]
            and "/data/cards/" in posix_path(target)
            and "/.creates/" not in posix_path(target)
        ):
            armed["on"] = False
            entered.set()
            resume_commit.wait(10)
            result = real_link(source, target, *args, **kwargs)
            committed.set()
            resume_after_commit.wait(10)
            return result
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "link", held_link)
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

        armed["on"] = True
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
                headers=_as(ALICE),
            )
        )
        try:
            await _reached(entered, write)
            app.state.feature_flags = on
            # The first read after the feature is on warms up; the second may cache the old value.
            await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            before_commit = await client.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            resume_commit.set()
            await _reached(committed, write)
            after_commit = await client.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
            resume_after_commit.set()
            assert (await asyncio.wait_for(write, 10)).status_code == 200
        finally:
            # Released on every path, so a failing test never leaves the write or the loop waiting.
            resume_commit.set()
            resume_after_commit.set()

    assert before_commit.json()["result"]["value"] == {"title": "v1"}
    assert after_commit.json()["result"]["value"] == {"title": "v2"}


async def test_a_read_during_a_fallback_write_held_at_commit_is_not_admitted_to_the_cache(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The catch-up is queued behind a blocked executor while the space changes hands; it finds
    # the acquisition moved and falls back to a tracked write, held at its filesystem commit. A
    # read during the hold must add nothing to the owner cache, and the read after it sees v2.
    from concurrent.futures import ThreadPoolExecutor

    # Only the router's clock moves; the write deadline keeps real time.
    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    owner_cache = _owner_cache_of(app)
    # Both workers are blocked, so the catch-up queues; the write's own worker call runs after it.
    executor = ThreadPoolExecutor(max_workers=2)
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
            await poll_until_async(
                lambda: executor._work_queue.qsize() == 1, timeout_s=5, interval_s=0.01
            )
            assert executor._work_queue.qsize() == 1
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
        from concurrent.futures import ThreadPoolExecutor

        pool = ThreadPoolExecutor()
        queued = threading.Event()
        real_submit = pool.submit

        submitted: list[Any] = []

        def signalling_submit(fn: Any, /, *args: Any, **keywords: Any) -> Any:
            job = real_submit(fn, *args, **keywords)
            submitted.append(job)
            queued.set()
            return job

        pool.submit = signalling_submit  # type: ignore[method-assign]
        asyncio.get_running_loop().set_default_executor(pool)
        holder, release = _hold_lock(_owner_cache_of(app))
        try:
            completing = asyncio.create_task(client.get(base, headers=_as(ALICE)))
            await poll_until_async(queued.is_set, timeout_s=10, interval_s=0.01)
            # Requests overlapping the completion must not start another drain. Each is admitted
            # and queues its own job behind the held lock before the lock is released.
            admitted = len(submitted)
            pending = [asyncio.create_task(client.get(base, headers=_as(ALICE))) for _ in range(3)]
            await poll_until_async(
                lambda: len(submitted) >= admitted + 3, timeout_s=10, interval_s=0.01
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
    from concurrent.futures import ThreadPoolExecutor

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
        executor = ThreadPoolExecutor(max_workers=2)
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
        await poll_until_async(
            lambda: executor._work_queue.qsize() == 1, timeout_s=5, interval_s=0.01
        )
        assert executor._work_queue.qsize() == 1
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
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    offset = _shifted_clock(monkeypatch)
    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 300.0)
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
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    from concurrent.futures import ThreadPoolExecutor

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
        # after it starts queued behind a busy worker. The warm-up is zero here, so only the
        # pending reset keeps a read of another space from the cache from before. The first
        # request is cancelled while its reset waits; once the reset runs, the cache serves again.
        other, other_base, other_record = await _published_record(client)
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
        held = ThreadPoolExecutor(max_workers=1)
        release_blocker = threading.Event()
        try:
            loop.set_default_executor(held)
            blocker_running = threading.Event()
            held.submit(lambda: (blocker_running.set(), release_blocker.wait(10)))
            assert blocker_running.wait(10)
            first = asyncio.create_task(
                client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
            )
            await poll_until_async(
                lambda: held._work_queue.qsize() == 1, timeout_s=5, interval_s=0.01
            )
            # Later jobs run at once on another executor; the reset still waits for its worker.
            loop.set_default_executor(ThreadPoolExecutor(max_workers=4))
            concurrent = await client.post(other_base, json=get_other, headers=_as(ALICE))
            first.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await first
            assert held._work_queue.qsize() == 1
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
    monkeypatch: pytest.MonkeyPatch,
    first_after_return: str,
) -> None:
    # The warm-up is shorter than an entry's max age, so only the drop when attestation returns
    # keeps a space nobody read while it was withdrawn from serving its old value. The first
    # request after it returns may be a write refused because its own space's owner is unknown:
    # the drop it carries still runs, with the epoch unchanged and with a higher one.
    from omnigent.server import spaces as spaces_routes

    offset = _shifted_clock(monkeypatch)
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 10.0)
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
        offset[0] += 11  # the first warm-up is over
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
        offset[0] += 11  # the restarted warm-up is over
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
        offset[0] += 11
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


async def test_a_cached_read_never_admits_a_value_an_uncached_rename_is_still_replacing(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rename runs uncached during the grace period and stalls after its commit. Reads during
    # the stall must see the committed name, not a record the cache filled before the commit.

    # Only the router's clock moves; the write deadline keeps real time.
    offset = _shifted_clock(monkeypatch)
    started = threading.Event()
    commit_gate = threading.Event()
    committed = threading.Event()
    finish_gate = threading.Event()
    real_replace = os.replace
    armed = {"on": False}  # armed once the setup is done, just before the rename

    def replace_in_steps(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        # The rename's metadata commit (the replace onto space.json): held before it, and again
        # after it has committed, so the rename is still in flight while reads run.
        if armed["on"] and posix_path(target).endswith("/space.json"):
            armed["on"] = False
            started.set()
            commit_gate.wait(10)
            result = real_replace(source, target, *args, **kwargs)
            committed.set()
            finish_gate.wait(10)
            return result
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", replace_in_steps)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}"
        await _notified(owner.notify_acquired, space["id"])

        armed["on"] = True
        rename = asyncio.create_task(
            client.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        )
        try:
            assert await asyncio.to_thread(started.wait, 10)
            offset[0] += 46  # the grace period is over while the rename is still in flight
            before_commit = await client.get(base, headers=_as(ALICE))
            assert before_commit.json()["name"] == "Board"

            commit_gate.set()
            assert await asyncio.to_thread(committed.wait, 10)
            after_commit = await client.get(base, headers=_as(ALICE))
            assert after_commit.json()["name"] == "Gamma"
        finally:
            # Released and settled on every path, so a failed check leaves no rename waiting.
            commit_gate.set()
            finish_gate.set()
            renamed = await rename
        assert renamed.status_code == 200, renamed.text
        assert (await client.get(base, headers=_as(ALICE))).json()["name"] == "Gamma"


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
    # The deadline runs from admission: a body that arrives after it refuses the write before any
    # file is created, even though ownership is confirmed. That holds for a request that names no
    # space too, such as a create or a template use, also when it is the first request after the
    # feature turns off, which starts the drain, and when the provider does not attest, so nothing
    # is cached but writes are still fenced.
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
    from concurrent.futures import ThreadPoolExecutor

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


@pytest.mark.parametrize("notifications", ["applied", "loss-only"])
async def test_a_write_admitted_before_a_reacquisition_is_refused_after_it(
    stores: SimpleNamespace, tmp_path: Path, notifications: str
) -> None:
    # Ownership is lost and taken back while the body is still to arrive: the write was admitted
    # under the earlier acquisition, so it is refused even though ownership is confirmed now.
    # With "loss-only", a space owned from the start (no acquisition notice) is lost while
    # owns() still answers True, and the loss is applied first. A change still queued when the
    # write reaches its fence is the stalled-notifier test's.
    gate = asyncio.Event()
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    held = _HeldBodies(app, gate)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=held), base_url="http://test"
    ) as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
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
        if notifications == "applied":
            await _notified(owner.notify_lost, space["id"])
            await _notified(owner.notify_acquired, space["id"])
            gate.set()
        else:
            await _notified(owner.notify_lost, space["id"])  # owns() keeps answering True
            applied = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
            assert applied.status_code == 200  # a request of the space applied the loss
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
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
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
            reading.cancel()
            await asyncio.sleep(0.05)
            reading.cancel()  # a second cancellation while the request settles
            release.set()
            with contextlib.suppress(asyncio.CancelledError):
                await reading
            # The request has ended; its shielded finish may still be settling the worker.
            finishing = [
                task
                for task in asyncio.all_tasks()
                if getattr(task.get_coro(), "__name__", None) == "_finish_request"
            ]
            settled, _ = await asyncio.wait(finishing, timeout=10) if finishing else (set(), None)
            assert len(settled) == len(finishing)
            gc.collect()  # an unretrieved worker failure is reported when its task is freed
        finally:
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
