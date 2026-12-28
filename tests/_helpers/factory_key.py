"""Audits for Factory envelope opens on an event loop's thread."""

from __future__ import annotations

import asyncio
import contextlib
import traceback
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from omnigent.db import envelope_rows
from omnigent.stores.project_store import factory_seal


@contextlib.contextmanager
def _open_audit(targets: list[tuple[Any, str]], description: str) -> Iterator[None]:
    stacks: list[str] = []

    def recording(open_sealed: Callable[..., Any]) -> Callable[..., Any]:
        def opened(*args: Any, **kwargs: Any) -> Any:
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop()
                stacks.append("".join(traceback.format_stack(limit=30)))
            return open_sealed(*args, **kwargs)

        return opened

    # Its own patcher, so a test's monkeypatch.undo() leaves the audit in place.
    with pytest.MonkeyPatch.context() as patcher:
        for module, name in targets:
            patcher.setattr(module, name, recording(getattr(module, name)))
        yield
    assert not stacks, description + " opened on an event loop:\n" + "\n".join(stacks)


@pytest.fixture(autouse=True)
def sealed_settings_open_audit() -> Iterator[None]:
    """Fail the test when a cold sealed-settings open, a key call, runs on an event loop."""
    with _open_audit(
        [(factory_seal, name) for name in ("open_envelope", "open_envelope_values")],
        "Sealed Factory settings",
    ):
        yield


@pytest.fixture
def factory_row_open_audit() -> Iterator[None]:
    """Audit row opens in route scenarios; sync store unit tests may open rows directly."""
    with _open_audit([(envelope_rows, "open_envelope_values")], "Factory rows"):
        yield
