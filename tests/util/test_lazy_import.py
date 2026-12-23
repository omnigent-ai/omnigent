"""First-use imports run off the event loop; warm calls skip the executor."""

from __future__ import annotations

import asyncio
import sys
import threading
from pathlib import Path

import pytest

from omnigent.util import lazy_import


async def test_first_import_runs_in_a_worker_and_warm_calls_read_sys_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "lazy_import_probe_module"
    (tmp_path / f"{name}.py").write_text(
        "import threading\nIMPORT_THREAD = threading.current_thread()\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)

    module = await lazy_import.import_off_loop(name)

    assert module.IMPORT_THREAD is not threading.current_thread()

    async def no_worker(*args: object, **kwargs: object) -> None:
        raise AssertionError("a warm import must not schedule a worker")

    monkeypatch.setattr(asyncio, "to_thread", no_worker)
    monkeypatch.setattr(module, "IMPORT_THREAD", "patched")
    warm = await lazy_import.import_off_loop(name)
    assert warm is module
    # Callers read attributes from the live module, so test patches still apply.
    assert warm.IMPORT_THREAD == "patched"
    sys.modules.pop(name, None)
