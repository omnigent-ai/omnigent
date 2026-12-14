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
    # One space in two workspaces, and two spaces in one workspace, each get their own key.
    for workspace, space in ((1, "a" * 32), (2, "a" * 32), (1, "b" * 32)):
        expected = hashlib.sha256(f"{workspace}:{space}".encode()).hexdigest()[:32]
        assert routing_key(workspace, space) == expected
    # The default workspace and no workspace hash alike.
    default = hashlib.sha256(f":{'a' * 32}".encode()).hexdigest()[:32]
    assert routing_key(0, "a" * 32) == routing_key(None, "a" * 32) == routing_key("", "a" * 32)
    assert routing_key(None, "a" * 32) == default


def test_listeners_hear_only_their_own_change_and_a_failing_one_does_not_stop_the_rest() -> None:
    provider = SingleProcessOwnership()
    seen: list[str] = []
    acquired: list[str] = []
    lost: list[str] = []

    def broken(space_id: str) -> None:
        raise RuntimeError("listener failure")

    provider.on_lost(broken)
    unsubscribe = provider.on_lost(seen.append)
    provider.on_acquired(acquired.append)
    provider.on_lost(lost.append)
    provider.notify_lost("a" * 32)
    provider.notify_acquired("c" * 32)
    unsubscribe()
    provider.notify_lost("b" * 32)

    assert seen == ["a" * 32]
    assert acquired == ["c" * 32]
    assert lost == ["a" * 32, "b" * 32]
