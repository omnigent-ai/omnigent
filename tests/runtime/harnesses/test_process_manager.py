"""
Tests for :class:`omnigent.runtime.harnesses.process_manager.HarnessProcessManager`.

Covers the lifecycle / behavior surface defined by §Process
management of ``designs/SERVER_HARNESS_CONTRACT.md``: lazy spawn,
caching, crash detection, release, idle reaping, orphan sweep.

The tests use the real fixture harness module
``tests.runtime.harnesses._test_harness`` (a minimal FastAPI app
with ``/health`` + introspection endpoints) wired through a real
runner subprocess. End-to-end with real uvicorn rather than a mock
because the spawn handshake (waiting for the socket to appear) is
what's most likely to break.

Tests intentionally use a short tmp parent dir (``/tmp/omnigent-tests-...``)
rather than pytest's :data:`tmp_path` because macOS's
``AF_UNIX`` socket path limit is ~104 chars and pytest's
per-test temp dirs (under ``/private/var/folders/...``) push the
full socket path past that ceiling. Each test cleans up its
parent dir on teardown.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES
from omnigent.native.owner_claim import current_pid_namespace, read_owner_claim, write_owner_claim
from omnigent.runtime.harnesses import _HARNESS_MODULES
from omnigent.runtime.harnesses.paths import resolve_harness_tmp_parent
from omnigent.runtime.harnesses.process_manager import (
    _AP_PID_FILE,
    _TMP_PARENT_ENV_VAR,
    HarnessProcessManager,
    NoLiveHarnessError,
    _default_tmp_parent,
    _HarnessHttpClient,
    _kill_orphan_runners,
    _model_env_key,
    _os_env_key,
    _pid_alive,
    _pids_holding_socket,
    _SubprocessEntry,
    sweep_orphaned_harness_processes,
)

_TEST_HARNESS_NAME = "test"
_TEST_HARNESS_MODULE = "tests.runtime.harnesses._test_harness"


@pytest.fixture
def register_test_harness() -> Iterator[None]:
    """
    Add the test fixture harness to ``_HARNESS_MODULES`` for the
    test, removing it on teardown so other tests see a clean
    registry.

    :yields: Nothing — fixture exists for the side effect.
    """
    _HARNESS_MODULES[_TEST_HARNESS_NAME] = _TEST_HARNESS_MODULE
    try:
        yield
    finally:
        _HARNESS_MODULES.pop(_TEST_HARNESS_NAME, None)


@pytest.fixture
def short_tmp_parent() -> Iterator[Path]:
    """
    Per-test parent directory under a short writable temp root.

    macOS limits AF_UNIX socket paths to ~104 characters; pytest's
    :data:`tmp_path` resolves to ``/private/var/folders/...``
    which already eats most of that budget. Use a short
    ``/tmp/omni-pm-<short_uuid>`` parent when possible, falling
    back to :func:`tempfile.gettempdir` for sandboxes where the
    host's real ``/tmp`` is not writable.
    """
    roots = [Path("/tmp")]
    temp_root = Path(tempfile.gettempdir())
    if temp_root not in roots:
        roots.append(temp_root)

    last_error: OSError | None = None
    for root in roots:
        parent = root / f"omni-pm-{uuid.uuid4().hex[:8]}"
        try:
            parent.mkdir(mode=0o700)
        except OSError as exc:
            last_error = exc
            continue
        try:
            yield parent
        finally:
            shutil.rmtree(parent, ignore_errors=True)
        return

    assert last_error is not None
    raise last_error


@pytest.fixture
def manager(
    short_tmp_parent: Path,
    register_test_harness: None,
) -> HarnessProcessManager:
    """
    Manager rooted in an isolated tmp dir, with the test harness
    pre-registered.

    Tests own ``await manager.start()`` / ``shutdown()`` so they
    can assert state across the lifecycle.
    """
    return HarnessProcessManager(
        # Aggressive defaults so reaper / orphan tests don't have
        # to wait minutes. Individual tests override per-case.
        idle_timeout_s=60.0,
        reaper_interval_s=60.0,
        tmp_parent=short_tmp_parent,
    )


# ── Boot / shutdown ─────────────────────────────────────────────


async def test_get_client_before_start_raises(
    manager: HarnessProcessManager,
) -> None:
    """Calling get_client before start() is a programming error.

    Catches a regression where the lazy-init path silently
    initialized state without booting the reaper — the reaper
    not running would then leak subprocesses indefinitely.
    """
    with pytest.raises(RuntimeError, match="before start"):
        await manager.get_client("conv_x", _TEST_HARNESS_NAME)


@pytest.mark.parametrize(
    "text",
    ["Привет 🐍", "Привет 🐍 recording-\udcff.txt \ud800", r"literal \udcff"],
    ids=["unicode", "surrogates", "literal-escape"],
)
async def test_harness_client_preserves_json_text(text: str) -> None:
    """Escaping surrogate code points preserves text, header overrides and strict JSON."""
    async with _HarnessHttpClient(
        headers={"Content-Type": "application/vnd.harness+json"}
    ) as client:
        event = {"content": [{"text": text}], text: "nested key"}
        request = client.build_request("POST", "http://harness/events", json=event)
        assert json.loads(request.content) == event
        assert request.headers["content-type"] == "application/vnd.harness+json"
        assert text.split()[0] in request.content.decode("utf-8")
        with pytest.raises(ValueError, match="Out of range float"):
            client.build_request(
                "POST", "http://harness/events", json={"text": text, "n": float("nan")}
            )


async def test_harness_client_delivers_json_with_surrogate_text(
    manager: HarnessProcessManager,
) -> None:
    """Surrogates in retained content cannot crash HTTPX before harness delivery."""
    event = {"type": "interrupt", "content": "Привет 🐍 recording-\udcff.txt \ud800"}
    await manager.start()
    try:
        client = await manager.get_client("conv_unicode", _TEST_HARNESS_NAME)
        async with client.stream(
            "POST", "/v1/sessions/conv_unicode/events", json=event
        ) as response:
            assert response.status_code == 204
        assert response.request.headers["content-type"] == "application/json"
        assert json.loads(response.request.content) == event
        assert "Привет 🐍" in response.request.content.decode("utf-8")
    finally:
        await manager.shutdown()


async def test_start_creates_instance_dir_with_sentinel(
    manager: HarnessProcessManager,
) -> None:
    """start() creates the per-AP-instance dir and writes AP_PID.

    The sentinel is what the orphan sweep keys off; without it,
    a subsequent Omnigent boot can't tell live instances from dead.
    """
    await manager.start()
    try:
        assert manager.instance_dir.is_dir()
        sentinel = manager.instance_dir / _AP_PID_FILE
        assert sentinel.exists()
        # The recorded owner is this process in this PID namespace — proves the
        # sweep on a sibling Omnigent boot would correctly identify us as alive.
        claim = read_owner_claim(manager.instance_dir, filename=_AP_PID_FILE)
        assert claim is not None
        assert claim.pid == os.getpid()
        assert claim.pid_ns == current_pid_namespace()
    finally:
        await manager.shutdown()


async def test_start_can_delegate_orphan_sweep_to_host(short_tmp_parent: Path) -> None:
    """Host-spawned runners can start without scanning machine-global state."""
    stale_dir = short_tmp_parent / "ap-dead"
    stale_dir.mkdir(mode=0o700)
    (stale_dir / _AP_PID_FILE).write_text("99999999", encoding="utf-8")

    manager = HarnessProcessManager(tmp_parent=short_tmp_parent)
    await manager.start(sweep_orphans=False)
    try:
        assert stale_dir.exists()
        assert manager.instance_dir.exists()
    finally:
        await manager.shutdown()

    await sweep_orphaned_harness_processes(tmp_parent=short_tmp_parent)
    assert not stale_dir.exists()


async def test_start_is_idempotent(manager: HarnessProcessManager) -> None:
    """A second start() is a no-op; doesn't recreate / relaunch.

    Lifespan handlers sometimes fire start() more than once
    during AP's startup; the second call must not clobber state.
    """
    await manager.start()
    try:
        first_dir = manager.instance_dir
        await manager.start()
        # Same dir, still has sentinel, still serves clients.
        assert manager.instance_dir == first_dir
        assert (manager.instance_dir / _AP_PID_FILE).exists()
    finally:
        await manager.shutdown()


async def test_start_uses_harness_tmp_parent_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The production default socket root can be moved by env.

    Local and hosted runtimes sometimes deny writes to the host's
    real ``/tmp``. The process manager should honor the deployment
    knob without requiring the FastAPI server to thread a test-only
    constructor argument through production wiring.
    """
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_TMP_PARENT_ENV_VAR, "harness-sockets")
    manager = HarnessProcessManager()
    await manager.start()
    try:
        assert manager.instance_dir.parent == Path("harness-sockets")
        assert (manager.instance_dir / _AP_PID_FILE).read_text(encoding="utf-8")
    finally:
        await manager.shutdown()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="Per-uid tmp parent is POSIX-only; Windows uses gettempdir().",
)
def test_default_tmp_parent_is_per_uid_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default socket root is namespaced per Unix uid.

    A shared ``/tmp/omnigent`` breaks multi-user hosts: the first
    user's runner creates it ``0700`` and every other user's runner
    then dies in ``_sweep_orphans`` stat()ing foreign instance dirs.
    The POSIX default must carry the uid so each user gets a private
    parent. Regression guard against the pre-fix bare ``/tmp/omnigent``.
    """
    monkeypatch.delenv(_TMP_PARENT_ENV_VAR, raising=False)
    parent = _default_tmp_parent()
    assert parent == Path(f"/tmp/omnigent-{os.getuid()}")
    # The shared parent that locked out other users must be gone.
    assert parent != Path("/tmp/omnigent")


@pytest.mark.skipif(sys.platform == "win32", reason="Symlink path is POSIX-only.")
def test_resolve_harness_tmp_parent_preserves_symlink_spelling(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    target = tmp_path / "private" / "tmp"
    target.mkdir(parents=True)
    short_root = tmp_path / "tmp"
    short_root.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv(_TMP_PARENT_ENV_VAR, str(short_root))

    resolved = resolve_harness_tmp_parent()

    assert resolved == short_root
    assert resolved != target.resolve()


def test_resolve_harness_tmp_parent_makes_relative_path_absolute(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(_TMP_PARENT_ENV_VAR, "nested/../harness-sockets")

    resolved = resolve_harness_tmp_parent()

    assert resolved == tmp_path / "harness-sockets"


async def test_shutdown_without_start_is_noop(
    manager: HarnessProcessManager,
) -> None:
    """shutdown() before start() should not raise.

    Defensive — AP's lifespan teardown might run after a failed
    boot where start() never completed. shutdown() should be
    safe to call regardless.
    """
    # No start(); just shutdown.
    await manager.shutdown()


# ── Spawn / cache / crash ──────────────────────────────────────


async def _ping_health(client) -> None:  # type: ignore[no-untyped-def]
    """Drive a /health round-trip; raises on non-200 to fail the test."""
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.parametrize(
    ("mode", "preapproved"),
    [(None, True), ("bypassPermissions", True), ("plan", False), ("unknown", False)],
)
async def test_registered_sdk_mode_uses_the_spawn_environment(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    mode: str | None,
    preapproved: bool,
) -> None:
    # The lightweight worker exercises the real launcher without starting a model session.
    monkeypatch.setitem(_HARNESS_MODULES, "claude-sdk", _TEST_HARNESS_MODULE)
    key = "HARNESS_CLAUDE_SDK_PERMISSION_MODE"
    monkeypatch.delenv(key, raising=False)
    if mode == "plan":
        monkeypatch.setenv(key, mode)
    await manager.start()
    try:
        env = {key: mode} if mode and mode != "plan" else {}
        client = await manager.get_client("conv_sdk", "claude-sdk", env=env)
        monkeypatch.setenv(key, "default" if preapproved else "auto")
        assert manager.claude_sdk_preapproved("conv_sdk", client) is preapproved
        await manager.release("conv_sdk")
        assert not manager.claude_sdk_preapproved("conv_sdk", client)
        replacement = await manager.get_client("conv_sdk", "claude-sdk", env={key: "auto"})
        assert manager.claude_sdk_preapproved("conv_sdk", replacement)
        assert not manager.claude_sdk_preapproved("conv_sdk", client)
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("removed_directory", [None, "instance", "root"])
async def test_get_client_spawns_and_serves(
    manager: HarnessProcessManager,
    removed_directory: str | None,
) -> None:
    """First get_client spawns the runner; /health round-trips.

    End-to-end smoke test through the real runner. If this fails
    most likely culprits are: PYTHONPATH not propagating to the
    subprocess (the test fixture module won't import); the spawn
    handshake (socket appearance polling) breaking; or the
    runner CLI plumbing breaking.
    """
    await manager.start()
    try:
        if removed_directory is not None:
            shutil.rmtree(
                manager.instance_dir
                if removed_directory == "instance"
                else manager.instance_dir.parent
            )
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        await _ping_health(client)
        claim = read_owner_claim(manager.instance_dir, filename=_AP_PID_FILE)
        assert claim is not None and claim.pid == os.getpid()
        if removed_directory is not None and os.name == "posix":
            assert manager.instance_dir.stat().st_mode & 0o777 == 0o700
            assert manager.socket_path("conv_a").stat().st_mode & 0o777 == 0o600
        # The runner stashed the conversation id on app.state per
        # the contract; verify the round-trip works.
        cid_resp = await client.get("/conversation-id")
        assert cid_resp.json() == {"conversation_id": "conv_a"}
    finally:
        await manager.shutdown()


async def test_get_client_emits_harness_started_event(
    manager: HarnessProcessManager,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful spawn emits one ``harness_started`` debug event.

    This is the observable "harness bound and ready" edge used to measure
    startup latency; the row carries the spawn->ready time and, for the
    first spawn on a cold runner, the manager-start-relative time.
    """
    await manager.start()
    try:
        with caplog.at_level(logging.INFO, logger="omnigent.runtime.harnesses.process_manager"):
            await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        started = [
            r for r in caplog.records if getattr(r, "event_name", None) == "harness_started"
        ]
        assert len(started) == 1
        record = started[0]
        assert record.session_id == "conv_a"
        attrs = record.attributes
        assert attrs["harness"] == _TEST_HARNESS_NAME
        assert isinstance(attrs["pid"], int)
        assert attrs["spawn_ms"] >= 0
        assert attrs["since_manager_start_ms"] >= 0
    finally:
        await manager.shutdown()


async def test_get_client_caches_subprocess(
    manager: HarnessProcessManager,
) -> None:
    """Subsequent get_client calls reuse the same subprocess.

    Verified by hitting /pid twice and asserting the same PID —
    if the manager were respawning per call, the PIDs would
    differ. This test exists because spawn cost is non-trivial
    (1–3s per uvicorn boot) and the contract explicitly says
    one subprocess per conversation, lazy.
    """
    await manager.start()
    try:
        client_a = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        pid_first = (await client_a.get("/pid")).json()["pid"]
        # Same conv_id again — should hit the cached client.
        client_a_again = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        assert client_a_again is client_a
        pid_second = (await client_a_again.get("/pid")).json()["pid"]
        # Same subprocess proves no respawn happened on the
        # second call.
        assert pid_first == pid_second
    finally:
        await manager.shutdown()


async def test_get_client_isolates_per_conversation(
    manager: HarnessProcessManager,
) -> None:
    """Different conversations get different subprocesses.

    Each conversation_id maps to its own subprocess per the
    contract (one-conversation-one-process). The isolation is
    enforced by separate Unix sockets keyed on conv_id; this
    test verifies the keying actually hits distinct PIDs.
    """
    await manager.start()
    try:
        client_a = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        client_b = await manager.get_client("conv_b", _TEST_HARNESS_NAME)
        assert client_a is not client_b
        pid_a = (await client_a.get("/pid")).json()["pid"]
        pid_b = (await client_b.get("/pid")).json()["pid"]
        # Different subprocesses → different PIDs. If they matched
        # we'd be running both conversations through one process,
        # violating the isolation guarantee.
        assert pid_a != pid_b
    finally:
        await manager.shutdown()


async def test_release_terminates_subprocess(
    manager: HarnessProcessManager,
) -> None:
    """release() ends the subprocess and cleans up the socket.

    Verifies both halves of the teardown contract: the OS
    process exits AND the socket file is removed. Either gap
    leaks resources across conversation lifetimes.
    """
    await manager.start()
    try:
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        # Capture the subprocess PID via the introspection endpoint;
        # if release worked, the PID won't be alive after.
        pid = (await client.get("/pid")).json()["pid"]
        socket_path = manager.instance_dir / "conv-conv_a.sock"
        assert socket_path.exists()
        await manager.release("conv_a")
        # Socket cleanup is part of release's contract — leaving
        # the file behind would fail uvicorn binding on a
        # subsequent spawn for the same conv id.
        assert not socket_path.exists()
        # Process should be gone — give the OS a brief moment
        # since SIGTERM → wait is async.
        for _ in range(20):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid)
    finally:
        await manager.shutdown()


