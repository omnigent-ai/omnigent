"""The owner cache on the spaces routes: routing keys, ownership refusals and cached reads."""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import itertools
import os
import re
import threading
import time
from collections.abc import Awaitable, Callable, Iterable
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
from tests._helpers.polling import poll_until_async
from tests._helpers.statements import is_write_statement, recorded_statements
from tests.server.routes import test_spaces_routes as spaces_routes_tests
from tests.server.routes.test_spaces_routes import ALICE, BOB, _app, _as, _published, _rpc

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


def _record_store_access(
    monkeypatch: pytest.MonkeyPatch, root: Path
) -> tuple[list[str], list[str]]:
    """Record the files opened for reading and the directories scanned under *root*."""
    opened: list[str] = []
    scanned: list[str] = []
    real_open = io.open
    real_scandir = os.scandir

    def recording_open(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        if "r" in mode and "b" in mode and str(file).startswith(str(root)):
            opened.append(str(file))
        return real_open(file, mode, *args, **kwargs)

    def recording_scandir(path="."):  # type: ignore[no-untyped-def]
        if str(path).startswith(str(root)):
            scanned.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(io, "open", recording_open)
    monkeypatch.setattr(os, "scandir", recording_scandir)
    return opened, scanned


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

    def owns(self, space_id: str) -> bool | None:
        self.asked.append(space_id)
        return self.answer

    def cache_epoch(self) -> int | None:
        return self.epoch

    def writers_fenced(self) -> bool:
        self.fence_checks += 1
        return self.attested


async def test_an_owned_space_through_unknown_and_lost_ownership(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # One space through owned, lost, unknown and not-owned answers.
    class _Keyed(_Ownership):
        def routing_key(self, workspace_id: str | None, space_id: str) -> str:
            return "f" * 32

    owner = _Keyed(True)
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
        # ownership still reads as held, the next read is fresh.
        cached = await owned.post(
            rpc, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert cached.json()["result"]["value"] == {"title": "v1"}
        owner.notify_lost(space["id"])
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
        for refused in (refused_rename, refused_create):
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


async def test_losses_applied_before_their_notifier_returns_leave_no_bookkeeping(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Each loss is applied by the event loop before the notifying call has returned, and no
    # request ever comes for the spaces: what the router keeps for them must still end, so many
    # distinct losses retain no more than as many losses of one space.
    import tracemalloc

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

        async def retained_by(space_ids: list[str]) -> int:
            gc.collect()
            tracemalloc.start()
            try:
                before = tracemalloc.get_traced_memory()[0]
                await asyncio.to_thread(lambda: [owner.notify_lost(sid) for sid in space_ids])
                gc.collect()
                return tracemalloc.get_traced_memory()[0] - before
            finally:
                tracemalloc.stop()

        one_space = await retained_by(["f" * 32] * 2000)
        distinct = await retained_by([f"{index:032x}" for index in range(2000)])

    # 2,000 distinct spaces: a lasting entry for each would retain a few hundred kilobytes.
    assert distinct - one_space < 60_000, (distinct, one_space)


REFUSAL_GRID = [
    # (ownership answer, request kind, status, error code or detail reason)
    pytest.param(False, "rpc-list", 400, "wrong_replica", id="not-owner-rpc-read"),
    pytest.param(None, "rpc-create", 503, "ownership_unknown", id="unknown-rpc-write"),
]


@pytest.mark.parametrize(("answer", "kind", "status", "refusal"), REFUSAL_GRID)
async def test_a_zero_epoch_stops_caching_but_each_request_kind_still_meets_its_ownership(
    stores: SimpleNamespace,
    tmp_path: Path,
    answer,
    kind: str,
    status: int,
    refusal: str | None,
) -> None:
    # A zero epoch stops caching, but ownership routing and unknown-owner refusals still apply.
    # The same answers with a cache epoch are met by the ownership journey above.
    owner = _Ownership(True, epoch=0)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        owner.answer = answer
        if kind == "rpc-list":
            response = await client.post(
                f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
            )
        else:
            response = await client.post(
                f"/v1/spaces/{space['id']}/rpc",
                json=_rpc(space, "create", value={"title": "Ship"}, operation_id="c1"),
                headers=_as(ALICE),
            )
        if kind == "rpc-create":
            # An owned write is persisted; a refused one left nothing.
            owner.answer = True
            readback = await client.post(
                f"/v1/spaces/{space['id']}/rpc", json=_rpc(space, "list"), headers=_as(ALICE)
            )
            assert [item["value"] for item in readback.json()["result"]["items"]] == (
                [{"title": "Ship"}] if status == 200 else []
            )

    assert response.status_code == status, response.text
    if refusal == "wrong_replica":
        error = response.json()["error"]
        assert error["code"] == "wrong_replica"
        assert _ROUTING_KEY.fullmatch(error["details"]["routing_key"])
    elif refusal is not None:
        assert response.json()["error"]["details"]["reason"] == refusal
        assert response.json()["error"]["details"]["retryable"] is True


async def test_the_off_path_makes_no_ownership_call(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # With the feature off, writes and reads reach the store's files, the provider is never asked,
    # and responses carry no routing key. The write deadline is already over, and writes still
    # succeed: nothing is fenced with the feature off.
    from omnigent.server import spaces as spaces_routes

    monkeypatch.setattr(spaces_routes, "SPACE_WRITE_DEADLINE_SECONDS", 0.0)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces", ownership=owner)
    opened, scanned = _record_store_access(monkeypatch, tmp_path)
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
    assert len(on_statements) == len(off_statements), (on_statements, off_statements)

    assert readback.json()["result"]["value"] == {"title": "v2"}
    assert "routing_key" not in readback.json()
    assert info["space_routing_key"] is False  # clients aren't told to send a routing key
    assert [item["id"] for item in listed.json()["result"]["items"]] == [record["id"]]
    # The read and the listing went to the store's files, not to memory.
    assert any(path.endswith(".json") for path in opened)
    assert scanned
    # The provider boundary: no ownership lookup and no fence check.
    assert owner.asked == []
    assert owner.fence_checks == 0


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "nothing-cached"])
async def test_a_refusal_keeps_the_event_loop_running_while_another_thread_holds_the_cache_lock(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    # A refusal for a space with cached entries drops them in a worker, which waits for the lock;
    # a refusal for a space with nothing cached answers without waiting for it at all.
    caches = _record_owner_caches(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if cached:
            space = await _published(client)
            path = f"/v1/spaces/{space['id']}/rpc"
            body = _rpc(space, "list")
            await client.post(path, json=body, headers=_as(ALICE))  # warm
        else:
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
        holder, release = _hold_lock(caches[-1])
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

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "wrong_replica"
    gaps = [later - earlier for earlier, later in itertools.pairwise(ticks)]
    assert ticks[-1] > started, "the event loop did not run after the refusal"
    assert max(gaps) < 1.0, f"the event loop stalled for {max(gaps):.2f}s"
    if not cached:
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
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        owner.notify_acquired(space["id"])
        # A read inside the grace period: it must not fill the cache, or the next read would be
        # served from it.
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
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


@pytest.mark.parametrize(
    ("path_suffix", "publish"),
    [("", True), ("?if_unbuilt=true", False)],
    ids=["unconditional-raises", "conditional-raises"],
)
async def test_a_deleted_space_leaves_no_cached_copy_however_its_delete_ends(
    stores: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    path_suffix: str,
    publish: bool,
) -> None:
    # The owner-index unlink fails after the directory move: the delete has committed.
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    original_unlink = Path.unlink
    space_ids: list[str] = []

    def failing_unlink(self: Path, *args: Any, **keywords: Any) -> None:
        if space_ids and str(self).endswith(space_ids[0]):
            raise PermissionError("synthetic failure unlinking the owner index")
        return original_unlink(self, *args, **keywords)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        if publish:
            space = await _published(client)
        else:
            created = await client.post("/v1/spaces", json={"name": "Draft"}, headers=_as(ALICE))
            space = {"id": created.json()["id"]}
        space_ids.append(space["id"])
        base = f"/v1/spaces/{space['id']}"
        assert (await client.get(base, headers=_as(ALICE))).status_code == 200  # warm
        monkeypatch.setattr(Path, "unlink", failing_unlink)
        with pytest.raises(PermissionError):
            await client.delete(f"{base}{path_suffix}", headers=_as(ALICE))
        monkeypatch.setattr(Path, "unlink", original_unlink)
        after = await client.get(base, headers=_as(ALICE))

    assert after.status_code == 404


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
            owner.notify_acquired(space["id"])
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
            release_blocker.set()
            with contextlib.suppress(asyncio.CancelledError):
                await queued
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
    # The owner's agent reads her space through her private session, and a viewer through his
    # grant on the space, until the owner has it cached. Then her grant on the session and his
    # grant on the space are revoked: the next reads must be refused just as an owner without the
    # cache refuses them. The cache keeps space data, never an authorization decision.
    owner = _Ownership(True)
    owned_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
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
        shared = await owned.put(
            f"/v1/spaces/{space['id']}/permissions",
            json={"user_id": BOB, "level": 1},
            headers=_as(ALICE),
        )
        assert shared.status_code == 200, shared.text
        for _ in range(2):  # metadata and data, the second time from the owner's cache
            viewer_metadata = await owned.get(f"/v1/spaces/{space['id']}", headers=_as(BOB))
            viewer_read = await owned.post(
                rpc, json=_rpc(space, "get", id=record_id), headers=_as(BOB)
            )
        assert viewer_metadata.status_code == 200, viewer_metadata.text
        assert viewer_read.json()["result"]["value"] == {"title": "v1"}

        assert stores.permissions.revoke(ALICE, session.id) is True
        revoked = await owned.delete(
            f"/v1/spaces/{space['id']}/permissions/{BOB}", headers=_as(ALICE)
        )
        assert revoked.status_code == 204, revoked.text
        owned_after = await owned.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=agent_headers
        )
        plain_after = await plain.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=agent_headers
        )
        viewer_metadata_after = await owned.get(f"/v1/spaces/{space['id']}", headers=_as(BOB))
        viewer_read_after = await owned.post(
            rpc, json=_rpc(space, "get", id=record_id), headers=_as(BOB)
        )
        # The owner herself, outside any session, still reads her space.
        direct = await owned.post(rpc, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))

    assert owned_after.status_code == plain_after.status_code
    assert owned_after.status_code in {403, 404}, owned_after.text
    assert owned_after.json()["error"]["code"] == plain_after.json()["error"]["code"]
    assert "result" not in owned_after.json()
    for refused in (viewer_metadata_after, viewer_read_after):
        assert refused.status_code in {403, 404}, refused.text
        assert "result" not in refused.json() and "v1" not in refused.text
    assert direct.json()["result"]["value"] == {"title": "v1"}


def _record_owner_caches(monkeypatch: pytest.MonkeyPatch) -> list[SpaceCache]:
    """Keep every SpaceCache an app builds, so a test can hold the router's real cache lock."""
    created: list[SpaceCache] = []
    real_init = SpaceCache.__init__

    def recording_init(self, *args, **keywords):  # type: ignore[no-untyped-def]
        real_init(self, *args, **keywords)
        created.append(self)

    monkeypatch.setattr(SpaceCache, "__init__", recording_init)
    return created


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
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces", ownership=owner)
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
            and "/data/cards/" in os.fspath(target)
            and "/.creates/" not in os.fspath(target)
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


async def test_the_event_loop_keeps_running_while_acquisition_work_waits_on_the_cache_lock(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The owner cache's lock is held by another thread, and an acquisition notified for a space
    # waits on it. A request for another space passes the gate on the event loop. The loop must
    # keep running meanwhile: it must not take a lock that a worker thread holds.
    created = _record_owner_caches(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
        holder, release = _hold_lock(created[-1])  # the cache this app's router built
        notifier = threading.Thread(
            target=lambda: (owner.notify_lost(space["id"]), owner.notify_acquired(space["id"]))
        )
        notifier.start()

        ticks: list[float] = []

        async def ticker() -> None:
            while True:
                ticks.append(time.monotonic())
                await asyncio.sleep(0.01)

        ticking = asyncio.create_task(ticker())
        for _ in range(500):  # the loop ticks before the request, so the window is measured
            if len(ticks) >= 3:
                break
            await asyncio.sleep(0.01)
        owner.answer = False  # this replica does not own the other space: refused at the gate
        unrelated = await client.get(f"/v1/spaces/{'c' * 32}", headers=_as(ALICE))
        await asyncio.sleep(0.05)  # a tick after the request, so a stall during it shows as a gap
        ticking.cancel()
        release.set()
        holder.join(10)
        notifier.join(10)

    assert unrelated.status_code == 400, unrelated.text
    assert unrelated.json()["error"]["code"] == "wrong_replica"
    # The loop ticked throughout the wait; a stall would show as a long gap between ticks.
    assert len(ticks) >= 2, "the event loop did not run while the acquisition waited"
    gaps = [later - earlier for earlier, later in itertools.pairwise(ticks)]
    assert max(gaps) < 1.0, f"the event loop stalled for {max(gaps):.2f}s"


async def test_a_read_during_a_fallback_write_held_at_commit_is_not_admitted_to_the_cache(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The catch-up is queued behind a blocked executor while the space changes hands; it finds
    # the acquisition moved and falls back to a tracked write, held at its filesystem commit. A
    # read during the hold must add nothing to the owner cache, and the read after it sees v2.
    from concurrent.futures import ThreadPoolExecutor

    # Only the router's clock moves; the write deadline keeps real time.
    offset = _shifted_clock(monkeypatch)
    caches = _record_owner_caches(monkeypatch)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    owner_cache = caches[0]
    # Both workers are blocked, so the catch-up queues; the write's own worker call runs after it.
    executor = ThreadPoolExecutor(max_workers=2)
    release_blocker = threading.Event()
    workers_started: list[int] = []
    entered = threading.Event()
    resume_commit = threading.Event()
    armed = {"on": False}
    real_link = os.link

    def held_link(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if armed["on"] and "/data/cards/" in os.fspath(target):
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
            owner.notify_acquired(space["id"])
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
            owner.notify_lost(space["id"])
            owner.notify_acquired(space["id"])  # a new acquisition, inside its grace period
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
    caches = _record_owner_caches(monkeypatch)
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

        # The completing request resets the epoch in a worker that waits for the cache lock.
        holder, release = _hold_lock(caches[-1])
        completing = asyncio.create_task(client.get(base, headers=_as(ALICE)))
        await asyncio.sleep(0.2)
        # Requests overlapping the completion must not start another drain.
        overlapping = await asyncio.gather(
            *(client.get(base, headers=_as(ALICE)) for _ in range(3))
        )
        release.set()
        holder.join(10)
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


async def test_a_grace_period_is_measured_from_the_notification_not_the_next_request(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The acquisition is notified and the grace period passes before the first request. That
    # request catches up and caches the value, so a later external write is not seen until max age.

    offset = _shifted_clock(monkeypatch)
    owner = _Ownership(True)
    owned_app = _app(
        stores, tmp_path / "owner", features="spaces,space_owner_cache", ownership=owner
    )
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owned_app), base_url="http://test"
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
        owner.notify_acquired(space["id"])
        offset[0] += 46  # the grace period is over before the owner's next request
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

    assert cached.json()["result"]["value"] == {"title": "v1"}


async def test_an_uncached_rpc_bars_cached_serving_only_until_its_body_shows_a_read(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An RPC's method is in its body, so one admitted uncached holds the write barrier until
    # its body arrives: before that it could still be a write. Once it shows a read, the barrier
    # goes back and cached serving resumes, while that read is still running.
    offset = _shifted_clock(monkeypatch, process_wide=True)
    real_open = io.open
    hold = {"armed": False}
    reading, finish_reading = threading.Event(), threading.Event()

    def held_store_read(file: Any, *args: Any, **keywords: Any) -> Any:
        if hold["armed"] and "/data/cards/" in str(file):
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
        owner.notify_acquired(space["id"])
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
    owner = _Ownership(True)
    transport = httpx.ASGITransport(
        app=_app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    )
    opened, scanned = _record_store_access(monkeypatch, tmp_path)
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
        owner.notify_acquired(space["id"])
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
        owner.notify_lost(space["id"])
        owner.notify_acquired(space["id"])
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
        # Read during the warm-up: must go to the store, and must leave nothing to be served later.
        during = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        assert during.json()["result"]["value"] == {"title": "v1"}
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

        offset[0] += 301
        after = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert after.json()["result"]["value"] == {"title": "v2"}


async def test_a_cache_from_before_a_flag_off_period_is_not_served_after_it_is_on_again(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    owner = _Ownership(True)
    on = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces,space_owner_cache"})
    off = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )  # warm

        app.state.feature_flags = off
        # Written while the feature is off, so the cache is not involved in this write.
        replaced = await client.post(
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


async def _cached_then_written_elsewhere(
    owner: httpx.AsyncClient, other: httpx.AsyncClient
) -> tuple[dict, str, str]:
    """Create a record through the owner, read it once so the owner may cache it, and then
    replace it through *other* (a writer that bypasses the owner). Returns the space, the
    record ID and the value the owner's first read gave."""
    space = await _published(owner)
    base = f"/v1/spaces/{space['id']}/rpc"
    created = await owner.post(
        base,
        json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
        headers=_as(ALICE),
    )
    record = created.json()["result"]
    await owner.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))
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
    return space, record["id"], base


@pytest.mark.parametrize(
    ("provider", "seen"),
    [("default-unattested", "v2"), ("default-attested", "v1"), ("custom-without-an-epoch", "v2")],
)
async def test_the_owner_cache_serves_only_when_the_provider_attests_the_write_fence(
    stores: SimpleNamespace, tmp_path: Path, provider: str, seen: str
) -> None:
    # The flag alone is not enough: the default provider caches only when the operator attests,
    # and a provider that gives no cache epoch, so cannot tell a write made while this replica
    # was off, is read through the store.
    choice = (
        {"ownership": _Ownership(True, epoch=None)}
        if provider == "custom-without-an-epoch"
        else {"single_process": provider == "default-attested"}
    )
    owner_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache", **choice)
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as owned,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space, record_id, base = await _cached_then_written_elsewhere(owned, other)
        answer = await owned.post(base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))

    # Served from the owner's cache (the stale value) only when the write fence was attested.
    assert answer.json()["result"]["value"] == {"title": seen}


async def test_withdrawn_attestation_stops_cached_serving_until_a_warm_up_after_it_returns(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The warm-up is shorter than an entry's max age, so only the drop when attestation returns
    # keeps a space nobody read while it was withdrawn from serving its old value.
    from omnigent.server import spaces as spaces_routes

    offset = _shifted_clock(monkeypatch)
    monkeypatch.setattr(spaces_routes, "SPACE_OWNER_FLAG_WARMUP_SECONDS", 10.0)
    owner = _Ownership(True, attested=True)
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
        spaces = {"read": await _published(owned), "untouched": await _published(owned)}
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

        await read()  # the owner caches v1 of both spaces
        await read("untouched")
        await write_elsewhere("v2")
        assert await read() == {"title": "v1"}  # served from the cache
        owner.attested = False
        assert await read() == {"title": "v2"}  # withdrawn: read from the store
        await write_elsewhere("u2", "untouched")  # a write the owner never sees
        owner.attested = True  # attestation returns and restarts the warm-up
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


async def test_a_replica_that_never_saw_the_off_period_drops_its_cache_at_the_next_epoch(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another replica writes while this one sees no requests: its feature is off, so it writes
    # uncached and its epoch is 0. This replica serves its cached copy until the next epoch.
    monkeypatch.setattr("omnigent.server.spaces.SPACE_OWNER_FLAG_WARMUP_SECONDS", 0.0)
    replica = _Ownership(True, epoch=1)
    app_a = _app(stores, tmp_path / "a", features="spaces,space_owner_cache", ownership=replica)
    other = _app(stores, tmp_path / "b", features="spaces", ownership=_Ownership(True))
    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app_a), base_url="http://test") as a,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url="http://test") as b,
    ):
        space, record_id, base = await _cached_then_written_elsewhere(a, b)
        cached = await a.post(base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))
        replica.epoch = 2  # the next epoch: the feature is turned on again
        fetched = await a.post(base, json=_rpc(space, "get", id=record_id), headers=_as(ALICE))

    assert cached.json()["result"]["value"] == {"title": "v1"}
    assert fetched.json()["result"]["value"] == {"title": "v2"}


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
        if failing["on"] and os.fspath(target).endswith("/space.json"):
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


@pytest.mark.parametrize("repaired_by", ["owner", "other-replica"])
async def test_a_failed_rename_is_repaired_by_a_list_and_the_next_rename_succeeds(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, repaired_by: str
) -> None:
    # A rename writes its settings, then the metadata write fails at the filesystem. A list, by the
    # owner or by another replica, repairs the settings; the owner's next rename must then succeed
    # rather than conflict on a stale cached head.
    real_replace = os.replace
    armed = {"on": False}

    def failing_replace(source, target, *args, **kwargs):  # type: ignore[no-untyped-def]
        if armed["on"] and os.fspath(target).endswith("/space.json"):
            armed["on"] = False
            raise OSError("synthetic failure writing the metadata")
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(os, "replace", failing_replace)
    owner_app = _app(stores, tmp_path / "owner", features="spaces,space_owner_cache")
    other_app = _app(stores, tmp_path / "other", features="spaces")
    async with (
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=owner_app), base_url="http://test"
        ) as owner,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=other_app), base_url="http://test"
        ) as other,
    ):
        space = await _published(owner)
        base = f"/v1/spaces/{space['id']}"
        assert (await owner.get(base, headers=_as(ALICE))).status_code == 200

        armed["on"] = True
        with pytest.raises(OSError):
            await owner.patch(base, json={"name": "Beta"}, headers=_as(ALICE))
        repairer = owner if repaired_by == "owner" else other
        listed = await repairer.get("/v1/spaces", headers=_as(ALICE))
        assert listed.status_code == 200, listed.text
        assert (await owner.get(base, headers=_as(ALICE))).json()["name"] == "Board"

        renamed = await owner.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        assert renamed.status_code == 200, renamed.text
        assert renamed.json()["name"] == "Gamma"


