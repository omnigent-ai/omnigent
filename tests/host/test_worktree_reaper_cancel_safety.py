"""Verify worktree handlers keep the orphan reaper paused until their worker exits."""

from __future__ import annotations

import asyncio
import threading

import pytest

from omnigent.host import connect as connect_mod
from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostCreateWorktreeFrame


@pytest.mark.asyncio
async def test_cancelled_worktree_create_keeps_reaper_paused_until_worker_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling ``_handle_create_worktree`` keeps ``_owned_subprocess_ops`` > 0 until done."""
    started = threading.Event()
    release = threading.Event()

    def _slow_create_worktree(**_kwargs: object) -> object:
        started.set()
        release.wait(timeout=5.0)
        raise connect_mod.WorktreeError("done")

    monkeypatch.setattr(connect_mod, "create_worktree", _slow_create_worktree)

    host = HostProcess.__new__(HostProcess)
    host._owned_subprocess_ops = 0
    host._host_subprocess_tasks = set()

    frame = HostCreateWorktreeFrame(
        request_id="req_wt",
        repo_path="/tmp/repo",
        branch_name="feat/x",
        base_branch="main",
    )
    task = asyncio.create_task(host._handle_create_worktree(frame))
    while not started.is_set():
        await asyncio.sleep(0.01)

    assert host._owned_subprocess_ops == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Worker is still running git; reaper must remain paused until it returns.
    assert host._owned_subprocess_ops == 1

    release.set()
    await asyncio.gather(*list(host._host_subprocess_tasks), return_exceptions=True)
    assert host._owned_subprocess_ops == 0
