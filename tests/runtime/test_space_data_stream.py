"""The space update hub: subscribers, viewer isolation, caps, overflow and closes."""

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


async def test_a_shared_change_reaches_every_socket_of_the_space_from_another_thread() -> None:
    hub = SpaceUpdateHub()
    first = hub.subscribe(SPACE, "alice")
    second = hub.subscribe(SPACE, "bob")
    assert first is not None and second is not None

    thread = threading.Thread(target=hub.publish, args=(SPACE, "shared", CHANGE, "alice"))
    thread.start()
    thread.join()

    assert await _next(first) == ("change", {"scope": "shared", **CHANGE})
    assert await _next(second) == ("change", {"scope": "shared", **CHANGE})


async def test_a_viewer_change_reaches_only_its_viewers_sockets() -> None:
    hub = SpaceUpdateHub()
    owner = hub.subscribe(SPACE, "alice")
    other = hub.subscribe(SPACE, "bob")

    hub.publish(SPACE, "viewer", CHANGE, "alice")

    assert await _next(owner) == ("change", {"scope": "viewer", **CHANGE})
    assert other.queue.empty()


async def test_a_space_other_than_the_subscribed_one_gets_nothing() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe("b" * 32, "alice")

    hub.publish(SPACE, "shared", CHANGE, "alice")
    await asyncio.sleep(0)

    assert subscriber.queue.empty()


async def test_a_viewer_past_the_cap_is_refused_until_a_socket_leaves() -> None:
    hub = SpaceUpdateHub(max_per_viewer=1)
    first = hub.subscribe(SPACE, "alice")

    assert hub.subscribe(SPACE, "alice") is None
    hub.unsubscribe(first)
    assert hub.subscribe(SPACE, "alice") is not None


async def test_closing_a_space_ends_its_sockets_with_the_code() -> None:
    hub = SpaceUpdateHub()
    subscriber = hub.subscribe(SPACE, "alice")

    thread = threading.Thread(target=hub.close_space, args=(SPACE,))
    thread.start()
    thread.join()

    assert await _next(subscriber) == ("close", CLOSE_MOVED)


async def test_a_full_queue_ends_the_socket_instead_of_dropping_changes_silently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hub_module, "MAX_QUEUED_EVENTS", 2)
    hub = SpaceUpdateHub()
    subscriber = hub_module.Subscriber(SPACE, "alice", asyncio.get_running_loop())
    subscriber.queue = asyncio.Queue(maxsize=2)
    with hub._lock:
        hub._by_space[SPACE] = {subscriber}

    for version in ("v1", "v2", "v3", "v4"):
        hub.publish(SPACE, "shared", {**CHANGE, "version": version}, "alice")
        await asyncio.sleep(0)

    assert subscriber.overflowed
    assert await _next(subscriber) == ("close", CLOSE_MOVED)
    assert subscriber.queue.empty()


async def test_a_publish_after_the_socket_loop_closed_is_ignored() -> None:
    hub = SpaceUpdateHub()
    loop = asyncio.get_running_loop()
    subscriber = hub_module.Subscriber(SPACE, "alice", loop)
    with hub._lock:
        hub._by_space[SPACE] = {subscriber}
    closed = asyncio.new_event_loop()
    closed.close()
    subscriber.loop = closed

    hub.publish(SPACE, "shared", CHANGE, "alice")  # must not raise