async def test_turning_the_cache_off_drains_before_it_stops_serving_from_it(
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
        space = await _published(client)
        base = f"/v1/spaces/{space['id']}/rpc"
        created = await client.post(
            base,
            json=_rpc(space, "create", value={"title": "v1"}, operation_id="c1"),
            headers=_as(ALICE),
        )
        record = created.json()["result"]
        await client.post(base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE))

        def replace(version, value, operation_id):  # type: ignore[no-untyped-def]
            return client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version=version,
                    value={"title": value},
                    operation_id=operation_id,
                ),
                headers=_as(ALICE),
            )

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
        if armed["on"] and os.fspath(target).endswith("/space.json"):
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
        owner.notify_acquired(space["id"])

        armed["on"] = True
        rename = asyncio.create_task(
            client.patch(base, json={"name": "Gamma"}, headers=_as(ALICE))
        )
        await asyncio.to_thread(started.wait, 10)
        offset[0] += 46  # the grace period is over while the rename is still in flight
        before_commit = await client.get(base, headers=_as(ALICE))
        assert before_commit.json()["name"] == "Board"

        commit_gate.set()
        await asyncio.to_thread(committed.wait, 10)
        after_commit = await client.get(base, headers=_as(ALICE))
        assert after_commit.json()["name"] == "Gamma"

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


