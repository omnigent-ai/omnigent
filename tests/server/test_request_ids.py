"""Request IDs keep uuid4's hex format without reading the kernel's random source."""

from __future__ import annotations

import os
import re

import pytest

from omnigent.server.request_ids import new_request_id


def test_request_ids_are_32_hex_characters_and_distinct(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_kernel_random(size: int) -> bytes:
        raise AssertionError("a request ID must not read os.urandom")

    monkeypatch.setattr(os, "urandom", no_kernel_random)
    ids = [new_request_id() for _ in range(10_000)]
    assert all(re.fullmatch(r"[0-9a-f]{32}", request_id) for request_id in ids)
    assert len(set(ids)) == len(ids)