@pytest.mark.parametrize(
    "change", ["replacement", "late_registration", "ownership", "activity", None]
)
async def test_conditional_release_rechecks_ownership_after_spawn_lock(
    manager: HarnessProcessManager, change: str | None
) -> None:
    """A delayed release retires only its original registration and ownership."""
    await manager.start()
    try:
        session_id = "conditional-release"
        assert manager.registered_client(session_id) is None
        original = await manager.get_client(session_id, _TEST_HARNESS_NAME)
        assert manager.registered_client(session_id) is original
        original_epoch = 1
        current_epoch = original_epoch
        spawn_lock = await manager._get_spawn_lock(session_id)
        async with spawn_lock:
            closing = asyncio.create_task(
                manager.release(
                    session_id,
                    expected_client=None if change == "late_registration" else original,
                    can_release=lambda: current_epoch == original_epoch,
                )
            )
            await asyncio.sleep(0)
            assert not closing.done()
            if change == "replacement":
                replacement = httpx.AsyncClient()
                manager._entries[session_id].client = replacement
            elif change == "ownership":
                current_epoch += 1
            elif change == "activity":
                manager.note_activity(session_id)
            manager.mark_in_flight(session_id, "live-response")
        await closing
        if change in {"replacement", "late_registration", "ownership"}:
            assert manager.has_session(session_id)
            assert manager.has_active_turn(session_id)
            assert not original.is_closed
            assert session_id not in manager._release_generations
        else:
            assert not manager.has_session(session_id)
            assert not manager.has_active_turn(session_id)
            assert original.is_closed
        await original.aclose()
    finally:
        await manager.shutdown()