async def test_a_write_admitted_as_owner_is_refused_after_ownership_becomes_unknown(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The former owner admits a replace, then its body stalls. Ownership is lost (unknown), the
    # successor acquires the space and serves it past its grace period, and the body completes.
    # The write must be refused, and the successor must read the stored record, not its own cache.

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
        former_owner.notify_lost(space["id"])
        former_owner.answer = None
        successor_owner.notify_acquired(space["id"])
        offset[0] += 46
        assert (
            await successor.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
        ).status_code == 200
        # The feature is turned off before the body completes, with no request in between. The
        # admitted write keeps the fence it was admitted with.
        former_app.state.feature_flags = resolve_feature_flags({"OMNIGENT_FEATURES": "spaces"})
        gate.set()
        refused = await write
        assert refused.status_code == 503, refused.text
        # The loss retired the generation the write was admitted under, so it is refused as
        # moved, retryably, before its now unknown ownership is even asked.
        assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
        assert refused.json()["error"]["details"]["retryable"] is True
        read = await successor.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
        truth = await stored.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert truth.json()["result"]["value"] == {"title": "v1"}
    assert read.json()["result"]["value"] == {"title": "v1"}


async def test_a_delayed_body_uses_up_the_deadline_the_write_was_admitted_with(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deadline runs from admission: a body that arrives after it refuses the write before any
    # file is created, even though ownership is confirmed.
    from omnigent.stores.space_store import deadline as deadline_module

    real_monotonic = time.monotonic
    late = [0.0]
    # The write deadline's clock: moved past the deadline while the body is held.
    monkeypatch.setattr(
        deadline_module, "time", SimpleNamespace(monotonic=lambda: real_monotonic() + late[0])
    )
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
        late[0] += 60  # past the deadline, measured from admission, before the body arrives
        gate.set()
        refused = await write
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_requests_for_many_spaces_leave_no_ownership_state_behind(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # Unauthenticated, nonexistent, another store's and malformed space IDs pass the owner gate
    # on every request; what the gate keeps for them must end with each request, so callers
    # cannot grow it. Only memory the spaces routes and stores allocate is counted: the app's
    # per-request metrics and per-path caches are not theirs. The same number of requests for
    # one ID is the baseline.
    import tracemalloc

    from starlette.requests import Request

    from omnigent.server import spaces as spaces_routes

    owned_here = [
        tracemalloc.Filter(True, f"*{os.path.join('omnigent', 'server', 'spaces.py')}"),
        tracemalloc.Filter(True, f"*{os.path.join('omnigent', 'stores', 'space_store', '*')}"),
    ]

    async def retained_by(run: Callable[[], Awaitable[None]]) -> int:
        gc.collect()
        tracemalloc.start(1)  # attributed to the line that allocates
        try:
            before = tracemalloc.take_snapshot().filter_traces(owned_here)
            await run()
            gc.collect()
            after = tracemalloc.take_snapshot().filter_traces(owned_here)
        finally:
            tracemalloc.stop()
        return sum(stat.size_diff for stat in after.compare_to(before, "filename"))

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

        await over_http(range(50))  # warm whatever per-process state the routes keep
        one_over_http = await retained_by(lambda: over_http([999] * 400))
        distinct_over_http = await retained_by(lambda: over_http(range(1000, 1400)))

    [gate] = {
        type(route)._owner_gate
        for route in app.routes
        if getattr(type(route), "_owner_gate", spaces_routes._no_owner_gate)
        is not spaces_routes._no_owner_gate
    }

    async def at_the_gate(indexes: Iterable[int]) -> None:
        # Many more IDs at the gate itself, each ended as the route ends a refused request.
        for index in indexes:
            for space_id in (f"{index:032x}", f"x{index}", f"X{index}"):
                request = Request(
                    {
                        "type": "http",
                        "app": app,
                        "method": "GET",
                        "path": f"/v1/spaces/{space_id}",
                        "headers": [],
                        "query_string": b"",
                        "path_params": {"app_id": space_id},
                    }
                )
                decision = gate(request, space_id)
                assert decision.catch_up is None and decision.drop is None
                admission = getattr(request.state, "space_admission", None)
                assert (admission is not None) is spaces_routes.is_space_id(space_id)
                if admission is not None:
                    admission()

    await at_the_gate(range(200))
    one_at_the_gate = await retained_by(lambda: at_the_gate([9_999] * 1000))
    distinct_at_the_gate = await retained_by(lambda: at_the_gate(range(10_000, 11_000)))

    # A lasting entry per ID would retain tens of kilobytes more in either.
    assert distinct_over_http - one_over_http < 4096, (distinct_over_http, one_over_http)
    assert distinct_at_the_gate - one_at_the_gate < 4096, (distinct_at_the_gate, one_at_the_gate)


async def test_a_write_admitted_uncached_bars_cached_serving_from_the_step_that_admits_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # V is admitted uncached in the space's grace; U, a second write, is admitted uncached
    # because V is in flight. V then ends before U has run any step: U already counts, so a read
    # admitted now is not served or filled from the cache while U may still write.
    from starlette.requests import Request

    from omnigent.server import spaces as spaces_routes

    offset = _shifted_clock(monkeypatch, process_wide=True)
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        space = await _published(client)
    [gate] = {
        type(route)._owner_gate
        for route in app.routes
        if getattr(type(route), "_owner_gate", spaces_routes._no_owner_gate)
        is not spaces_routes._no_owner_gate
    }

    def admitted(method: str) -> tuple[Request, Any]:
        request = Request(
            {
                "type": "http",
                "app": app,
                "method": method,
                "path": f"/v1/spaces/{space['id']}",
                "headers": [],
                "query_string": b"",
                "path_params": {"app_id": space["id"]},
            }
        )
        return request, gate(request, space["id"])

    def end(request: Request) -> Awaitable[None] | None:
        # As the route ends a request that ran no worker: its count, then its admission.
        admission = getattr(request.state, "space_admission", None)
        if admission is not None:
            admission()
        release = getattr(request.state, "space_release", None)
        return release() if release is not None else None

    owner.notify_acquired(space["id"])
    v, v_decision = admitted("PATCH")
    offset[0] += 46  # the grace is over
    u, u_decision = admitted("PATCH")
    ended_v = end(v)
    assert ended_v is not None
    await ended_v
    r, r_decision = admitted("GET")
    end(r)
    ended_u = end(u)
    assert ended_u is not None
    await ended_u
    after, after_decision = admitted("GET")
    end(after)

    assert v_decision.cache is None and u_decision.cache is None
    assert r_decision.cache is None  # U counted from its admission, before any await of its own
    assert after_decision.cache is not None  # with U ended, cached serving resumes


async def test_a_notifier_stalled_part_way_leaves_the_loop_serving_and_the_fence_closed(
    stores: SimpleNamespace, tmp_path: Path
) -> None:
    # A loss notification stalls on its own thread after it has stamped the space and before
    # its change is queued. The event loop never waits on it: a read of the space is served at
    # once, and a write admitted before the notification is refused by its fence.
    import sys

    gate = asyncio.Event()
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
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
        notifier = threading.Thread(target=notify_lost, args=(space["id"],))
        notifier.start()
        try:
            await _reached(stalled, write)
            served = await asyncio.wait_for(
                client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE)), timeout=5
            )
            gate.set()
            refused = await asyncio.wait_for(write, timeout=10)
        finally:
            resume.set()
            await asyncio.to_thread(notifier.join, 10)
        readback = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )

    assert served.status_code == 200
    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


