"""The routing key a client sends for a space, and the single-process ownership default."""

from __future__ import annotations

import hashlib
import re

from omnigent.spaces.ownership import SingleProcessOwnership, routing_key

_KEY = re.compile(r"[0-9a-f]{32}")


def test_the_routing_key_is_32_lowercase_hex_and_hashes_workspace_and_space() -> None:
    key = routing_key(7, "a" * 32)

    assert _KEY.fullmatch(key)
    assert key == hashlib.sha256(f"7:{'a' * 32}".encode()).hexdigest()[:32]


def test_the_default_workspace_and_no_workspace_route_alike() -> None:
    assert routing_key(0, "a" * 32) == routing_key(None, "a" * 32) == routing_key("", "a" * 32)


def test_the_same_space_in_two_workspaces_routes_apart() -> None:
    assert routing_key(1, "a" * 32) != routing_key(2, "a" * 32)
    assert routing_key(1, "a" * 32) != routing_key(1, "b" * 32)


def test_a_single_process_owns_every_space() -> None:
    assert SingleProcessOwnership().owns("a" * 32) is True


def test_losing_a_space_notifies_every_listener_and_a_failing_one_does_not_stop_the_rest() -> None:
    provider = SingleProcessOwnership()
    seen: list[str] = []

    def broken(space_id: str) -> None:
        raise RuntimeError("listener failure")

    provider.on_lost(broken)
    unsubscribe = provider.on_lost(seen.append)
    provider.notify_lost("a" * 32)
    unsubscribe()
    provider.notify_lost("b" * 32)

    assert seen == ["a" * 32]


def test_acquiring_a_space_notifies_acquisition_listeners_only() -> None:
    provider = SingleProcessOwnership()
    acquired: list[str] = []
    lost: list[str] = []
    provider.on_acquired(acquired.append)
    provider.on_lost(lost.append)

    provider.notify_acquired("a" * 32)

    assert acquired == ["a" * 32]
    assert lost == []