async def test_close_entry_kills_process_when_aclose_raises(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing ``client.aclose()`` must not skip the subprocess kill.

    ``_close_entry`` used to ``await client.aclose()`` first with no guard, so a
    raise there (a broken transport, a wedged client) skipped the SIGTERM/SIGKILL
    below and the subprocess leaked un-killed — and untracked, since ``release``
    already popped the entry. Force ``aclose()`` to raise and assert the process
    is still terminated (and ``release`` itself doesn't raise, since teardown is
    now best-effort).
    """
    await manager.start()
    try:
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        pid = (await client.get("/pid")).json()["pid"]
        entry = manager._entries["conv_a"]

        async def _boom() -> None:
            raise RuntimeError("simulated aclose failure")

        monkeypatch.setattr(entry.client, "aclose", _boom)

        # release() -> _close_entry(): the aclose failure must not prevent the
        # kill, and best-effort teardown means release itself completes.
        await manager.release("conv_a")
        assert "conv_a" not in manager._entries

        for _ in range(20):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid), "subprocess survived a teardown where aclose() raised"
    finally:
        await manager.shutdown()


async def test_release_reaps_term_resistant_process_when_graceful_wait_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled graceful wait still force-kills and reaps a real child."""
    from omnigent.runtime.harnesses import process_manager as process_manager_module

    class _Client:
        async def aclose(self) -> None:
            return None

    class _Endpoint:
        def __init__(self) -> None:
            self.cleaned = False

        def cleanup(self) -> None:
            self.cleaned = True

    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        (
            "import signal, sys, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print('ready', flush=True); "
            "time.sleep(60)"
        ),
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert process.stdout is not None
        assert await asyncio.wait_for(process.stdout.readline(), timeout=10.0) == b"ready\n"
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    endpoint = _Endpoint()
    transport_closes: list[object] = []
    terminate_started = asyncio.Event()
    real_terminate_tree = process_manager_module._proc.terminate_tree
    real_close_transport = process_manager_module.close_subprocess_transport

    def terminate_tree(target: object) -> None:
        real_terminate_tree(target)  # type: ignore[arg-type]
        terminate_started.set()

    def close_transport(target: object) -> None:
        transport_closes.append(target)
        real_close_transport(target)

    monkeypatch.setattr(process_manager_module._proc, "terminate_tree", terminate_tree)
    monkeypatch.setattr(process_manager_module, "close_subprocess_transport", close_transport)
    manager = object.__new__(HarnessProcessManager)
    manager._entries = {}
    manager._spawn_locks = {"conv_real": asyncio.Lock()}
    manager._registry_lock = asyncio.Lock()
    manager._release_generations = {}
    manager._in_flight_response_ids = {}
    entry = process_manager_module._SubprocessEntry(
        process,
        _Client(),
        endpoint,
        "test",
    )
    manager._entries["conv_real"] = entry
    closing = asyncio.create_task(manager.release("conv_real"))
    try:
        await asyncio.wait_for(terminate_started.wait(), timeout=10.0)
        assert process.returncode is None, "fixture child unexpectedly honored SIGTERM"
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(closing, timeout=10.0)

        assert process.returncode is not None
        assert await asyncio.wait_for(process.wait(), timeout=1.0) == process.returncode
        assert "conv_real" not in manager._entries
        assert transport_closes == [process]
        assert endpoint.cleaned
    finally:
        if not closing.done():
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize("cancel_stage", ["force_wait", "client_close"])
@pytest.mark.parametrize("operation", ["release", "policy_replacement"])
async def test_teardown_cancellation_reaps_process_and_releases_state(
    monkeypatch: pytest.MonkeyPatch,
    cancel_stage: str,
    operation: str,
) -> None:
    """Cancellation during force wait or client close still cleans up."""
    from omnigent.runtime.harnesses import process_manager as process_manager_module

    class _BlockingProcess:
        pid = 424242
        returncode: int | None = None

        def __init__(self) -> None:
            self.wait_started = asyncio.Event()
            self.force_wait_started = asyncio.Event()
            self.wait_calls = 0
            self.dead = False

        async def wait(self) -> None:
            self.wait_calls += 1
            if self.wait_calls == 1:
                self.wait_started.set()
                if self.returncode is None:
                    await asyncio.Event().wait()
            elif cancel_stage == "force_wait":
                self.force_wait_started.set()
                await asyncio.Event().wait()
            return self.returncode

    class _Client:
        def __init__(self) -> None:
            self.aclose_started = asyncio.Event()

        async def aclose(self) -> None:
            if cancel_stage == "client_close":
                self.aclose_started.set()
                await asyncio.Event().wait()

    class _Endpoint:
        socket_path = None

        def __init__(self) -> None:
            self.cleaned = False

        def cleanup(self) -> None:
            self.cleaned = True

    process = _BlockingProcess()
    endpoint = _Endpoint()
    client = _Client()
    transport_closes: list[object] = []

    def terminate_tree(_process: object) -> None:
        if cancel_stage == "client_close":
            process.returncode = -15

    def kill_tree(_process: object) -> None:
        process.dead = True
        process.returncode = -9

    monkeypatch.setattr(process_manager_module._proc, "terminate_tree", terminate_tree)
    monkeypatch.setattr(process_manager_module._proc, "kill_tree", kill_tree)
    monkeypatch.setattr(
        process_manager_module,
        "close_subprocess_transport",
        lambda process: transport_closes.append(process),
    )
    manager = HarnessProcessManager()
    manager._started = True
    entry = process_manager_module._SubprocessEntry(
        process,
        client,
        endpoint,
        "test",
        os_env_config='{"sandbox":{"type":"none"}}',
    )
    manager._entries["conv_a"] = entry
    manager._in_flight_response_ids["conv_a"] = "resp_retired"
    notifications: list[tuple[str, str, str]] = []

    async def notify(conv_id: str, reason: str, response_id: str) -> None:
        async with asyncio.timeout(1):
            with pytest.raises(NoLiveHarnessError):
                await manager.get_client(conv_id, "any")
        notifications.append((conv_id, reason, response_id))

    manager.set_respawn_hook(notify)
    spawn = AsyncMock()
    monkeypatch.setattr(manager, "_spawn_entry", spawn)
    env = {"HARNESS_TEST_OS_ENV": '{"sandbox":{"type":"linux_bwrap"}}'}

    closing = asyncio.create_task(
        manager.release("conv_a")
        if operation == "release"
        else manager.get_client("conv_a", "test", env=env)
    )
    if cancel_stage == "client_close":
        await asyncio.wait_for(client.aclose_started.wait(), timeout=1.0)
    else:
        await asyncio.wait_for(process.wait_started.wait(), timeout=1.0)
        closing.cancel()
        await asyncio.wait_for(process.force_wait_started.wait(), timeout=1.0)
    closing.cancel()

    with pytest.raises(asyncio.CancelledError):
        await closing
    assert "conv_a" not in manager._entries
    assert process.returncode is not None
    if cancel_stage == "force_wait":
        assert process.dead
    assert process.wait_calls == (2 if cancel_stage == "force_wait" else 1)
    assert transport_closes == [process]
    assert endpoint.cleaned
    assert not manager.has_active_turn("conv_a")
    assert not (await manager._get_spawn_lock("conv_a")).locked()
    spawn.assert_not_awaited()
    if operation == "policy_replacement":
        assert notifications == [("conv_a", "harness_respawn_policy_change", "resp_retired")]
        replacement = _SubprocessEntry(
            process=Mock(returncode=None),
            client=object(),  # type: ignore[arg-type]
            endpoint=None,  # type: ignore[arg-type]
            harness="test",
            os_env_config=env["HARNESS_TEST_OS_ENV"],
        )
        spawn.return_value = replacement
        assert await manager.get_client("conv_a", "test", env=env) is replacement.client
        assert len(notifications) == 1
    else:
        assert notifications == []


@pytest.mark.parametrize("response_id", [None, "resp_crashed"])
async def test_get_client_respawns_after_crash(
    manager: HarnessProcessManager,
    caplog: pytest.LogCaptureFixture,
    response_id: str | None,
) -> None:
    """If the subprocess died, the next get_client respawns.

    This covers the "harness crashed mid-conversation" branch in
    get_client. We simulate the crash by sending SIGKILL to the
    runner subprocess directly, then call get_client again and
    verify a new PID comes back.
    """
    await manager.start()
    try:
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        original_pid = (await client.get("/pid")).json()["pid"]
        if response_id is not None:
            manager.mark_in_flight("conv_a", response_id)
            assert await manager.get_client("conv_a", _TEST_HARNESS_NAME) is client
            assert manager.has_active_turn("conv_a")
        os.kill(original_pid, signal.SIGKILL)
        await asyncio.wait_for(manager._entries["conv_a"].process.wait(), timeout=2.0)
        # Now get_client should detect the corpse and respawn.
        new_client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        new_pid = (await new_client.get("/pid")).json()["pid"]
        # New PID proves a fresh subprocess; same PID would mean
        # crash detection is broken.
        assert new_pid != original_pid
        assert _pid_alive(new_pid)
        assert not manager.has_active_turn("conv_a")
        assert await manager.forward_cancel("conv_a") is False
        manager._entries["conv_a"].last_used_at = time.monotonic() - 120.0
        await manager.release("conv_a", only_if_idle_cutoff=time.monotonic() - 60.0)
        assert "conv_a" not in manager._entries
        exits = [
            r for r in caplog.records if getattr(r, "event_name", None) == "harness_exit_detected"
        ]
        assert len(exits) == 1
        assert exits[0].session_id == "conv_a"
        assert exits[0].attributes == {
            "harness": _TEST_HARNESS_NAME,
            "pid": original_pid,
            "returncode": -signal.SIGKILL,
            "tracked_response_id": response_id,
        }
    finally:
        await manager.shutdown()


@pytest.mark.posix_only
@pytest.mark.parametrize("response_id", [None, "resp_socket_lost"])
@pytest.mark.parametrize("removed_path", ["socket", "instance", "root"])
async def test_get_client_respawns_when_socket_pathname_vanishes(
    manager: HarnessProcessManager,
    caplog: pytest.LogCaptureFixture,
    response_id: str | None,
    removed_path: str,
) -> None:
    """A live harness whose socket file was removed is replaced on the next turn.

    The subprocess never exits, so ``returncode`` stays ``None``; only the
    bound Unix socket pathname disappears (a ``/tmp`` cleaner). Once the
    pooled keepalive connection expires, a cached client can no longer
    connect, so ``get_client`` must retire the stale entry and hand back a
    client for a fresh harness. A turn in flight on the retired process is
    reported through the respawn hook so the runner can resync it.
    """
    hook_calls: list[tuple[str, str, str]] = []

    async def record_respawn(conv_id: str, reason: str, replaced: str) -> None:
        hook_calls.append((conv_id, reason, replaced))

    manager.set_respawn_hook(record_respawn)
    await manager.start()
    try:
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        original_pid = (await client.get("/pid")).json()["pid"]
        if response_id is not None:
            manager.mark_in_flight("conv_a", response_id)
        socket_path = manager.socket_path("conv_a")
        assert socket_path.exists()
        if removed_path == "socket":
            socket_path.unlink()
        else:
            shutil.rmtree(
                manager.instance_dir if removed_path == "instance" else manager.instance_dir.parent
            )
        assert _pid_alive(original_pid)

        await asyncio.sleep(httpx.Limits().keepalive_expiry + 1.0)
        assert _pid_alive(original_pid), "fixture harness exited during the keepalive wait"

        # Control callers never trigger recovery and keep the live turn's client.
        assert await manager.get_client("conv_a", "any") is client
        assert _pid_alive(original_pid)

        new_client = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        new_pid = (await new_client.get("/pid")).json()["pid"]
        assert new_pid != original_pid
        assert _pid_alive(new_pid)
        assert socket_path.exists()
        claim = read_owner_claim(manager.instance_dir, filename=_AP_PID_FILE)
        assert claim is not None and claim.pid == os.getpid()
        assert not _pid_alive(original_pid)
        assert not manager.has_active_turn("conv_a")
        if response_id is None:
            assert hook_calls == []
        else:
            assert hook_calls == [("conv_a", "harness_respawn_socket_missing", response_id)]
        lost = [
            r for r in caplog.records if getattr(r, "event_name", None) == "harness_socket_missing"
        ]
        assert len(lost) == 1
        assert lost[0].session_id == "conv_a"
        assert lost[0].attributes == {
            "harness": _TEST_HARNESS_NAME,
            "pid": original_pid,
            "socket_path": str(socket_path),
            "tracked_response_id": response_id,
        }
    finally:
        await manager.shutdown()


async def test_release_clears_marker_before_same_session_replacement(
    manager: HarnessProcessManager,
) -> None:
    """An explicit retirement does not make a replacement look in-flight."""
    await manager.start()
    try:
        await manager.get_client("conv_release", _TEST_HARNESS_NAME)
        manager.mark_in_flight("conv_release", "resp_old")
        await manager.release("conv_release")
        assert not manager.has_active_turn("conv_release")

        replacement = await manager.get_client("conv_release", _TEST_HARNESS_NAME)
        assert replacement is not None
        assert not manager.has_active_turn("conv_release")
        assert await manager.forward_cancel("conv_release") is False
    finally:
        await manager.shutdown()


async def test_get_client_respawns_on_harness_change(
    manager: HarnessProcessManager,
) -> None:
    """A different harness for the same conversation respawns the subprocess.

    The socket is keyed by conversation only, so without the harness-change
    branch in get_client an in-place agent switch (which resolves a new
    harness for the same conv) would keep serving the OLD harness's
    subprocess. We register a second harness name pointing at the same
    fixture app, call get_client with each, and assert the PID changed —
    proving the old subprocess was torn down and a new one spawned.
    """
    # Second registry entry → same fixture app, different harness NAME.
    _HARNESS_MODULES["test2"] = _TEST_HARNESS_MODULE
    await manager.start()
    try:
        client_first = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        pid_first = (await client_first.get("/pid")).json()["pid"]
        manager.mark_in_flight("conv_a", "resp_switch")

        # Same conversation, DIFFERENT harness → must respawn.
        client_second = await manager.get_client("conv_a", "test2")
        pid_second = (await client_second.get("/pid")).json()["pid"]

        # Different PID proves the harness-change branch tore down the old
        # subprocess and spawned a new one. Same PID would mean the switch
        # kept serving the old harness (the bug this branch fixes).
        assert pid_second != pid_first
        assert not manager.has_active_turn("conv_a")
        assert _pid_alive(pid_second)
        # The original subprocess was terminated by the respawn's close.
        for _ in range(40):
            if not _pid_alive(pid_first):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid_first)
    finally:
        await manager.shutdown()
        _HARNESS_MODULES.pop("test2", None)


async def test_get_client_respawns_on_model_change(
    manager: HarnessProcessManager,
) -> None:
    """A different model for the same conversation respawns the subprocess.

    Mirrors the harness-change branch above: the model is baked into the
    subprocess env at spawn time, so a later turn with a different model
    must respawn, or the cached process keeps serving the old one. Covers
    the real ``/model`` switch path via ``post_responses`` in production,
    previously untested. Also checks the inverse: same model, no respawn.
    """
    await manager.start()
    try:
        client_first = await manager.get_client(
            "conv_a",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_MODEL": "model-a"},
        )
        pid_first = (await client_first.get("/pid")).json()["pid"]

        # Same conversation, SAME model → must reuse the cached subprocess.
        client_same = await manager.get_client(
            "conv_a",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_MODEL": "model-a"},
        )
        pid_same = (await client_same.get("/pid")).json()["pid"]
        assert pid_same == pid_first

        # Same conversation, DIFFERENT model → must respawn.
        client_second = await manager.get_client(
            "conv_a",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_MODEL": "model-b"},
        )
        pid_second = (await client_second.get("/pid")).json()["pid"]

        # Different PID proves the model-change branch tore down the old
        # subprocess and spawned a new one. Same PID would mean the model
        # switch kept serving the old model (the bug this branch guards).
        assert pid_second != pid_first
        assert _pid_alive(pid_second)
        # The original subprocess was terminated by the respawn's close.
        for _ in range(40):
            if not _pid_alive(pid_first):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid_first)
    finally:
        await manager.shutdown()


@pytest.mark.parametrize(
    ("harness", "key"),
    [
        ("acp", "HARNESS_ACP_OS_ENV"),
        ("acp:example-agent", "HARNESS_ACP_OS_ENV"),
        ("claude-sdk", "HARNESS_CLAUDE_SDK_OS_ENV"),
        ("claude", "HARNESS_CLAUDE_SDK_OS_ENV"),
        ("codex", "HARNESS_CODEX_OS_ENV"),
        ("goose", "HARNESS_GOOSE_OS_ENV"),
        ("kimi", "HARNESS_KIMI_OS_ENV"),
        ("pi", "HARNESS_PI_OS_ENV"),
        ("qwen", "HARNESS_QWEN_OS_ENV"),
        ("antigravity", "HARNESS_ANTIGRAVITY_OS_ENV"),
        ("cursor", "HARNESS_CURSOR_OS_ENV"),
        ("copilot", "HARNESS_COPILOT_OS_ENV"),
        ("github-copilot", "HARNESS_COPILOT_OS_ENV"),
        ("grok-build", "HARNESS_ACP_OS_ENV"),
        ("hermes", "HARNESS_HERMES_OS_ENV"),
        *((name, "HARNESS_ACP_OS_ENV") for name in ACP_CLI_HARNESSES),
    ],
)
def test_os_env_key_uses_harness_policy_variable(harness: str, key: str) -> None:
    assert _os_env_key(harness) == key