@pytest.mark.parametrize("notifications", ["applied", "still-queued", "loss-only"])
async def test_a_write_admitted_before_a_reacquisition_is_refused_after_it(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, notifications: str
) -> None:
    # Ownership is lost and taken back while the body is still to arrive: the write was admitted
    # under the earlier acquisition, so it is refused even though ownership is confirmed now.
    # With "still-queued", the notifications are queued but not applied when the write reaches
    # its fence. With "loss-only", a space owned from the start (no acquisition notice) is lost
    # while owns() still answers True, and the loss is applied first.
    from concurrent.futures import ThreadPoolExecutor

    gate = asyncio.Event()
    owner = _Ownership(True)
    app = _app(stores, tmp_path, features="spaces,space_owner_cache", ownership=owner)
    held = _HeldBodies(app, gate)
    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1)  # one worker: a job behind it runs after it
    loop.set_default_executor(executor)
    paused, resume = threading.Event(), threading.Event()
    record_id: list[str] = []
    real_open = io.open

    def pause_in_the_write(file: Any, *args: Any, **kwargs: Any) -> Any:
        # The write's own worker reads the record before it writes: hold it there once.
        if record_id and record_id[0] in str(file) and not paused.is_set():
            paused.set()
            resume.wait(10)
        return real_open(file, *args, **kwargs)

    try:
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
                owner.notify_lost(space["id"])
                owner.notify_acquired(space["id"])
                gate.set()
            elif notifications == "loss-only":
                owner.notify_lost(space["id"])  # owns() keeps answering True
                applied = await client.get(f"/v1/spaces/{space['id']}", headers=_as(ALICE))
                assert applied.status_code == 200  # a request of the space applied the loss
                gate.set()
            else:
                monkeypatch.setattr(io, "open", pause_in_the_write)
                record_id.append(record["id"])
                gate.set()
                await _reached(paused, write)  # bounded; a write failing first raises here

                def hold_the_loop() -> None:
                    # On the event loop thread: no queued change can be applied until this returns.
                    notifier = threading.Thread(
                        target=lambda: (
                            owner.notify_lost(space["id"]),
                            owner.notify_acquired(space["id"]),
                        )
                    )
                    notifier.start()
                    notifier.join()  # both notifications are done, and wait in the queue
                    resume.set()  # the write goes on to its fence
                    executor.submit(lambda: None).result(timeout=10)  # and has finished

                loop.call_soon(hold_the_loop)
            refused = await write
            readback = await client.post(
                base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
            )
    finally:
        resume.set()
        executor.shutdown(wait=True)  # the loop is per-test, so its default executor goes with it

    assert refused.status_code == 503, refused.text
    assert refused.json()["error"]["code"] == "WRITE_DEADLINE"
    assert readback.json()["result"]["value"] == {"title": "v1"}


