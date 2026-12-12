"""An audit that fails a test whose sealed Factory settings open on an event loop's thread."""

from __future__ import annotations

import asyncio
import contextlib
import traceback
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from omnigent.stores.project_store import factory_seal


@pytest.fixture(autouse=True)
def sealed_settings_open_audit() -> Iterator[None]:
    """Fail the test when a cold sealed-settings open, a key call, runs on an event loop."""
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
        for name in ("open_envelope", "open_envelope_values"):
            patcher.setattr(factory_seal, name, recording(getattr(factory_seal, name)))
        yield
    assert not stacks, "Sealed Factory settings opened on an event loop:\n" + "\n".join(stacks)