@pytest.mark.parametrize(
    ("harness", "key"),
    [("codex", "HARNESS_CODEX_OS_ENV"), ("acp", "HARNESS_ACP_OS_ENV")],
)
async def test_get_client_replaces_only_changed_os_policy(
    monkeypatch: pytest.MonkeyPatch, harness: str, key: str
) -> None:
    """Policy edits replace workers; control lookups and unchanged policies reuse them."""
    from unittest.mock import AsyncMock

    from omnigent.runtime.harnesses.process_manager import _acp_startup_config

    original = '{"sandbox":{"type":"none"}}'
    changed = '{"sandbox":{"type":"linux_bwrap","write_paths":[]}}'
    monkeypatch.setenv(key, original)
    manager = HarnessProcessManager()
    manager._started = True
    session_id = "conv_policy_switch"

    async def spawn(conv_id: str, harness: str, env: dict[str, str]) -> _SubprocessEntry:
        return _SubprocessEntry(
            process=SimpleNamespace(returncode=None, pid=1),
            client=object(),  # type: ignore[arg-type]
            endpoint=None,  # type: ignore[arg-type]
            harness=harness,
            os_env_config=env.get(key, os.environ.get(key)),
            acp_config=_acp_startup_config(env) if harness == "acp" else {},
        )

    initial = await spawn(session_id, harness, {})
    manager._entries[session_id] = initial

    close = AsyncMock()
    spawn_entry = AsyncMock(side_effect=spawn)
    hook = AsyncMock()
    manager.set_respawn_hook(hook)
    monkeypatch.setattr(manager, "_close_entry", close)
    monkeypatch.setattr(manager, "_spawn_entry", spawn_entry)

    assert await manager.get_client(session_id, harness, env={}) is initial.client
    assert await manager.get_client(session_id, "any", env={key: changed}) is initial.client
    assert await manager.get_client(session_id, harness) is initial.client
    spawn_entry.assert_not_called()
    manager._in_flight_response_ids[session_id] = "resp_original"
    updated = await manager.get_client(session_id, harness, env={key: changed})
    assert updated is not initial.client
    close.assert_awaited_once_with(initial)
    hook.assert_awaited_once_with(session_id, "harness_respawn_policy_change", "resp_original")
    assert session_id not in manager._in_flight_response_ids
    assert await manager.get_client(session_id, harness, env={key: changed}) is updated
    assert await manager.get_client(session_id, harness) is updated
    assert spawn_entry.await_count == 1
    assert await manager.get_client(session_id, harness, env={}) is not updated
    assert spawn_entry.await_count == 2
    monkeypatch.delenv(key)
    await manager.get_client(session_id, harness, env={})
    assert manager._entries[session_id].os_env_config is None
    assert spawn_entry.await_count == 3
    added = await manager.get_client(session_id, harness, env={key: changed})
    assert manager._entries[session_id].os_env_config == changed
    assert spawn_entry.await_count == 4
    assert await manager.get_client(session_id, harness, env={key: changed}) is added
    assert await manager.get_client(session_id, harness) is added
    assert spawn_entry.await_count == 4
    hook.assert_awaited_once()


