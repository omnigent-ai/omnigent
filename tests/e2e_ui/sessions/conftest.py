"""Shared isolation for session settings changed through the browser."""

from collections.abc import Iterator

import httpx
import pytest


@pytest.fixture
def clean_title_instructions(live_server: str) -> Iterator[None]:
    """Keep title-setting tests independent on the worker's shared server."""
    url = f"{live_server}/v1/settings/session-title-instructions"
    httpx.put(url, json={"instructions": None}, timeout=10.0).raise_for_status()
    try:
        yield
    finally:
        httpx.put(url, json={"instructions": None}, timeout=10.0).raise_for_status()
