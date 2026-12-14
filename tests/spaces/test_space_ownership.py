"""The routing key a client sends for a space, and the single-process ownership default."""

from __future__ import annotations

import re

from omnigent.spaces.ownership import SingleProcessOwnership, routing_key

_KEY = re.compile(r"[0-9a-f]{32}")


# Keys clients and routers already compute: a change to the hash breaks routing for both.
ROUTING_KEY_VECTORS = [
    (7, "a" * 32, "97f3e418c648724b286df450b33cc1e6"),
    (1, "a" * 32, "b919f3e3406ebe3f2c2b8a11ca194545"),
    (2, "a" * 32, "376a6d98b4c48fa7a786fc79e099053a"),
    (1, "b" * 32, "e6872d194bf9662e32776c8df8fe7f72"),
    (None, "a" * 32, "7126a8b9b9f91e238ad1dffac35a8c18"),
]


def test_the_routing_key_is_32_lowercase_hex_and_matches_its_fixed_vectors() -> None:
    for workspace, space, expected in ROUTING_KEY_VECTORS:
        assert routing_key(workspace, space) == expected
        assert _KEY.fullmatch(expected)
    # The default workspace and no workspace route alike.
    assert routing_key(0, "a" * 32) == routing_key("", "a" * 32) == routing_key(None, "a" * 32)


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
