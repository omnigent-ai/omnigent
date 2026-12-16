"""Tests for the host's desktop bridge to a local VNC server."""

from __future__ import annotations

import pytest

from omnigent.host.desktop_bridge import desktop_vnc_addr_from_env, parse_vnc_addr


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("127.0.0.1:5900", ("127.0.0.1", 5900)),
        (" localhost:5901 ", ("localhost", 5901)),
        ("[::1]:5900", ("::1", 5900)),
        ("localhost", None),
        (":5900", None),
        ("host:0", None),
        ("host:65536", None),
        ("host:abc", None),
        ("[]:5900", None),
        ("", None),
    ],
)
def test_parse_vnc_addr(raw: str, expected: tuple[str, int] | None) -> None:
    assert parse_vnc_addr(raw) == expected


def test_vnc_addr_from_env_reads_the_setting() -> None:
    assert desktop_vnc_addr_from_env({"OMNIGENT_DESKTOP_VNC_ADDR": "127.0.0.1:5900"}) == (
        "127.0.0.1",
        5900,
    )
    assert desktop_vnc_addr_from_env({}) is None