async def test_repeated_cancellation_of_an_uncached_request_still_lets_cached_serving_resume(
    stores: SimpleNamespace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An uncached write stalls in the store and is cancelled twice while it settles. Its count must
    # still be released, so once the grace period is over the owner serves from its cache again.
    # Its version is stale, so once it settles it fails without committing anything.

    offset = _shifted_clock(monkeypatch)
    stalled = threading.Event()
    release = threading.Event()
    stalling = {"on": False}
    real_open = io.open

    def open_stalls_once(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
        # The first data-file read after the stall starts is held before the store opens the file.
        if stalling["on"] and "b" in mode and "/data/" in os.fspath(file):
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
        owner.notify_acquired(space["id"])  # grace period: this read is uncached

        stalling["on"] = True
        reading = asyncio.create_task(
            client.post(
                base,
                json=_rpc(
                    space,
                    "replace",
                    id=record["id"],
                    if_version="stale-version",
                    value={"title": "never committed"},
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
            await asyncio.sleep(0.2)
            gc.collect()  # an unretrieved worker failure is reported when its task is freed
        finally:
            loop.set_exception_handler(previous_handler)
        # The worker's failure was retrieved while the cancelled request settled.
        assert [context.get("message") for context in unobserved] == []

        offset[0] += 46  # grace over: the owner serves from its cache again
        first = await client.post(
            base, json=_rpc(space, "get", id=record["id"]), headers=_as(ALICE)
        )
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

    assert first.json()["result"]["value"] == {"title": "v1"}
    # Served from the owner's cache: the value written behind its back is not yet seen.
    assert second.json()["result"]["value"] == {"title": "v1"}