@pytest.mark.parametrize("failure", [RuntimeError("startup failed"), asyncio.CancelledError()])
async def test_policy_replacement_failure_retires_worker_and_notifies_turn(
    monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    """A failed replacement releases its registration and notifies outside the spawn lock."""
    manager = HarnessProcessManager()
    manager._started = True
    session_id = "conv_policy_failure"
    initial = _SubprocessEntry(
        process=SimpleNamespace(returncode=None, pid=1),
        client=object(),  # type: ignore[arg-type]
        endpoint=None,  # type: ignore[arg-type]
        harness="codex",
        os_env_config='{"sandbox":{"type":"none"}}',
    )
    manager._entries[session_id] = initial
    manager._in_flight_response_ids[session_id] = "resp_retired"
    notifications: list[tuple[str, str, str]] = []

    async def notify(conv_id: str, reason: str, response_id: str) -> None:
        async with asyncio.timeout(1):
            with pytest.raises(NoLiveHarnessError):
                await manager.get_client(conv_id, "any")
        notifications.append((conv_id, reason, response_id))

    manager.set_respawn_hook(notify)
    close = AsyncMock()
    spawn = AsyncMock(side_effect=failure)
    monkeypatch.setattr(manager, "_close_entry", close)
    monkeypatch.setattr(manager, "_spawn_entry", spawn)
    env = {"HARNESS_CODEX_OS_ENV": '{"sandbox":{"type":"linux_bwrap"}}'}
    with pytest.raises(type(failure)):
        await manager.get_client(session_id, "codex", env=env)
    assert manager.registered_client(session_id) is None
    assert session_id not in manager._in_flight_response_ids
    close.assert_awaited_once_with(initial)
    assert notifications == [(session_id, "harness_respawn_policy_change", "resp_retired")]
    replacement = _SubprocessEntry(
        process=Mock(returncode=None),
        client=object(),  # type: ignore[arg-type]
        endpoint=None,  # type: ignore[arg-type]
        harness="codex",
        os_env_config=env["HARNESS_CODEX_OS_ENV"],
    )
    spawn.side_effect = None
    spawn.return_value = replacement
    assert await manager.get_client(session_id, "codex", env=env) is replacement.client
    assert len(notifications) == 1


async def test_get_client_any_harness_sentinel_reuses_subprocess(
    manager: HarnessProcessManager,
) -> None:
    """``get_client(conv, "any")`` reuses the live subprocess — never respawns.

    ``"any"`` is the harness-AGNOSTIC sentinel that steering / cancel /
    interrupt callers pass to reach the already-running subprocess (it is not
    a real harness). It must NOT count as a harness mismatch — otherwise the
    harness-change branch tears down and respawns the harness on every such
    call, killing the in-flight turn. That is the regression that broke
    queued-message streaming: sending a 2nd message mid-turn issues a
    ``get_client(conv, "any")`` steering call, which respawned the live
    openai-agents subprocess and left the assistant with no output.
    """
    await manager.start()
    try:
        client_first = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        pid_first = (await client_first.get("/pid")).json()["pid"]

        # Harness-agnostic sentinel → must hit the cached client, not respawn.
        client_any = await manager.get_client("conv_a", "any")
        assert client_any is client_first
        pid_any = (await client_any.get("/pid")).json()["pid"]
        # Same PID proves no respawn. A different PID means the "any" sentinel
        # spuriously tripped the harness-change branch (the bug this guards).
        assert pid_any == pid_first
        assert _pid_alive(pid_first)
    finally:
        await manager.shutdown()


async def test_get_client_any_harness_sentinel_no_subprocess_raises(
    manager: HarnessProcessManager,
) -> None:
    """``get_client(conv, "any")`` raises ``NoLiveHarnessError`` when no
    subprocess is live.

    Before the fix, this fell through to ``_spawn_entry("any", ...)``
    which called ``_resolve_module_path("any")`` and raised the misleading
    ``RuntimeError: unknown harness 'any'; registered names: [...]``.
    """
    await manager.start()
    try:
        with pytest.raises(NoLiveHarnessError, match="no live harness subprocess"):
            await manager.get_client("conv_never_spawned", "any")
    finally:
        await manager.shutdown()


async def test_get_client_concurrent_first_calls_share_subprocess(
    manager: HarnessProcessManager,
) -> None:
    """Concurrent first get_client calls don't race two subprocesses.

    The per-conversation spawn lock should serialize the lazy-init
    window so only one subprocess gets created. Verified by
    issuing two get_client calls concurrently from different
    asyncio tasks and asserting the same client instance comes
    back from both.
    """
    await manager.start()
    try:
        # asyncio.gather schedules both calls before either has a
        # chance to populate the cache — exercises the spawn
        # lock's serialization.
        client_a, client_b = await asyncio.gather(
            manager.get_client("conv_a", _TEST_HARNESS_NAME),
            manager.get_client("conv_a", _TEST_HARNESS_NAME),
        )
        # Identity equality proves only one entry was created;
        # without the lock, the second call would race a second
        # subprocess and either race to bind the same socket
        # (one fails) or succeed with two distinct entries.
        assert client_a is client_b
    finally:
        await manager.shutdown()


async def test_get_client_seeds_model_and_reuses_without_respawn(
    manager: HarnessProcessManager,
) -> None:
    """A seeded model env bakes into the first spawn; an identical later
    call reuses it without a respawn.

    When the initial spawn is seeded with the persisted ``/model``
    override, the first turn requesting that same model must NOT tear
    the subprocess down and respawn it.
    """
    model_key = _model_env_key(_TEST_HARNESS_NAME)
    await manager.start()
    try:
        client_first = await manager.get_client(
            "conv_a", _TEST_HARNESS_NAME, env={model_key: "model-x"}
        )
        entry = manager._entries["conv_a"]
        # The first spawn baked the seeded model into the entry.
        assert entry.model == "model-x"
        pid_first = (await client_first.get("/pid")).json()["pid"]

        # Identical model env → cached entry, no respawn.
        client_second = await manager.get_client(
            "conv_a", _TEST_HARNESS_NAME, env={model_key: "model-x"}
        )
        assert client_second is client_first
        assert manager._entries["conv_a"] is entry
        pid_second = (await client_second.get("/pid")).json()["pid"]
        # Same PID proves no respawn happened on the second identical call.
        assert pid_second == pid_first
    finally:
        await manager.shutdown()


async def test_get_client_respawns_when_the_genie_permission_mode_changes(
    manager: HarnessProcessManager,
) -> None:
    """A Genie mode is fixed at spawn, so a later turn with another mode respawns.

    Without this, a launch-args change or a catch-up turn would keep the first
    spawn's mode for the harness's whole life.
    """
    mode_key = "HARNESS_GENIE_PERMISSION_MODE"
    await manager.start()
    try:
        await manager.get_client("conv_a", "genie", env={mode_key: "ask-for-approval"})
        first = manager._entries["conv_a"]

        await manager.get_client("conv_a", "genie", env={mode_key: "ask-for-approval"})
        assert manager._entries["conv_a"] is first

        await manager.get_client("conv_a", "genie", env={mode_key: "full-access"})
        assert manager._entries["conv_a"] is not first
        assert manager._entries["conv_a"].permission_identity == ("full-access", False)
    finally:
        await manager.shutdown()


async def test_get_client_respawns_genie_when_an_automation_continues_the_session(
    manager: HarnessProcessManager,
) -> None:
    """Genie decides at spawn whether Approve for me without a reviewer asks or refuses.

    An automation that continues a live interactive session in the same mode must get a
    Genie that refuses: the warm one would send its approvals to a person nobody is.
    """
    mode_key = "HARNESS_GENIE_PERMISSION_MODE"
    source_key = "OMNIGENT_EXECUTION_SOURCE"
    await manager.start()
    try:
        await manager.get_client(
            "conv_a", "genie", env={mode_key: "approve-for-me", source_key: "interactive"}
        )
        interactive = manager._entries["conv_a"]

        # A source that isn't an automation's changes nothing Genie reads.
        await manager.get_client(
            "conv_a", "genie", env={mode_key: "approve-for-me", source_key: "unknown"}
        )
        assert manager._entries["conv_a"] is interactive

        await manager.get_client(
            "conv_a", "genie", env={mode_key: "approve-for-me", source_key: "automation"}
        )
        assert manager._entries["conv_a"] is not interactive
        assert manager._entries["conv_a"].permission_identity == ("approve-for-me", True)
    finally:
        await manager.shutdown()


# ── Idle reaping ───────────────────────────────────────────────


async def test_idle_reaper_releases_stale_entries(
    register_test_harness: None,
    short_tmp_parent: Path,
) -> None:
    """An entry untouched past idle_timeout_s gets reaped.

    Sets a short idle timeout and a fast reaper interval so the
    test completes promptly without letting the reaper kill the
    subprocess before the setup health probe has completed. After
    reaping, the conversation is no longer registered and its
    socket file is gone.
    """
    fast = HarnessProcessManager(
        idle_timeout_s=2.0,
        reaper_interval_s=0.1,
        tmp_parent=short_tmp_parent,
    )
    await fast.start()
    try:
        await fast.get_client("conv_a", _TEST_HARNESS_NAME)
        # No HTTP ping: with idle_timeout_s=0.0 the reaper can fire during an
        # inline HTTP call and yank the client mid-request. Socket-existence
        # loop below is the real "entry was reaped" assertion.
        socket_path = fast.instance_dir / "conv-conv_a.sock"
        assert socket_path.exists()
        # Wait long enough for the 2s idle window plus multiple
        # reaper passes. A 0s timeout races with subprocess startup
        # under CI load and can close the client before the socket is
        # ready to service requests.
        for _ in range(60):
            if not socket_path.exists():
                break
            await asyncio.sleep(0.1)
        # If this assertion flips, the reaper isn't running OR
        # isn't acting on stale entries — both regressions in
        # the contract.
        assert not socket_path.exists()
    finally:
        await fast.shutdown()


async def test_idle_reaper_survives_release_error(
    register_test_harness: None,
    short_tmp_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``release`` failure during reaping must not kill the reaper loop.

    ``_idle_reaper_loop`` awaits ``self.release(conv_id)`` for each stale
    entry with no guard around it. ``release`` -> ``_close_entry`` awaits
    ``client.aclose()`` and ``process.wait()``, any of which can raise
    (broken transport, dead process, ``ProcessLookupError``). An unguarded
    raise propagates out of the ``while True`` loop and the reaper task
    exits permanently — and silently, since nothing awaits the dead task —
    so the AP instance never reclaims another idle subprocess for the rest
    of its lifetime (FD / memory / socket leak).

    Inject a one-shot ``release`` failure on the first reaper-triggered
    call and assert the loop keeps going: the still-stale entry is reaped
    on a later pass. Before the fix the socket never disappears (the loop
    died); after it, a subsequent pass reclaims it.
    """
    fast = HarnessProcessManager(
        idle_timeout_s=2.0,
        reaper_interval_s=0.1,
        tmp_parent=short_tmp_parent,
    )
    await fast.start()
    try:
        await fast.get_client("conv_a", _TEST_HARNESS_NAME)
        socket_path = fast.instance_dir / "conv-conv_a.sock"
        assert socket_path.exists()

        # Make the first reaper-triggered release raise, then defer to the
        # real release on later calls — a transient teardown failure.
        real_release = fast.release
        calls = {"n": 0}

        async def flaky_release(conversation_id: str, **kw: object) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("simulated close failure")
            await real_release(conversation_id, **kw)  # type: ignore[arg-type]

        monkeypatch.setattr(fast, "release", flaky_release)

        # Across many reaper passes: with the bug the first raise kills the
        # loop and the socket lingers; with the guard a later pass reaps it.
        for _ in range(60):
            if not socket_path.exists():
                break
            await asyncio.sleep(0.1)
        assert calls["n"] >= 1, "reaper never attempted to release the stale entry"
        assert not socket_path.exists(), (
            "reaper died on the first release error and never reclaimed the "
            "stale subprocess on a later pass"
        )
    finally:
        await fast.shutdown()


async def test_idle_reaper_skips_in_flight_turn(
    register_test_harness: None,
    short_tmp_parent: Path,
) -> None:
    """A conversation with a live harness turn is never reaped mid-flight.

    Regression test for #1414. ``last_used_at`` is stamped once per turn at
    ``get_client``, so a turn that runs longer than ``idle_timeout_s`` looks
    "idle" to the reaper. The only guard against killing it —
    ``conv_id in _in_flight_response_ids`` — had no writers and was always
    empty, so long turns were ``SIGTERM``'d mid-stream. ``mark_in_flight`` /
    ``clear_in_flight`` populate that guard (the runner calls them from
    ``proxy_stream`` on ``response.created`` and from ``_on_proxy_stream_end``).

    Marks a turn in-flight, holds it well past the 2 s idle window across many
    reaper passes, and asserts the subprocess survives; then clears the marker
    and asserts the now-genuinely-idle entry is reaped (so the fix doesn't
    leak entries that never get reclaimed — the inverse failure, cf. #1349).
    """
    fast = HarnessProcessManager(
        idle_timeout_s=2.0,
        reaper_interval_s=0.1,
        tmp_parent=short_tmp_parent,
    )
    await fast.start()
    try:
        await fast.get_client("conv_a", _TEST_HARNESS_NAME)
        socket_path = fast.instance_dir / "conv-conv_a.sock"
        assert socket_path.exists()
        # Mark the turn live, as the runner does on ``response.created``.
        fast.mark_in_flight("conv_a", "resp_x")
        assert fast.has_active_turn("conv_a")
        # Hold past the 2 s idle window across ~40 reaper passes (~4 s). An
        # unguarded reaper would have reaped this stale-looking entry; the
        # in-flight guard must keep the subprocess alive the whole time.
        for _ in range(40):
            await asyncio.sleep(0.1)
            assert socket_path.exists(), "in-flight turn was reaped mid-flight"
        # Turn ends: clear the marker (as ``_on_proxy_stream_end`` does). The
        # entry is now genuinely idle and must become reapable.
        fast.clear_in_flight("conv_a")
        assert not fast.has_active_turn("conv_a")
        for _ in range(60):
            if not socket_path.exists():
                break
            await asyncio.sleep(0.1)
        assert not socket_path.exists()
    finally:
        await fast.shutdown()


async def test_native_activity_refresh_prevents_idle_reaping(tmp_path: Path) -> None:
    """Native terminal activity keeps a harness alive without proxy response ids."""
    mgr = HarnessProcessManager(idle_timeout_s=0.5, reaper_interval_s=0.05, tmp_parent=tmp_path)
    entry = _SubprocessEntry(
        _FakeReapProc(),
        _SlowCloseClient(0.0),
        _FakeEndpoint(),
        "codex-native",
    )  # type: ignore[arg-type]
    entry.last_used_at = time.monotonic()
    mgr._entries = {"conv_native": entry}

    reaper = asyncio.create_task(mgr._idle_reaper_loop())
    try:
        for _ in range(10):
            await asyncio.sleep(0.1)
            mgr.note_activity("conv_native")
            assert not entry.process.killed, "active native harness was reaped"
        assert not mgr.has_active_turn("conv_native")

        deadline = time.monotonic() + 2.0
        while not entry.process.killed:
            assert time.monotonic() < deadline, "inactive native harness was never reaped"
            await asyncio.sleep(0.02)
    finally:
        reaper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reaper


class _FakeReapProc:
    """Minimal process stand-in recording whether the reaper killed it.

    Implements the full ``_proc._ProcessLike`` protocol (``pid``/``returncode``/
    ``terminate``/``kill``) because teardown is tree-aware. ``pid`` is ``None``
    on purpose: it routes ``_proc.terminate_tree`` / ``kill_tree`` down their
    no-pid branch, which signals this object directly and makes no OS calls at
    all. A made-up integer pid would be actively dangerous here — the helpers
    would resolve it against the real process table, and a pid that happened to
    exist would get a live process group signalled by the test suite.
    """

    def __init__(self) -> None:
        self.pid: int | None = None
        self.returncode: int | None = None
        self.killed = False
        self._done = asyncio.Event()

    def send_signal(self, sig: int) -> None:
        self.killed = True
        self.returncode = -15
        self._done.set()

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self._done.set()

    async def wait(self) -> int | None:
        await self._done.wait()
        return self.returncode


class _SlowCloseClient:
    """httpx-client stand-in whose aclose() stalls, holding the reaper pass open."""

    def __init__(self, delay_s: float) -> None:
        self._delay_s = delay_s

    async def aclose(self) -> None:
        await asyncio.sleep(self._delay_s)


class _FakeEndpoint:
    def cleanup(self) -> None:
        pass


async def test_idle_reaper_spares_turn_started_during_pass(tmp_path: Path) -> None:
    """A turn that starts while an earlier stale entry tears down is not reaped.

    The reaper snapshots its stale list under the registry lock, then releases
    each entry outside it; a single teardown can hold the pass open for seconds
    (graceful-SIGTERM wait). A turn that starts on a later-listed conversation
    during that window refreshes ``last_used_at`` and marks itself in flight —
    but the snapshot has already been taken, and ``release`` used to tear the
    entry down without re-checking, SIGTERMing the subprocess mid-turn
    ("Harness stream connection error" seconds after messaging an idle
    session). ``only_if_idle_cutoff`` re-checks idleness atomically with the
    unregister, so the now-active entry is spared; the genuinely idle entry in
    the same pass is still reaped, and the spared one is reclaimed by a later
    pass once it goes idle again.
    """
    mgr = HarnessProcessManager(idle_timeout_s=0.5, reaper_interval_s=0.2, tmp_parent=tmp_path)
    e1 = _SubprocessEntry(_FakeReapProc(), _SlowCloseClient(0.6), _FakeEndpoint(), "h")  # type: ignore[arg-type]
    e2 = _SubprocessEntry(_FakeReapProc(), _SlowCloseClient(0.0), _FakeEndpoint(), "h")  # type: ignore[arg-type]
    e1.last_used_at = time.monotonic() - 100.0
    e2.last_used_at = time.monotonic() - 100.0
    mgr._entries = {"conv1": e1, "conv2": e2}

    reaper = asyncio.create_task(mgr._idle_reaper_loop())
    try:
        # Wait for the pass to claim conv1 and enter its slow teardown.
        deadline = time.monotonic() + 3.0
        while "conv1" in mgr._entries:
            assert time.monotonic() < deadline, "reaper never started a pass"
            await asyncio.sleep(0.01)

        # While conv1 tears down, activity refreshes conv2's lease and the
        # runner marks the response in flight.
        mgr.note_activity("conv2")
        mgr.mark_in_flight("conv2", "resp_live")

        await asyncio.sleep(1.0)
        assert e1.process.killed, "the genuinely idle entry must still be reaped"
        assert not e2.process.killed, (
            "reaper SIGTERMed a subprocess whose turn started during the pass"
        )
        assert "conv2" in mgr._entries

        # Once the turn ends and the entry goes idle again, a later pass
        # reclaims it — sparing is a deferral, not an exemption.
        mgr.clear_in_flight("conv2")
        e2.last_used_at = time.monotonic() - 100.0
        deadline = time.monotonic() + 3.0
        while not e2.process.killed:
            assert time.monotonic() < deadline, "spared entry never reaped later"
            await asyncio.sleep(0.05)
    finally:
        reaper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await reaper


async def test_idle_reaper_disabled_when_timeout_zero(
    register_test_harness: None,
    short_tmp_parent: Path,
) -> None:
    """A non-positive idle window disables reaping (``OMNIGENT_HARNESS_IDLE_TIMEOUT_S=0``).

    Regression: ``0`` must mean "never reap", not "reap everything". Without the
    ``idle_timeout_s <= 0`` guard the reaper computes ``cutoff = now - 0 == now``,
    and since every ``last_used_at`` is <= now it reaps every entry on the first
    pass. The spawned entry must survive many fast reaper passes.
    """
    fast = HarnessProcessManager(
        idle_timeout_s=0.0,
        reaper_interval_s=0.05,
        tmp_parent=short_tmp_parent,
    )
    await fast.start()
    try:
        await fast.get_client("conv_a", _TEST_HARNESS_NAME)
        socket_path = fast.instance_dir / "conv-conv_a.sock"
        assert socket_path.exists()
        # ~20 reaper passes at 0.05 s. With the bug the socket is gone almost
        # immediately; with the guard it survives because reaping is disabled.
        await asyncio.sleep(1.0)
        assert socket_path.exists(), (
            "idle_timeout_s=0 must DISABLE reaping, not reap every entry each pass"
        )
    finally:
        await fast.shutdown()


async def test_orphan_sweep_removes_dead_omnigent_dirs(
    short_tmp_parent: Path,
) -> None:
    """A sibling Omnigent dir with a non-running PID gets cleaned.

    Plants a fake AP-instance dir under tmp_parent with an
    AP_PID sentinel pointing at a non-running PID, then boots a
    fresh manager. start() runs the orphan sweep, which should
    remove the dead dir while leaving its own intact.

    Uses ``99999999`` as the non-running PID — a valid integer
    that's almost certainly not allocated. If this becomes
    flaky on a future host with that pid, increase the value.
    """
    fake_dir = short_tmp_parent / "ap-deaduuid"
    fake_dir.mkdir(mode=0o700)
    (fake_dir / _AP_PID_FILE).write_text("99999999", encoding="utf-8")
    # Plant a stale socket file too so the sweep has something to
    # try-and-clean (no live runner to kill, but the dir removal
    # path is what matters).
    (fake_dir / "conv-orphan.sock").write_text("", encoding="utf-8")

    fresh = HarnessProcessManager(tmp_parent=short_tmp_parent)
    await fresh.start()
    try:
        # The dead sibling dir is gone; ours is fresh.
        assert not fake_dir.exists()
        assert fresh.instance_dir.exists()
    finally:
        await fresh.shutdown()


@pytest.mark.parametrize("owner_namespace", ["ours", "foreign"])
async def test_orphan_sweep_judges_a_dead_looking_owner_only_from_its_namespace(
    short_tmp_parent: Path,
    owner_namespace: str,
) -> None:
    """Only a sweeper in the owner's PID namespace may conclude the owner is gone."""
    claimed_dir = short_tmp_parent / "ap-claimed"
    claimed_dir.mkdir(mode=0o700)
    write_owner_claim(claimed_dir, filename=_AP_PID_FILE)
    sentinel = claimed_dir / _AP_PID_FILE
    lines = ["99999999", *sentinel.read_text(encoding="utf-8").splitlines()[1:]]
    if owner_namespace == "foreign":
        # How a live owner looks to a sweeper inside an agent sandbox.
        lines = ["pid_ns=pid:[1]" if line.startswith("pid_ns=") else line for line in lines]
    sentinel.write_text("\n".join(lines) + "\n", encoding="utf-8")

    await sweep_orphaned_harness_processes(tmp_parent=short_tmp_parent)

    assert claimed_dir.exists() is (owner_namespace == "foreign")


async def test_orphan_sweep_preserves_live_omnigent_dirs(
    short_tmp_parent: Path,
) -> None:
    """A sibling Omnigent dir with a live PID is left alone.

    Plants a fake AP-instance dir whose AP_PID sentinel points at
    *this test process* (which is live by definition). The
    sweep on a fresh manager's start() should leave the sibling
    intact — that's the zero-downtime-restart / multi-tenant
    isolation guarantee from §Process management.
    """
    sibling_dir = short_tmp_parent / "ap-livepid"
    sibling_dir.mkdir(mode=0o700)
    (sibling_dir / _AP_PID_FILE).write_text(str(os.getpid()), encoding="utf-8")

    fresh = HarnessProcessManager(tmp_parent=short_tmp_parent)
    await fresh.start()
    try:
        # If sweep removed the sibling, a concurrent Omnigent would
        # have its dir deleted out from under it — exactly the
        # bug the live-PID check is meant to prevent.
        assert sibling_dir.exists()
        assert (sibling_dir / _AP_PID_FILE).exists()
    finally:
        await fresh.shutdown()


def _unshare_pid_namespace_available() -> bool:
    """Whether this host allows an unprivileged user + PID namespace."""
    if sys.platform != "linux" or shutil.which("unshare") is None:
        return False
    import subprocess

    probe = subprocess.run(
        ["unshare", "--user", "--map-root-user", "--pid", "--fork", "--mount-proc", "true"],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


async def test_orphan_sweep_from_another_pid_namespace_keeps_a_live_harness(
    manager: HarnessProcessManager,
) -> None:
    """A sweep that cannot see our PID must not delete a live session's socket.

    Agent sandboxes (e.g. Codex's Linux sandbox) run commands in their own PID
    namespace with ``/tmp`` writable. A server or test booted there sweeps the
    shared harness root, sees every live ``AP_PID`` as dead, and deletes each
    session's socket while its runner and harness keep running.
    """
    import subprocess

    if not _unshare_pid_namespace_available():
        pytest.skip("needs Linux with unprivileged user + PID namespaces")
    await manager.start()
    try:
        conversation_id = "conv-live-in-host-ns"
        client = await manager.get_client(conversation_id, _TEST_HARNESS_NAME)
        harness_pid = (await client.get("/pid")).json()["pid"]

        sweep = (
            "import asyncio, pathlib, sys\n"
            "from omnigent.runtime.harnesses.process_manager import "
            "sweep_orphaned_harness_processes\n"
            "asyncio.run(sweep_orphaned_harness_processes(tmp_parent=pathlib.Path(sys.argv[1])))\n"
        )
        result = await asyncio.to_thread(
            subprocess.run,
            [
                "unshare",
                "--user",
                "--map-root-user",
                "--pid",
                "--fork",
                "--mount-proc",
                sys.executable,
                "-c",
                sweep,
                str(manager.instance_dir.parent),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, result.stderr

        socket_path = manager.socket_path(conversation_id)
        assert socket_path.exists()
        # Fresh connection: the cached client's keepalive could otherwise
        # reuse a socket opened before the sweep ran.
        async with httpx.AsyncClient(
            transport=httpx.AsyncHTTPTransport(uds=str(socket_path)),
            base_url="http://harness.local",
        ) as fresh:
            assert (await fresh.get("/pid")).json()["pid"] == harness_pid
    finally:
        await manager.shutdown()


@pytest.mark.posix_only
async def test_orphan_sweep_survives_unreadable_tmp_parent(
    short_tmp_parent: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Warn and continue startup when the configured parent cannot be listed."""
    if os.geteuid() == 0:
        pytest.skip("permission checks do not apply to root")
    locked_parent = short_tmp_parent / "fp"
    locked_parent.mkdir(mode=0o700)
    (locked_parent / "ap-unreachable").mkdir(mode=0o700)
    # Write+search without read: our own instance dir can be created,
    # but the sweep cannot enumerate the configured shared parent.
    locked_parent.chmod(0o333)
    manager = HarnessProcessManager(tmp_parent=locked_parent)
    try:
        await manager.start()
        assert any(
            "cannot enumerate" in record.getMessage() and str(locked_parent) in record.getMessage()
            for record in caplog.records
        )
    finally:
        locked_parent.chmod(0o700)
        with contextlib.suppress(Exception):
            await manager.shutdown()


async def test_orphan_sweep_survives_tmp_parent_stat_error(
    short_tmp_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A tmp-parent stat race must not abort manager startup."""
    real_exists = Path.exists
    raised = False

    def _racy_exists(self: Path) -> bool:
        nonlocal raised
        if self == short_tmp_parent and not raised:
            raised = True
            raise OSError("tmp parent changed during sweep")
        return real_exists(self)

    monkeypatch.setattr(Path, "exists", _racy_exists)
    manager = HarnessProcessManager(tmp_parent=short_tmp_parent)
    try:
        await manager.start()
        assert manager.instance_dir.exists()
        assert any(
            "cannot access" in record.getMessage() and str(short_tmp_parent) in record.getMessage()
            for record in caplog.records
        )
    finally:
        with contextlib.suppress(Exception):
            await manager.shutdown()


@pytest.mark.posix_only
async def test_orphan_sweep_skips_unreadable_sibling_and_still_sweeps(
    short_tmp_parent: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Skip a mode-0000 sibling, remove a readable dead orphan, and retain a live one."""
    if os.geteuid() == 0:
        pytest.skip("permission checks do not apply to root")
    inaccessible = short_tmp_parent / "ap-inaccessible"
    inaccessible.mkdir(mode=0o700)
    (inaccessible / _AP_PID_FILE).write_text("99999999", encoding="utf-8")
    inaccessible.chmod(0o000)

    dead = short_tmp_parent / "ap-deadsibling"
    dead.mkdir(mode=0o700)
    (dead / _AP_PID_FILE).write_text("99999999", encoding="utf-8")

    live = short_tmp_parent / "ap-livesibling"
    live.mkdir(mode=0o700)
    (live / _AP_PID_FILE).write_text(str(os.getpid()), encoding="utf-8")

    manager = HarnessProcessManager(tmp_parent=short_tmp_parent)
    try:
        await manager.start()
        assert inaccessible.exists(), "unreadable sibling must be skipped, not removed"
        assert not dead.exists(), "readable dead orphan must still be swept"
        assert live.exists(), "live sibling must remain untouched"
        assert any(
            "cannot inspect" in record.getMessage() and str(inaccessible) in record.getMessage()
            for record in caplog.records
        )
    finally:
        inaccessible.chmod(0o700)
        with contextlib.suppress(Exception):
            await manager.shutdown()


async def test_orphan_sweep_treats_vanishing_child_as_benign_race(
    short_tmp_parent: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An injected is_dir race must not prevent cleanup of the next dead orphan."""
    vanishing = short_tmp_parent / "ap-avanishing"
    vanishing.mkdir(mode=0o700)
    (vanishing / _AP_PID_FILE).write_text("99999999", encoding="utf-8")
    dead = short_tmp_parent / "ap-zzdead"
    dead.mkdir(mode=0o700)
    (dead / _AP_PID_FILE).write_text("99999999", encoding="utf-8")

    real_is_dir = Path.is_dir

    def _racy_is_dir(self: Path, **kwargs: object) -> bool:
        if self.name == "ap-avanishing":
            raise FileNotFoundError(2, "vanished mid-sweep", str(self))
        return real_is_dir(self, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "is_dir", _racy_is_dir)
    manager = HarnessProcessManager(tmp_parent=short_tmp_parent)
    try:
        await manager.start()
        assert not dead.exists(), "sweep must continue past the racy child"
    finally:
        monkeypatch.undo()
        with contextlib.suppress(Exception):
            await manager.shutdown()


# ── Helper-level tests (small, fast) ───────────────────────────


def test_pid_alive_for_self() -> None:
    """The running process is, by definition, alive.

    Sanity check that the helper is wired up correctly — if this
    flips, the orphan-sweep "is sibling alive?" check is broken.
    """
    assert _pid_alive(os.getpid())


def test_pid_alive_for_unallocated_pid() -> None:
    """An almost-certainly-unallocated PID is not alive.

    Uses ``99999999`` as a sentinel that's a valid integer pid
    but vanishingly unlikely to exist. If this becomes flaky
    raise the number.
    """
    assert not _pid_alive(99999999)


async def test_pids_holding_socket_returns_empty_for_missing(
    short_tmp_parent: Path,
) -> None:
    """``lsof`` against a nonexistent socket yields no PIDs.

    Locks in the best-effort contract: the orphan sweep must
    not crash if a socket file disappears between glob and
    lookup. Empty list is the expected result.
    """
    nonexistent = short_tmp_parent / "no-such.sock"
    pids = await _pids_holding_socket(nonexistent)
    assert pids == []


async def test_pids_holding_socket_returns_empty_when_lsof_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    short_tmp_parent: Path,
) -> None:
    """Missing ``lsof`` is best-effort cleanup noise, not a boot failure."""

    async def missing_lsof(*_args: object, **_kwargs: object) -> object:
        raise FileNotFoundError(2, "No such file or directory", "lsof")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing_lsof)

    pids = await _pids_holding_socket(short_tmp_parent / "conv-stale.sock")
    assert pids == []


# ── Per-spawn env override ─────────────────────────────────────


@pytest.mark.parametrize(
    ("inherit_policy", "change_policy_during_spawn"),
    [(False, False), (False, True), (True, False)],
    ids=["no-policy", "ambient-changes-during-spawn", "inherited-policy"],
)
async def test_get_client_env_override_propagates_to_subprocess(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    inherit_policy: bool,
    change_policy_during_spawn: bool,
) -> None:
    """``get_client(env=...)`` threads env vars into the spawned subprocess.

    Verifies the v1 spec-config flow: Omnigent passes per-spec env vars
    via ``env`` to ``get_client``, and the spawned subprocess
    sees them in its own ``os.environ``. Without this propagation,
    Omnigent would have to mutate its own ``os.environ`` (which races
    across concurrent conversations with different specs).
    """
    from omnigent.runtime.harnesses import process_manager as process_manager_module

    policy_key = "HARNESS_TEST_OS_ENV"
    policy = '{"sandbox":{"type":"linux_bwrap","write_paths":[]}}'
    if inherit_policy:
        monkeypatch.setenv(policy_key, policy)
    else:
        monkeypatch.delenv(policy_key, raising=False)
    wait_for_bind = process_manager_module._wait_for_bind

    async def change_ambient_policy(*args: Any, **kwargs: Any) -> None:
        monkeypatch.setenv(policy_key, policy)
        await wait_for_bind(*args, **kwargs)

    if change_policy_during_spawn:
        monkeypatch.setattr(process_manager_module, "_wait_for_bind", change_ambient_policy)
    await manager.start()
    try:
        client = await manager.get_client(
            "conv_env",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_CUSTOM": "marker_alpha"},
        )
        # Subprocess saw the override in its env.
        resp = await client.get("/env/HARNESS_TEST_CUSTOM")
        assert resp.json() == {"value": "marker_alpha"}
        expected_policy = policy if inherit_policy else None
        assert (await client.get(f"/env/{policy_key}")).json() == {"value": expected_policy}
        entry = manager._entries["conv_env"]
        assert entry.os_env_config == expected_policy
        if not change_policy_during_spawn:
            assert await manager.get_client("conv_env", _TEST_HARNESS_NAME, env={}) is client
        if change_policy_during_spawn:
            monkeypatch.setattr(process_manager_module, "_wait_for_bind", wait_for_bind)
            replacement = await manager.get_client(
                "conv_env", _TEST_HARNESS_NAME, env={policy_key: policy}
            )
            assert replacement is not client
            assert entry.process.returncode is not None
            assert (await replacement.get(f"/env/{policy_key}")).json() == {"value": policy}
            assert manager._entries["conv_env"].os_env_config == policy
    finally:
        await manager.shutdown()


@pytest.mark.parametrize("desktop_granted", [False, True])
async def test_spawned_harness_requires_desktop_session_grant(
    manager: HarnessProcessManager, monkeypatch: pytest.MonkeyPatch, desktop_granted: bool
) -> None:
    session_env = {
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
        "XDG_RUNTIME_DIR": "/run/user/1000",
    }
    for name, value in session_env.items():
        monkeypatch.setenv(name, value)
    auth_command = "printf %s test-provider-key"
    await manager.start()
    try:
        client = await manager.get_client(
            "conv_keyring",
            _TEST_HARNESS_NAME,
            env={
                **(session_env if desktop_granted else {}),
                "HARNESS_CODEX_GATEWAY_AUTH_COMMAND": auth_command,
            },
        )
        for name, value in session_env.items():
            response = await client.get(f"/env/{name}")
            assert response.json() == {"value": value if desktop_granted else None}
            assert os.environ[name] == value
        response = await client.get("/env/HARNESS_CODEX_GATEWAY_AUTH_COMMAND")
        assert response.json() == {"value": auth_command}
    finally:
        await manager.shutdown()


async def test_get_client_env_override_is_per_conversation(
    manager: HarnessProcessManager,
) -> None:
    """Different conversations get their own ``env`` overrides.

    Spawns two subprocesses with different env values for the
    same env-var name; each subprocess should see ITS OWN value.
    Without per-spawn isolation, AP's only option would be to
    mutate ``os.environ``, which would race when concurrent
    conversations want different config — the failure mode this
    test guards against.
    """
    await manager.start()
    try:
        client_a = await manager.get_client(
            "conv_a",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_CUSTOM": "alpha"},
        )
        client_b = await manager.get_client(
            "conv_b",
            _TEST_HARNESS_NAME,
            env={"HARNESS_TEST_CUSTOM": "beta"},
        )
        resp_a = await client_a.get("/env/HARNESS_TEST_CUSTOM")
        resp_b = await client_b.get("/env/HARNESS_TEST_CUSTOM")
        assert resp_a.json()["value"] == "alpha"
        assert resp_b.json()["value"] == "beta"
    finally:
        await manager.shutdown()


# ── Runner subprocess cleanup ──────────────────────


async def test_runner_subprocess_exits_on_sigterm(
    manager: HarnessProcessManager,
) -> None:
    """A harness runner exits promptly after a plain SIGTERM.

    This catches the failure mode where ``pkill`` left
    ``omnigent.runtime.harnesses._runner`` processes alive because
    shutdown never reached uvicorn's normal exit path.
    """
    await manager.start()
    try:
        client = await manager.get_client("conv_sigterm", _TEST_HARNESS_NAME)
        runner_pid = (await client.get("/pid")).json()["pid"]
        os.kill(runner_pid, signal.SIGTERM)

        for _ in range(60):
            if not _pid_alive(runner_pid):
                break
            await asyncio.sleep(0.1)
        assert not _pid_alive(runner_pid)
    finally:
        await manager.shutdown()


@pytest.mark.flaky(reruns=2, reruns_delay=0)
async def test_runner_subprocess_exits_when_spawning_parent_exits(
    short_tmp_parent: Path,
    register_test_harness: None,
) -> None:
    """A harness runner exits when its spawning parent process exits.

    The helper process below starts a real ``HarnessProcessManager``
    and real ``_runner`` child, then exits without shutting the
    manager down. The runner's ``--parent-pid`` watchdog should
    observe OS reparenting and terminate itself, preventing the
    orphan accumulation.
    """
    import subprocess
    import textwrap

    parent_script = textwrap.dedent(
        f"""
        import asyncio
        import os
        import pathlib
        from omnigent.runtime.harnesses import _HARNESS_MODULES
        from omnigent.runtime.harnesses.process_manager import HarnessProcessManager

        async def main():
            _HARNESS_MODULES[{_TEST_HARNESS_NAME!r}] = {_TEST_HARNESS_MODULE!r}
            mgr = HarnessProcessManager(tmp_parent=pathlib.Path({str(short_tmp_parent)!r}))
            await mgr.start()
            client = await mgr.get_client('conv_parent_death', {_TEST_HARNESS_NAME!r})
            pid = (await client.get('/pid')).json()['pid']
            print(pid, flush=True)
            os._exit(0)

        asyncio.run(main())
        """
    )
    proc = subprocess.run(
        [sys.executable, "-c", parent_script],
        check=True,
        text=True,
        capture_output=True,
        timeout=30,
        env={**os.environ, "PYTHONPATH": os.getcwd()},
    )
    runner_pid = int(proc.stdout.strip().splitlines()[-1])

    try:
        for _ in range(60):
            if not _pid_alive(runner_pid):
                break
            await asyncio.sleep(0.1)
        assert not _pid_alive(runner_pid)
    finally:
        if _pid_alive(runner_pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(runner_pid, signal.SIGKILL)


async def test_runner_subprocess_hard_exits_when_sigterm_shutdown_wedges(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SIGTERM'ed runner hard-exits even if uvicorn shutdown wedges.

    The fixture starts a background task that ignores cancellation,
    which prevents uvicorn's graceful shutdown from reaching lifespan
    teardown. This exercises the fallback for plain
    ``pkill -f omnigent.runtime.harnesses._runner``: the runner
    should not remain alive forever just because graceful shutdown is
    stuck.
    """
    monkeypatch.setenv("OMNIGENT_HARNESS_SHUTDOWN_TIMEOUT_S", "0.2")
    monkeypatch.setenv("OMNIGENT_HARNESS_HARD_EXIT_TIMEOUT_S", "0.5")
    await manager.start()
    try:
        client = await manager.get_client("conv_stuck_sigterm", _TEST_HARNESS_NAME)
        runner_pid = (await client.get("/pid")).json()["pid"]
        resp = await client.get("/stuck-shutdown")
        assert resp.json()["status"] == "stuck_task_started"
        os.kill(runner_pid, signal.SIGTERM)

        for _ in range(40):
            if not _pid_alive(runner_pid):
                break
            await asyncio.sleep(0.1)
        assert not _pid_alive(runner_pid)
    finally:
        await manager.shutdown()


async def test_orphan_sweep_escalates_to_sigkill(
    short_tmp_parent: Path,
    register_test_harness: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Orphan sweep SIGKILLs runners that survive SIGTERM."""
    from omnigent.runtime.harnesses import process_manager as pm_mod

    killed: list[tuple[int, signal.Signals]] = []
    calls = 0

    async def fake_pids_holding_socket(socket_path: Path) -> list[int]:
        assert socket_path.name == "conv-stale.sock"
        return [12345]

    def fake_pid_alive(pid: int) -> bool:
        assert pid == 12345
        return True

    def fake_kill(pid: int, sig: signal.Signals) -> None:
        nonlocal calls
        calls += 1
        assert pid == 12345
        killed.append((pid, sig))

    monkeypatch.setattr(pm_mod, "_ORPHAN_SIGTERM_GRACE_S", 0)
    monkeypatch.setattr(pm_mod, "_pids_holding_socket", fake_pids_holding_socket)
    monkeypatch.setattr(pm_mod, "_pid_alive", fake_pid_alive)
    monkeypatch.setattr(pm_mod.os, "kill", fake_kill)

    instance_dir = short_tmp_parent / "ap-dead"
    instance_dir.mkdir()
    (instance_dir / "conv-stale.sock").touch()

    await _kill_orphan_runners(instance_dir)

    assert calls == 2
    assert killed == [(12345, signal.SIGTERM), (12345, signal.SIGKILL)]


# ── Mid-spawn cancellation ──────────────────────────────────────


async def test_mid_spawn_cancellation_reaps_subprocess(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Cancelling ``get_client`` while the spawn is still waiting for
    the runner to bind must kill the just-spawned subprocess.

    The subprocess exists from ``create_subprocess_exec`` onward but
    is only registered in ``_entries`` after ``_spawn_entry``
    returns; a cancellation landing inside ``_wait_for_bind`` used
    to leak it — unregistered, so ``release()`` no-ops and the idle
    reaper never sees it.
    """
    from omnigent.runtime.harnesses import process_manager as pm_mod

    await manager.start()
    try:
        spawned: list[asyncio.subprocess.Process] = []
        real_exec = asyncio.create_subprocess_exec

        async def capturing_exec(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            process = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capturing_exec)

        in_bind = asyncio.Event()

        async def hanging_bind(*args: object, **kwargs: object) -> None:
            in_bind.set()
            await asyncio.sleep(3600)

        monkeypatch.setattr(pm_mod, "_wait_for_bind", hanging_bind)

        task = asyncio.create_task(manager.get_client("conv_leak", "test"))
        await asyncio.wait_for(in_bind.wait(), timeout=10.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert spawned, "spawn was never reached"
        process = spawned[0]
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        finally:
            # Never leak the subprocess out of the test, even when
            # the assertion below is about to fail on main.
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode is not None
        assert not manager.has_session("conv_leak")
    finally:
        await manager.shutdown()


async def test_mid_spawn_double_cancellation_still_reaps(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A second cancellation arriving while the first one's cleanup is
    reaping the subprocess must not abort the reap: the corpse-wait
    is shielded, so the process is still collected and the task
    still ends cancelled.
    """
    from omnigent.runtime.harnesses import process_manager as pm_mod

    await manager.start()
    try:
        spawned: list[asyncio.subprocess.Process] = []
        real_exec = asyncio.create_subprocess_exec

        async def capturing_exec(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            process = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capturing_exec)

        in_bind = asyncio.Event()

        async def hanging_bind(*args: object, **kwargs: object) -> None:
            in_bind.set()
            await asyncio.sleep(3600)

        monkeypatch.setattr(pm_mod, "_wait_for_bind", hanging_bind)

        task = asyncio.create_task(manager.get_client("conv_leak2", "test"))
        await asyncio.wait_for(in_bind.wait(), timeout=10.0)
        task.cancel()
        # Let the first cancellation reach the cleanup path, then
        # cancel again so the second one lands on its awaits.
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert spawned, "spawn was never reached"
        process = spawned[0]
        try:
            await asyncio.wait_for(process.wait(), timeout=5.0)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        assert process.returncode is not None
        assert not manager.has_session("conv_leak2")
    finally:
        await manager.shutdown()


# ── Release / shutdown vs cold-spawn races ───────────────────────


async def _cancel_pending(*tasks: asyncio.Task[object] | None) -> None:
    """Cancel any still-pending tasks so a failed assertion cannot hang teardown."""
    for task in tasks:
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, RuntimeError):
                # Bind the result so static analysis does not treat the await
                # as a dead statement (teardown only cares that the task settles).
                _settled = await task
                del _settled


@pytest.mark.parametrize("outcome", ["ready", "cancelled", "write_error"])
async def test_slow_owner_claim_preserves_loop_progress_and_spawn_ownership(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Slow spawn preparation keeps the loop live and drains before shutdown."""
    from omnigent.runtime.harnesses import process_manager as pm_mod
    from tests._helpers.polling import poll_until_async

    await manager.start()
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    original_write = pm_mod.write_owner_claim

    def slow_write(directory: Path, *, filename: str) -> None:
        loop.call_soon_threadsafe(entered.set)
        release.wait(timeout=5.0)
        try:
            if outcome == "write_error":
                raise OSError("owner claim could not be written")
            original_write(directory, filename=filename)
        finally:
            finished.set()

    monkeypatch.setattr(pm_mod, "write_owner_claim", slow_write)
    spawn_process = AsyncMock(wraps=manager._spawn_harness_process)
    monkeypatch.setattr(manager, "_spawn_harness_process", spawn_process)
    spawn = asyncio.create_task(manager.get_client("conv_slow_owner", _TEST_HARNESS_NAME))
    shutdown: asyncio.Task[None] | None = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=10.0)
        assert not finished.is_set(), "owner-file I/O blocked the event loop"
        if outcome == "cancelled":
            spawn.cancel()
            await asyncio.sleep(0)
            spawn.cancel()
            await asyncio.sleep(0)
            assert not spawn.done(), "cancellation abandoned the file writer"
            shutdown = asyncio.create_task(manager.shutdown())
            await poll_until_async(lambda: manager._shutting_down, timeout_s=5.0)
            assert not shutdown.done(), "shutdown raced the pending file writer"
        release.set()
        if outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await spawn
            assert shutdown is not None
            await shutdown
        elif outcome == "write_error":
            with pytest.raises(OSError, match="owner claim could not be written"):
                await spawn
        else:
            await _ping_health(await spawn)
            claim = read_owner_claim(manager.instance_dir, filename=_AP_PID_FILE)
            assert claim is not None and claim.pid == os.getpid()
        assert finished.is_set()
        assert spawn_process.await_count == (1 if outcome == "ready" else 0)
    finally:
        release.set()
        await _cancel_pending(spawn, shutdown)
        if spawn.done() and not spawn.cancelled():
            spawn.exception()
        await manager.shutdown()
    assert not manager.instance_dir.exists()


async def test_release_during_spawn_leaves_no_live_process(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``release`` during cold spawn must not lose to a late registration.

    ``get_client`` holds the per-conversation spawn lock across
    ``_wait_for_bind``, but ``release`` used to only inspect ``_entries``
    under the registry lock. A release that arrived mid-bind saw no entry
    and returned; the spawn then registered a live process that nobody
    owned. Barriers pin the race: release is queued while bind is gated,
    then bind completes so both sides settle under the shared spawn lock.
    """
    from omnigent.runtime.harnesses import process_manager as pm_mod

    await manager.start()
    get_task: asyncio.Task[object] | None = None
    release_task: asyncio.Task[None] | None = None
    allow_bind = asyncio.Event()
    try:
        spawned: list[asyncio.subprocess.Process] = []
        real_exec = asyncio.create_subprocess_exec

        async def capturing_exec(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            process = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capturing_exec)

        in_bind = asyncio.Event()
        real_wait_for_bind = pm_mod._wait_for_bind

        async def gated_bind(*args: object, **kwargs: object) -> None:
            in_bind.set()
            await allow_bind.wait()
            await real_wait_for_bind(*args, **kwargs)

        monkeypatch.setattr(pm_mod, "_wait_for_bind", gated_bind)

        conv_id = "conv_release_during_spawn"
        get_task = asyncio.create_task(manager.get_client(conv_id, _TEST_HARNESS_NAME))
        await asyncio.wait_for(in_bind.wait(), timeout=10.0)
        assert spawned, "spawn was never reached"
        process = spawned[0]
        pid = process.pid

        # Queued behind the spawn lock until bind is allowed to finish.
        release_task = asyncio.create_task(manager.release(conv_id))
        await asyncio.sleep(0)
        assert not release_task.done(), "release returned before spawn released the lock"

        allow_bind.set()
        client = await get_task
        assert client is not None
        assert await release_task is None

        socket_path = manager.instance_dir / f"conv-{conv_id}.sock"
        assert not manager.has_session(conv_id)
        assert conv_id not in manager._entries
        assert not socket_path.exists()
        for _ in range(40):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid), "release-during-spawn left a live harness process"
        assert process.returncode is not None
    finally:
        allow_bind.set()
        await _cancel_pending(get_task, release_task)
        await manager.shutdown()


async def test_release_invalidates_queued_get_client(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``get_client`` queued behind ``release`` must not respawn after teardown.

    Getter A holds the spawn lock mid-bind; ``release`` queues; getter B
    queues behind release. Without a release generation, A registers,
    release closes it, then B acquires the lock and spawns again —
    leaving ``has_session`` True after release. B must fail; a fresh
    ``get_client`` after release may still respawn.
    """
    from omnigent.runtime.harnesses import process_manager as pm_mod

    await manager.start()
    get_a: asyncio.Task[object] | None = None
    get_b: asyncio.Task[object] | None = None
    release_task: asyncio.Task[None] | None = None
    allow_bind = asyncio.Event()
    try:
        spawned: list[asyncio.subprocess.Process] = []
        real_exec = asyncio.create_subprocess_exec

        async def capturing_exec(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            process = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capturing_exec)

        in_bind = asyncio.Event()
        real_wait_for_bind = pm_mod._wait_for_bind

        async def gated_bind(*args: object, **kwargs: object) -> None:
            in_bind.set()
            await allow_bind.wait()
            await real_wait_for_bind(*args, **kwargs)

        monkeypatch.setattr(pm_mod, "_wait_for_bind", gated_bind)

        conv_id = "conv_release_queued_waiter"
        get_a = asyncio.create_task(manager.get_client(conv_id, _TEST_HARNESS_NAME))
        await asyncio.wait_for(in_bind.wait(), timeout=10.0)
        assert spawned, "first spawn was never reached"

        release_task = asyncio.create_task(manager.release(conv_id))
        await asyncio.sleep(0)
        get_b = asyncio.create_task(manager.get_client(conv_id, _TEST_HARNESS_NAME))
        await asyncio.sleep(0)
        assert not release_task.done()
        assert not get_b.done()

        allow_bind.set()
        client_a = await get_a
        assert client_a is not None
        assert await release_task is None

        done, pending = await asyncio.wait({get_b})
        assert not pending
        assert done == {get_b}
        exc = get_b.exception()
        assert isinstance(exc, RuntimeError)
        assert "was released while get_client waited" in str(exc)

        assert len(spawned) == 1, "queued get_client respawned after release"
        assert not manager.has_session(conv_id)
        assert conv_id not in manager._entries
        for process in spawned:
            for _ in range(40):
                if process.returncode is not None and not _pid_alive(process.pid):
                    break
                await asyncio.sleep(0.05)
            assert process.returncode is not None
            assert not _pid_alive(process.pid)

        # A call that starts after release must still be allowed to respawn.
        client = await manager.get_client(conv_id, _TEST_HARNESS_NAME)
        assert manager.has_session(conv_id)
        await _ping_health(client)
        assert len(spawned) == 2
    finally:
        allow_bind.set()
        await _cancel_pending(get_a, get_b, release_task)
        await manager.shutdown()


async def test_shutdown_during_spawn_leaves_no_live_process(
    manager: HarnessProcessManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``shutdown`` during cold spawn must not leave an unregistered process.

    Shutdown used to walk only ``_entries``. A spawn still awaiting
    readiness was invisible, so shutdown could finish and the spawn
    could then register a live process against a torn-down manager.
    Barriers pin the race; after both settle there must be no process,
    socket, or ``_entries`` record.
    """
    from omnigent.runtime.harnesses import process_manager as pm_mod

    await manager.start()
    get_task: asyncio.Task[object] | None = None
    shutdown_task: asyncio.Task[None] | None = None
    allow_bind = asyncio.Event()
    try:
        spawned: list[asyncio.subprocess.Process] = []
        real_exec = asyncio.create_subprocess_exec

        async def capturing_exec(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
            process = await real_exec(*args, **kwargs)  # type: ignore[arg-type]
            spawned.append(process)
            return process

        monkeypatch.setattr(asyncio, "create_subprocess_exec", capturing_exec)

        in_bind = asyncio.Event()
        real_wait_for_bind = pm_mod._wait_for_bind

        async def gated_bind(*args: object, **kwargs: object) -> None:
            in_bind.set()
            await allow_bind.wait()
            await real_wait_for_bind(*args, **kwargs)

        monkeypatch.setattr(pm_mod, "_wait_for_bind", gated_bind)

        conv_id = "conv_shutdown_during_spawn"
        get_task = asyncio.create_task(manager.get_client(conv_id, _TEST_HARNESS_NAME))
        await asyncio.wait_for(in_bind.wait(), timeout=10.0)
        assert spawned, "spawn was never reached"
        process = spawned[0]
        pid = process.pid
        socket_path = manager.instance_dir / f"conv-{conv_id}.sock"

        shutdown_task = asyncio.create_task(manager.shutdown())
        await asyncio.sleep(0)
        assert not shutdown_task.done(), "shutdown finished before in-flight spawn drained"

        allow_bind.set()
        # Spawn either registers-then-gets-released, or discards on the
        # shutting-down check — assert the shutdown-specific errors only.
        done, pending = await asyncio.wait({get_task})
        assert not pending
        assert done == {get_task}
        exc = get_task.exception()
        assert isinstance(exc, RuntimeError)
        assert "shutdown" in str(exc).lower()
        assert await shutdown_task is None

        assert not manager.has_session(conv_id)
        assert conv_id not in manager._entries
        assert not socket_path.exists()
        for _ in range(40):
            if not _pid_alive(pid):
                break
            await asyncio.sleep(0.05)
        assert not _pid_alive(pid), "shutdown-during-spawn left a live harness process"
        assert process.returncode is not None
    finally:
        allow_bind.set()
        await _cancel_pending(get_task, shutdown_task)
        # Idempotent if the test already shut down; still safe if it failed early.
        await manager.shutdown()


async def test_spawn_env_hook_runs_for_each_spawn_but_not_on_reuse(
    manager: HarnessProcessManager,
) -> None:
    calls: list[tuple[str, str, dict[str, str] | None]] = []

    async def complete(
        conversation_id: str, harness: str, env: dict[str, str] | None
    ) -> dict[str, str]:
        calls.append((conversation_id, harness, env))
        return {**(env or {}), "SPAWN_ENV_HOOK": str(len(calls))}

    manager.set_spawn_env_hook(complete)
    await manager.start()
    try:
        client = await manager.get_client("conv_a", _TEST_HARNESS_NAME, env={"BASE": "1"})
        assert (await client.get("/env/SPAWN_ENV_HOOK")).json()["value"] == "1"
        # A live subprocess is reused without asking again.
        assert await manager.get_client("conv_a", _TEST_HARNESS_NAME) is client
        assert calls == [("conv_a", _TEST_HARNESS_NAME, {"BASE": "1"})]
        # After a release (as the idle reaper does) the next spawn asks again.
        await manager.release("conv_a")
        respawned = await manager.get_client("conv_a", _TEST_HARNESS_NAME)
        assert (await respawned.get("/env/SPAWN_ENV_HOOK")).json()["value"] == "2"
        assert len(calls) == 2
    finally:
        await manager.shutdown()
