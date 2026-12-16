"""Verify ``HostProcess._handle_launch_impl`` bounds waiting on ``_owner_lookup_task``."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from omnigent.host import connect as connect_mod
from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostLaunchRunnerFrame
from omnigent.host.identity import HostIdentity


@pytest.mark.asyncio
async def test_launch_does_not_hang_on_stalled_owner_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled ``_owner_lookup_task`` must not block session creation past the bound."""
    real_wait = asyncio.wait
    seen_timeouts: list[float | None] = []

    async def _fast_wait(fs: set[asyncio.Task[None]], *, timeout: float | None = None):
        seen_timeouts.append(timeout)
        return await real_wait(fs, timeout=0.02 if timeout is not None else None)

    monkeypatch.setattr(connect_mod.asyncio, "wait", _fast_wait)
    monkeypatch.setattr(connect_mod, "harness_is_configured", lambda _h: True)
    monkeypatch.setattr(connect_mod, "token_bound_runner_id", lambda _tok: "runner_1")

    never_done = asyncio.Event()

    async def _stalled_lookup() -> None:
        await never_done.wait()

    host = HostProcess.__new__(HostProcess)
    host._ws = None
    host._credentials_rejected_ws = None
    host._identity = HostIdentity(host_id="h1", name="test-host")
    host._server_url = "http://127.0.0.1:9999"
    host._interactive_shells = False
    host._maintenance_janitor = None
    host._harness_tmp_parent = None
    host._chrome_browser = None
    host._chrome_profile_setup_json = None
    host._saved_chrome_profile_setup = None
    host._owner_user_id = None
    host._origin_workspace_id = None
    host._spawned_launch_requests = set()
    host._remember_disk_path = lambda _p: None  # type: ignore[method-assign]
    host._current_auth_token = lambda **_kw: None  # type: ignore[method-assign]
    host._host_subprocess_op = MagicMock()
    host._host_subprocess_op.return_value.__enter__ = lambda *_a: None
    host._host_subprocess_op.return_value.__exit__ = lambda *_a: None
    host._owner_lookup_task = asyncio.create_task(_stalled_lookup())

    def _abort_spawn(*_args: object, **_kwargs: object) -> tuple[object, Path]:
        raise RuntimeError("stop-after-owner-wait")

    host._spawn_runner_proc = _abort_spawn  # type: ignore[method-assign]

    frame = HostLaunchRunnerFrame(
        request_id="req_owner",
        binding_token="tok_owner",
        workspace=str(tmp_path),
        harness=None,
    )
    started = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="stop-after-owner-wait"):
            await host._handle_launch_impl(frame)
    finally:
        host._owner_lookup_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await host._owner_lookup_task

    assert seen_timeouts == [2.0]
    assert time.monotonic() - started < 1.0
