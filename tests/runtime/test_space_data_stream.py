"""The space update hub: loop-owned subscribers, viewer isolation, caps, overflow, revocation."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.runtime import space_data_stream as hub_module
from omnigent.runtime.space_data_stream import CLOSE_MOVED, SpaceUpdateHub

SPACE = "a" * 32
CHANGE = {"collection": "cards", "id": "r1", "version": "v1", "deleted": False}


async def _next(subscriber: hub_module.Subscriber) -> tuple[str, object]:
    return await asyncio.wait_for(subscriber.queue.get(), timeout=5)


async def test_a_shared_change_from_another_thread_reaches_every_socket() -> None:
    hub = SpaceUpdateHub()
    first = hub.subscribe(SPACE, "alice-key", "alice")
    second = hub.subscribe(SPACE, "bob-key", "bob")
    assert first is not None and second is not None

    thread = threading.Thread(target=hub.publish, args=(SPACE, "shared", CHANGE, "alice-key"))
    thread.start()
    thread.join()

    assert await _next(first) == ("change", {"scope": "shared", **CHANGE})
    assert await _next(second) == ("change", {"scope": "shared", **CHANGE})


async def test_a_viewer_change_reaches_only_its_viewers_sockets() -> None:
    hub = SpaceUpdateHub()
    owner = hub.subscribe(SPACE, "alice-key", "alice")
    other = hub.subscribe(SPACE, "bob-key", "bob")

    hub.publish(SPACE, "viewer", CHANGE, "alice-key")
    await asyncio.sleep(0)

    assert await _next(owner) == ("change", {"scope": "viewer", **CHANGE})
    assert other.queue.empty()


async def test_another_space_gets_nothing() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe("b" * 32, "alice-key", "alice")

    hub.publish(SPACE, "shared", CHANGE, "alice-key")
    await asyncio.sleep(0)

    assert subscriber.queue.empty()


async def test_a_viewer_past_the_cap_is_refused_until_a_socket_leaves() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1)
    first = hub.subscribe(SPACE, "alice-key", "alice")

    assert hub.subscribe(SPACE, "alice-key", "alice") is None
    hub.unsubscribe(first)
    assert hub.subscribe(SPACE, "alice-key", "alice") is not None


async def test_closing_a_space_ends_its_sockets_with_the_code_from_another_thread() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice-key", "alice")

    thread = threading.Thread(target=hub.close_space, args=(SPACE,))
    thread.start()
    thread.join()

    assert await _next(subscriber) == ("close", CLOSE_MOVED)


async def test_revoking_a_user_reaches_only_that_user_and_the_space() -> None:
    hub = SpaceUpdateHub()
    bob = hub.subscribe(SPACE, "bob-key", "bob")
    alice = hub.subscribe(SPACE, "alice-key", "alice")
    elsewhere = hub.subscribe("b" * 32, "bob-key", "bob")

    thread = threading.Thread(target=hub.revoke_user, args=(SPACE, "bob"))
    thread.start()
    thread.join()

    assert await _next(bob) == ("revoked", None)
    assert alice.queue.empty()
    assert elsewhere.queue.empty()


async def test_a_full_queue_ends_the_socket_and_later_events_are_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hub_module, "MAX_QUEUED_EVENTS", 2)
    hub = SpaceUpdateHub()
    subscriber = hub_module.Subscriber(SPACE, "alice-key", "alice")
    subscriber.queue = asyncio.Queue(maxsize=2)
    hub._by_space[SPACE] = {subscriber}
    hub._loop = asyncio.get_running_loop()

    for version in ("v1", "v2", "v3", "v4"):
        hub.publish(SPACE, "shared", {**CHANGE, "version": version}, "alice-key")
        await asyncio.sleep(0)

    assert subscriber.overflowed
    assert await _next(subscriber) == ("close", CLOSE_MOVED)
    assert subscriber.queue.empty()


async def test_a_publish_before_any_socket_is_dropped() -> None:
    SpaceUpdateHub().publish(SPACE, "shared", CHANGE, "alice-key")  # must not raise


async def test_a_publish_after_the_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()
    hub.subscribe(SPACE, "alice-key", "alice")
    closed = asyncio.new_event_loop()
    closed.close()
    hub._loop = closed

    hub.publish(SPACE, "shared", CHANGE, "alice-key")  # must not raise
