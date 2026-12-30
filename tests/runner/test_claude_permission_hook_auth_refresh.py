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
_READER_DISCOVERY_TIMEOUT_S = 10.0
_PERSIST_TIMEOUT_S = 10.0
_LAUNCH_URL = "http://127.0.0.1:8787"


def _launch_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = bridge.prepare_bridge_dir(
        f"conv_{name}", bridge_id=f"bridge_{name}", workspace=tmp_path
    )
    bridge.build_hook_settings(
        bridge_dir, ap_server_url=_LAUNCH_URL, ap_auth_headers={"Authorization": "Bearer launch"}
    )
    return bridge_dir


def _stored_bearer(bridge_dir: Path) -> str | None:
    config = bridge.read_permission_hook_config(bridge_dir)
    return config.get("ap_auth_headers", {}).get("Authorization")


class _HungHookFile:
    """Swaps the hook file for a FIFO whose reader blocks until :meth:`release`, like a hung mount.

    A second link keeps the FIFO reachable after a relaunch replaces the hook file.
    """

    def __init__(self, hook_file: Path) -> None:
        self._payload = hook_file.read_bytes()
        self._fifo = hook_file.with_name("hung.fifo")
        os.mkfifo(self._fifo)
        os.link(self._fifo, hook_file.with_name("hung.fifo.tmp"))
        os.replace(hook_file.with_name("hung.fifo.tmp"), hook_file)
        self.reader_seen = threading.Event()
        self._release = threading.Event()
        self._thread = threading.Thread(target=self._hold, daemon=True)

    def start(self, *, max_hold_s: float) -> None:
        self._max_hold_s = max_hold_s
        self._thread.start()

    def _hold(self) -> None:
        # Holding a writer open without data keeps the reader blocked; closing it ends the read.
        deadline = time.monotonic() + _READER_DISCOVERY_TIMEOUT_S
        fd: int | None = None
        while fd is None and time.monotonic() < deadline and not self._release.is_set():
            try:
                fd = os.open(self._fifo, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                if exc.errno != errno.ENXIO:
                    raise
                time.sleep(0.01)
        if fd is None:
            return
        try:
            self.reader_seen.set()
            self._release.wait(self._max_hold_s)
            os.write(fd, self._payload)
        finally:
            os.close(fd)

    def is_holding(self) -> bool:
        return self._thread.is_alive()

    def release(self) -> None:
        self._release.set()
        self._thread.join(timeout=_READER_DISCOVERY_TIMEOUT_S + 5)
        assert not self._thread.is_alive(), "the hung hook-file reader was never released"


async def _wait_for_bearer(bridge_dir: Path, bearer: str) -> None:
    deadline = time.monotonic() + _PERSIST_TIMEOUT_S
    # Opening a FIFO that has lost its writer would block this thread for good.
    while (bridge_dir / bridge._PERMISSION_HOOK_FILE).is_fifo() or (
        _stored_bearer(bridge_dir) != bearer
    ):
        assert time.monotonic() < deadline, f"{bearer!r} never reached the hook file"
        await asyncio.sleep(0.01)


def _start_refresh(bridge_dir: Path, token: str) -> asyncio.Task[None]:
    return asyncio.create_task(
        orchestration._refresh_claude_permission_hook_auth(
            bridge_dir=bridge_dir,
            server_url=_LAUNCH_URL,
            auth_token_factory=lambda: token,
            refresh_interval_s=0.01,
        )
    )


async def _stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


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

    def _recording_update(path: Path, headers: dict[str, str], **kwargs: int | None) -> bool:
        updated = update(path, headers, **kwargs)
        # Recorded once the write lands; the update runs in a worker thread.
        written.append(headers["Authorization"])
        return updated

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
    bridge_dir = _launch_bridge(tmp_path, monkeypatch, "hung")
    hung = _HungHookFile(bridge_dir / bridge._PERMISSION_HOOK_FILE)
    hung.start(max_hold_s=_HUNG_READ_HOLD_S)
    task = _start_refresh(bridge_dir, "renewed")
    longest_gap_s = 0.0
    try:
        last = time.monotonic()
        while hung.is_holding():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            if hung.reader_seen.is_set():
                longest_gap_s = max(longest_gap_s, now - last)
            last = now
        assert hung.reader_seen.is_set(), "the refresh never opened the hook file"
        await _wait_for_bearer(bridge_dir, "Bearer renewed")
    finally:
        hung.release()
        await _stop(task)

    assert longest_gap_s < _HUNG_READ_HOLD_S / 3, (
        f"the event loop stalled {longest_gap_s:.2f}s while the hook file read hung"
    )


@pytest.mark.posix_only
async def test_cancelled_refresh_cannot_overwrite_a_relaunch_bearer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refresh cancelled mid-write leaves the relaunch's newer bearer in place."""
    bridge_dir = _launch_bridge(tmp_path, monkeypatch, "relaunch")
    finished: list[tuple[str, bool]] = []
    stale_finished = threading.Event()
    update = bridge.update_permission_hook_auth_headers

    def _recording_update(path: Path, headers: dict[str, str], **kwargs: int | None) -> bool:
        updated = update(path, headers, **kwargs)
        finished.append((headers["Authorization"], updated))
        if headers["Authorization"] == "Bearer stale":
            stale_finished.set()
        return updated

    monkeypatch.setattr(bridge, "update_permission_hook_auth_headers", _recording_update)
    hung = _HungHookFile(bridge_dir / bridge._PERMISSION_HOOK_FILE)
    hung.start(max_hold_s=_PERSIST_TIMEOUT_S)
    stale = _start_refresh(bridge_dir, "stale")
    try:
        assert await asyncio.to_thread(hung.reader_seen.wait, _READER_DISCOVERY_TIMEOUT_S), (
            "the stale refresh never opened the hook file"
        )
        await _stop(stale)
        bridge.build_hook_settings(
            bridge_dir,
            ap_server_url=_LAUNCH_URL,
            ap_auth_headers={"Authorization": "Bearer relaunch"},
        )
        successor = _start_refresh(bridge_dir, "successor")
        try:
            await _wait_for_bearer(bridge_dir, "Bearer successor")
        finally:
            await _stop(successor)
    finally:
        hung.release()
    assert await asyncio.to_thread(stale_finished.wait, _PERSIST_TIMEOUT_S), (
        "the stale refresh worker never finished"
    )

    assert ("Bearer stale", False) in finished
    assert _stored_bearer(bridge_dir) == "Bearer successor"
