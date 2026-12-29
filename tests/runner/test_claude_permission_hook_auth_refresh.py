"""The runner keeps the Claude permission hook's header snapshot on a live bearer."""

from __future__ import annotations

import asyncio
import errno
import os
import threading
import time
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge
from omnigent.runner.native import orchestration

_HUNG_READ_HOLD_S = 3.0


async def test_refresh_writes_each_new_runner_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each renewed runner bearer reaches ``permission_hook.json`` once, past a failed mint."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        "conv_refresh", bridge_id="bridge_refresh", workspace=tmp_path
    )
    bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer launch"},
    )
    tokens = iter(["renewed", "renewed", RuntimeError("mint failed"), "renewed-again"])
    written: list[str] = []
    update = bridge.update_permission_hook_auth_headers

    def _recording_update(path: Path, headers: dict[str, str]) -> bool:
        written.append(headers["Authorization"])
        return update(path, headers)

    monkeypatch.setattr(bridge, "update_permission_hook_auth_headers", _recording_update)

    def _next_token() -> str:
        token = next(tokens, "renewed-again")
        if isinstance(token, Exception):
            raise token
        return token

    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=_next_token,
            refresh_interval_s=0.01,
        )
    )
    try:
        for _ in range(200):
            if len(written) >= 2:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert written == ["Bearer renewed", "Bearer renewed-again"]
    snapshot = bridge.read_permission_hook_config(bridge_dir)["ap_auth_headers"]
    assert snapshot["Authorization"] == "Bearer renewed-again"


@pytest.mark.posix_only
async def test_refresh_keeps_the_loop_running_while_the_hook_file_read_hangs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hook file on a hung filesystem blocks the refresh, not the runner's event loop."""
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        "conv_hung", bridge_id="bridge_hung", workspace=tmp_path
    )
    bridge.build_hook_settings(
        bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer launch"},
    )
    hook_file = bridge_dir / bridge._PERMISSION_HOOK_FILE
    hook_config = hook_file.read_text(encoding="utf-8")
    # Opening a FIFO with no writer blocks, like a read from a hung mount.
    fifo = bridge_dir / "hook.fifo"
    os.mkfifo(fifo)
    os.replace(fifo, hook_file)
    reader_seen = threading.Event()

    def _release_after_hold() -> None:
        while True:
            try:
                fd = os.open(hook_file, os.O_WRONLY | os.O_NONBLOCK)
                break
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                time.sleep(0.01)
        reader_seen.set()
        time.sleep(_HUNG_READ_HOLD_S)
        try:
            os.write(fd, hook_config.encode("utf-8"))
        finally:
            os.close(fd)

    releaser = threading.Thread(target=_release_after_hold, daemon=True)
    releaser.start()
    task = asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url="http://127.0.0.1:8787",
            auth_token_factory=lambda: "renewed",
            refresh_interval_s=0.01,
        )
    )
    longest_gap_s = 0.0
    try:
        last = time.monotonic()
        while releaser.is_alive():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            if reader_seen.is_set():
                longest_gap_s = max(longest_gap_s, now - last)
            last = now
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        releaser.join(timeout=_HUNG_READ_HOLD_S + 5)

    assert reader_seen.is_set(), "the refresh never opened the hook file"
    assert longest_gap_s < _HUNG_READ_HOLD_S / 3, (
        f"the event loop stalled {longest_gap_s:.2f}s while the hook file read hung"
    )
