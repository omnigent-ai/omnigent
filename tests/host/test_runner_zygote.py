"""Tests for the runner zygote forkserver and its host-side client.

These drive a REAL zygote subprocess (``os.fork`` works on macOS and Linux even
though the copy-on-write memory savings are Linux-only), using the zygote's
test seam so forked children exit deterministically instead of booting a real
runner. Fork-safety, the ping/fork/poll/reap protocol, env isolation, and the
daemon's Popen fallback are all covered.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

import omnigent
from omnigent.host import runner_zygote
from omnigent.host.connect import HostProcess
from omnigent.host.identity import HostIdentity
from omnigent.host.runner_zygote import (
    _ZYGOTE_LOST_EXIT_CODE,
    ZygoteManager,
    ZygoteRunnerProc,
    ZygoteUnavailable,
)
from omnigent.inner import _proc
from omnigent.runner import _zygote
from omnigent.runner._zygote import (
    _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR,
    _ZYGOTE_TEST_CHILD_SLEEP_ENV_VAR,
    ZYGOTE_ENABLED_ENV_VAR,
    _disk_build_stamp,
    _GraphStamp,
    _package_source_stamps,
    _source_file_stamps,
    _source_files_match,
    _ZygoteServer,
)
from tests.budgets import budget

# The zygote is POSIX-only: these tests exercise os.fork() and pass_fds, which
# do not exist on Windows.
pytestmark = pytest.mark.posix_only


def _fork_env(exit_code: int) -> dict[str, str]:
    """A fork payload env whose child exits with *exit_code* via the test seam.

    :param exit_code: Code the forked child should exit with.
    :returns: Minimal runner env carrying the test-seam marker.
    """
    return {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: str(exit_code),
    }


@pytest.fixture
def manager(tmp_path):
    """A started :class:`ZygoteManager`, stopped on teardown.

    :param tmp_path: Pytest temp dir for the zygote's own log.
    :returns: A running manager connected to a real zygote subprocess.
    """
    mgr = ZygoteManager(log_path=tmp_path / "zygote.log")
    mgr.start()
    try:
        yield mgr
    finally:
        mgr.stop()


def _wait_exit(proc: ZygoteRunnerProc, timeout: float = 10.0) -> int:
    """Poll *proc* until it reports an exit code.

    :param proc: The forked runner handle.
    :param timeout: Max seconds to wait.
    :returns: The observed exit code.
    :raises AssertionError: If the child does not exit in time.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            return code
        time.sleep(0.05)
    raise AssertionError("forked runner did not exit in time")


@pytest.mark.parametrize("pong", [True, False], ids=["ready", "failed-start"])
def test_concurrent_start_waits_for_initial_ping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pong: bool
) -> None:
    """Prewarming and launching must agree on whether startup actually succeeded."""
    # A scripted subprocess covers a refused ping without importing the runner.
    executable = tmp_path / "delayed-zygote"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, socket\n"
        "sock = socket.socket(fileno=int(os.environ['OMNIGENT_RUNNER_ZYGOTE_CONTROL_FD']))\n"
        "sock.recv(4096)\n"
        f"sock.sendall({(json.dumps({'pong': pong}) + chr(10)).encode()!r})\n"
        "while sock.recv(4096):\n"
        "    pass\n"
    )
    executable.chmod(0o700)
    manager = ZygoteManager(python_executable=str(executable), log_path=tmp_path / "zygote.log")
    first_unlock = threading.Event()
    continue_start = threading.Event()
    control_lock = manager._lock

    class PauseFirstUnlock:
        """Force the competing start into the first control-lock release window."""

        paused = False

        def __enter__(self):
            control_lock.acquire()

        def __exit__(self, *_exc):
            pause = not self.paused
            self.paused = True
            control_lock.release()
            if pause:
                first_unlock.set()
                assert continue_start.wait(timeout=10)

    monkeypatch.setattr(manager, "_lock", PauseFirstUnlock())
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(manager.start)
        try:
            assert first_unlock.wait(timeout=5)
            second_entered = threading.Event()

            def start_again() -> None:
                second_entered.set()
                manager.start()

            second = pool.submit(start_again)
            assert second_entered.wait(timeout=5)
            with pytest.raises(TimeoutError):
                second.result(timeout=0.05)
            continue_start.set()
            for started in (first, second):
                if pong:
                    started.result(timeout=5)
                else:
                    with pytest.raises(ZygoteUnavailable, match="did not answer ping"):
                        started.result(timeout=5)
            assert manager.is_running() is pong
        finally:
            continue_start.set()
            manager.stop()


def test_import_graph_is_single_threaded() -> None:
    """The runner import graph starts no threads — the fork-safety invariant.

    A zygote forks from this state, so any import-time thread would risk child
    deadlocks. Asserted in a FRESH interpreter (not the shared pytest process,
    which carries its own fixture/timeout threads) so the check reflects only
    the import graph — exactly the state the zygote forks from.
    """
    probe = "\n".join(
        [
            "from omnigent.runner._zygote import _import_runner_graph",
            "import sys",
            "import threading",
            "_import_runner_graph()",
            "print(threading.active_count())",
            "print([t.name for t in threading.enumerate()])",
            "print(all(name in sys.modules for name in (",
            "    'omnigent.runner.background_titles.claude_native',",
            "    'omnigent.runner.background_titles.codex_native',",
            "    'omnigent.runner.background_titles.sdk',",
            ")))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "1", result.stdout
    assert lines[-1] == "True", result.stdout


def test_deferred_graph_keeps_the_zygote_single_threaded() -> None:
    """The deferred graph (optional Databricks SDK) also starts no threads.

    The zygote loads it after it starts serving, then keeps forking, so the
    same fork-safety invariant applies. Checked in a fresh interpreter like
    the eager graph above.
    """
    probe = "\n".join(
        [
            "import importlib.util",
            "import sys",
            "import threading",
            "from omnigent.runner._zygote import _import_deferred_graph, _import_runner_graph",
            "_import_runner_graph()",
            "_import_deferred_graph()",
            "print(threading.active_count())",
            "has_sdk = importlib.util.find_spec('databricks.sdk') is not None",
            "print(not has_sdk or 'databricks.sdk.config' in sys.modules)",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().splitlines()
    assert lines[0] == "1", result.stdout
    assert lines[-1] == "True", result.stdout


def test_zygote_loads_the_deferred_graph_once_nothing_is_pending(monkeypatch) -> None:
    """A request already waiting is answered first; the deferred import runs once after."""
    order: list[str] = []
    real_send = _zygote._send

    def _record_send(conn: socket.socket, payload: dict) -> None:
        order.append("reply")
        real_send(conn, payload)

    imported = threading.Event()

    def _record_import() -> None:
        order.append("import")

    monkeypatch.setattr(_zygote, "_send", _record_send)
    monkeypatch.setattr(_zygote, "_import_deferred_graph", _record_import)
    monkeypatch.setattr(_zygote, "_DEFERRED_IMPORT_IDLE_S", 0.05)

    def _record_thread_check() -> None:
        order.append("thread-check")
        imported.set()

    monkeypatch.setattr(_zygote, "_exit_unless_single_threaded", _record_thread_check)
    monkeypatch.setattr(_zygote.gc, "freeze", lambda: order.append("freeze"))

    daemon_side, zygote_side = socket.socketpair()
    daemon_side.sendall(b'{"cmd": "ping"}\n')
    server = _ZygoteServer(zygote_side)
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    replies = daemon_side.makefile("r")
    try:
        assert json.loads(replies.readline()) == {"pong": True}
        # A ping sent before the import finishes is (correctly) served first;
        # wait so the second request deterministically lands after it.
        assert imported.wait(timeout=5)
        daemon_side.sendall(b'{"cmd": "ping"}\n')
        assert json.loads(replies.readline()) == {"pong": True}
    finally:
        replies.close()
        daemon_side.close()
        thread.join(timeout=5)

    assert not thread.is_alive()
    # The refreeze and fork-safety check run after the import, before any later fork.
    assert order == ["reply", "import", "freeze", "thread-check", "reply"]


def test_zygote_serves_a_request_that_follows_the_startup_ping_before_importing(
    monkeypatch,
) -> None:
    """A cold host's first fork is sent once the startup ping answers; it must not queue
    behind the deferred import."""
    order: list[str] = []
    real_send = _zygote._send

    def _record_send(conn: socket.socket, payload: dict) -> None:
        order.append("reply")
        real_send(conn, payload)

    imported = threading.Event()

    def _record_import() -> None:
        order.append("import")
        imported.set()

    monkeypatch.setattr(_zygote, "_send", _record_send)
    monkeypatch.setattr(_zygote, "_import_deferred_graph", _record_import)
    monkeypatch.setattr(_zygote, "_exit_unless_single_threaded", lambda: None)
    monkeypatch.setattr(_zygote.gc, "freeze", lambda: None)
    monkeypatch.setattr(_zygote, "_DEFERRED_IMPORT_IDLE_S", 0.3)

    daemon_side, zygote_side = socket.socketpair()
    server = _ZygoteServer(zygote_side)
    thread = threading.Thread(target=server.serve, daemon=True)
    thread.start()
    replies = daemon_side.makefile("r")
    try:
        daemon_side.sendall(b'{"cmd": "ping"}\n')
        assert json.loads(replies.readline()) == {"pong": True}
        # Nothing was pending when the ping was answered; the next request still wins.
        daemon_side.sendall(b'{"cmd": "ping"}\n')
        assert json.loads(replies.readline()) == {"pong": True}
        assert order == ["reply", "reply"]
        # A live runner's exit-status polls must not keep the import waiting forever.
        while not imported.is_set():
            daemon_side.sendall(b'{"cmd": "poll", "pid": 1}\n')
            assert "returncode" in json.loads(replies.readline())
            time.sleep(0.05)
    finally:
        replies.close()
        daemon_side.close()
        thread.join(timeout=5)

    assert order[:2] == ["reply", "reply"]
    assert order.count("import") == 1


def test_failed_deferred_preload_does_not_stop_the_zygote(monkeypatch) -> None:
    """An optional preload that raises (e.g. an SDK OSError) leaves the zygote serving."""
    import builtins

    real_import = builtins.__import__

    def _failing_import(name: str, *args, **kwargs):
        if name == "databricks.sdk.config":
            raise OSError("credential probe failed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _failing_import)

    _zygote._import_deferred_graph()  # must not raise


def test_threaded_deferred_preload_preserves_children_and_refuses_new_forks(
    tmp_path: Path,
) -> None:
    """Optional preload must not orphan existing runners when it becomes unsafe to fork."""
    marker = tmp_path / "preloaded"
    script = "\n".join(
        [
            "import os, socket, threading",
            "from pathlib import Path",
            "from omnigent.runner import _zygote as z",
            "z._import_runner_graph()",
            "z._exit_unless_single_threaded()",
            "def preload_with_thread():",
            "    stop = threading.Event()",
            "    threading.Thread(target=stop.wait, name='optional-preload-worker', "
            "daemon=True).start()",
            f"    Path({str(marker)!r}).write_text(str(next(iter(server._live))))",
            # The real server is the subject; the optional import is the fault boundary.
            "z._import_deferred_graph = preload_with_thread",
            "z._DEFERRED_IMPORT_IDLE_S = 0.05",
            "sock = socket.socket(fileno=int(os.environ[z.ZYGOTE_CONTROL_FD_ENV_VAR]))",
            "server = z._ZygoteServer(sock)",
            "server.serve()",
        ]
    )
    client, server = socket.socketpair()
    client.settimeout(10)
    requests = [
        {"cmd": "ping"},
        {
            "cmd": "fork",
            "env": _sleep_env(60),
            "cwd": str(tmp_path),
            "log_path": str(tmp_path / "runner.log"),
        },
    ]
    # Queue both requests before startup so a child exists before deferred loading.
    client.sendall(b"".join(json.dumps(r).encode() + b"\n" for r in requests))
    parent = subprocess.Popen(
        [sys.executable, "-c", script],
        env={**os.environ, _zygote.ZYGOTE_CONTROL_FD_ENV_VAR: str(server.fileno())},
        pass_fds=(server.fileno(),),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server.close()
    replies = client.makefile("rb")
    child_pid = None
    child_reaped = False

    def exchange(request: dict) -> dict:
        client.sendall(json.dumps(request).encode() + b"\n")
        line = replies.readline()
        assert line, "forkserver exited while an existing runner still depended on it"
        return json.loads(line)

    try:
        assert json.loads(replies.readline()) == {"pong": True}
        child_pid = json.loads(replies.readline())["pid"]
        deadline = time.monotonic() + 10
        while not marker.exists():
            assert time.monotonic() < deadline, "optional preload did not run"
            time.sleep(0.01)
        assert exchange({"cmd": "ping"}) == {"pong": True}
        assert parent.poll() is None
        assert exchange({"cmd": "poll", "pid": child_pid}) == {"returncode": None}
        for command in ["fork", "fork_harness"]:
            reply = exchange({"cmd": command, "env": _fork_env(0), "cwd": str(tmp_path)})
            assert "single-threaded" in reply["error"]
            assert "pid" not in reply
        os.kill(child_pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while (reply := exchange({"cmd": "poll", "pid": child_pid}))["returncode"] is None:
            assert time.monotonic() < deadline, "existing child was not reaped"
            time.sleep(0.01)
        child_reaped = True
        assert reply == {"returncode": -signal.SIGKILL}
    finally:
        if not child_reaped and child_pid is None and marker.exists():
            child_pid = int(marker.read_text())
        if not child_reaped and child_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)
        replies.close()
        client.close()
        try:
            parent.wait(timeout=5)
        except subprocess.TimeoutExpired:
            parent.kill()
            parent.wait(timeout=5)


def test_manager_starts_and_pings(manager: ZygoteManager) -> None:
    """A started manager has a live zygote pid answering the control socket.

    :param manager: The started manager fixture.
    """
    assert manager.is_running()
    assert isinstance(manager.pid, int)


@pytest.fixture
def managed_child() -> Iterator[tuple[ZygoteManager, subprocess.Popen[bytes]]]:
    """A manager with a tiny direct child that exits when its stdin closes."""
    proc = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(7)"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    mgr = ZygoteManager()
    mgr._proc = proc
    try:
        yield mgr, proc
    finally:
        assert proc.stdin is not None
        proc.stdin.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def test_unreaped_pid_is_none_before_start() -> None:
    """An unstarted manager has no child exit status to protect."""
    mgr = ZygoteManager()
    assert mgr.unreaped_pid is None
    assert mgr.pid is None


def test_unreaped_pid_collects_exit_and_preserves_status(managed_child) -> None:
    """Polling stops protecting an exited child without losing its exit code."""
    mgr, proc = managed_child
    assert mgr.unreaped_pid == proc.pid
    assert proc.returncode is None
    assert proc.stdin is not None
    proc.stdin.close()

    deadline = time.monotonic() + 5
    while mgr.unreaped_pid is not None:
        assert time.monotonic() < deadline, "child did not exit in time"
        time.sleep(0.01)

    assert proc.returncode == 7
    assert mgr.pid == proc.pid
    assert mgr.unreaped_pid is None
    assert proc.wait(timeout=0) == 7
    with pytest.raises(ChildProcessError):
        os.waitpid(proc.pid, os.WNOHANG)


def test_unreaped_pid_does_not_use_control_lock_or_socket(managed_child, monkeypatch) -> None:
    """The host can collect zygote exits even while its control channel is busy."""
    mgr, proc = managed_child

    class ForbiddenLock:
        def __enter__(self):
            pytest.fail("unreaped_pid must not acquire the control lock")

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr(mgr, "_lock", ForbiddenLock())
    monkeypatch.setattr(
        mgr, "_exchange", lambda _request: pytest.fail("unreaped_pid must not use the socket")
    )
    assert mgr.unreaped_pid == proc.pid


def test_unreaped_pid_snapshots_process_during_stop(managed_child, monkeypatch) -> None:
    """Concurrent shutdown cannot replace the Popen between its poll and pid read."""
    mgr, proc = managed_child
    original_poll = proc.poll

    def poll_during_stop():
        mgr._proc = None
        return original_poll()

    monkeypatch.setattr(proc, "poll", poll_during_stop)
    assert mgr.unreaped_pid == proc.pid
    assert mgr.pid is None


def test_fork_runner_reports_pid_and_exit_code(manager: ZygoteManager, tmp_path) -> None:
    """A forked runner reports a distinct pid and its real exit code.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    proc = manager.fork_runner(_fork_env(0), str(tmp_path / "runner.log"), str(tmp_path))
    assert isinstance(proc, ZygoteRunnerProc)
    assert proc.pid != manager.pid
    assert _wait_exit(proc) == 0


def test_fork_runner_nonzero_exit_is_reported(manager: ZygoteManager, tmp_path) -> None:
    """A non-zero child exit surfaces through poll(), matching Popen semantics.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    proc = manager.fork_runner(_fork_env(7), str(tmp_path / "runner.log"), str(tmp_path))
    assert _wait_exit(proc) == 7


def test_child_systemexit_code_is_preserved(manager: ZygoteManager, tmp_path) -> None:
    """A child raising SystemExit(N) reports code N, not a flattened 1.

    Mirrors ``python -m omnigent.runner._entry`` semantics: main() raises
    SystemExit on a tunnel rejection, and the fork guard must preserve the code
    rather than turning it into a traceback + exit 1.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    env = _fork_env(5)
    env["OMNIGENT_RUNNER_ZYGOTE_TEST_CHILD_RAISE"] = "1"
    proc = manager.fork_runner(env, str(tmp_path / "runner.log"), str(tmp_path))
    assert _wait_exit(proc) == 5


def test_zygote_serves_multiple_forks(manager: ZygoteManager, tmp_path) -> None:
    """The zygote keeps serving fork requests after a child has exited.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child logs.
    """
    first = manager.fork_runner(_fork_env(0), str(tmp_path / "a.log"), str(tmp_path))
    assert _wait_exit(first) == 0
    second = manager.fork_runner(_fork_env(3), str(tmp_path / "b.log"), str(tmp_path))
    assert second.pid != first.pid
    assert _wait_exit(second) == 3


def test_signal_of_exited_runner_is_a_safe_noop(manager: ZygoteManager, tmp_path) -> None:
    """terminate()/kill() on an already-exited runner must not raise.

    The daemon's stop/cleanup paths signal handles that may have exited between
    the poll and the signal, so this must be swallowed.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    proc = manager.fork_runner(_fork_env(0), str(tmp_path / "runner.log"), str(tmp_path))
    assert _wait_exit(proc) == 0
    proc.terminate()
    proc.kill()


@pytest.mark.parametrize("method", ["terminate", "kill"])
@pytest.mark.parametrize("identity", ["reused", "gone", "cached_exit"])
def test_signal_preserves_runner_identity(
    monkeypatch: pytest.MonkeyPatch, method: str, identity: str
) -> None:
    proc = ZygoteRunnerProc(os.getpid(), ZygoteManager())
    assert proc._process is not None
    if identity == "reused":
        proc._process._ident = (proc.pid, -1.0)
    elif identity == "gone":
        proc._process = None
    else:
        proc.returncode = 7
    raw_signal = Mock()
    monkeypatch.setattr("os.kill", raw_signal)

    getattr(proc, method)()

    raw_signal.assert_not_called()
    assert proc.returncode == (7 if identity == "cached_exit" else None)


@pytest.mark.parametrize(
    "method, expected_signal", [("terminate", signal.SIGTERM), ("kill", signal.SIGKILL)]
)
@pytest.mark.parametrize("failure", [None, psutil.NoSuchProcess, psutil.AccessDenied, OSError])
def test_signal_uses_captured_process_without_control_exchange(
    monkeypatch: pytest.MonkeyPatch, method: str, expected_signal: int, failure: type | None
) -> None:
    original_process = Mock()
    if failure is not None:
        original_process.send_signal.side_effect = failure(123)
    process_factory = Mock(return_value=original_process)
    monkeypatch.setattr("psutil.Process", process_factory)
    manager = ZygoteManager()
    proc = ZygoteRunnerProc(123, manager)
    process_factory.side_effect = AssertionError("must not recapture a recycled PID")
    monkeypatch.setattr(manager, "_exchange", Mock(side_effect=AssertionError("control IPC")))
    raw_signal = Mock()
    monkeypatch.setattr("os.kill", raw_signal)

    getattr(proc, method)()

    original_process.send_signal.assert_called_once_with(expected_signal)
    raw_signal.assert_not_called()
    assert proc.returncode is None


def test_stop_forked_runner_does_not_wait_for_control_lock(
    manager: ZygoteManager, tmp_path: Path
) -> None:
    """Stopping a runner must not join another forkserver control exchange."""
    proc = manager.fork_runner(_sleep_env(30), str(tmp_path / "runner.log"), str(tmp_path))
    try:
        with ThreadPoolExecutor(max_workers=1) as workers:
            with manager._lock:
                stopped = workers.submit(HostProcess._stop_runner_proc, proc)
                stopped.result(timeout=2)
                assert not _proc.process_alive(proc.pid)
                assert proc.returncode is None
        assert _wait_exit(proc) == -signal.SIGTERM
    finally:
        proc.kill()
        _wait_exit(proc)


@pytest.mark.parametrize("ignore_term", [False, True])
def test_stop_forked_runner_waits_for_exit_without_consuming_its_status(ignore_term: bool) -> None:
    """The OS wait must handle zombies and escalate a runner ignoring TERM."""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys; "
            + ("signal.signal(signal.SIGTERM, signal.SIG_IGN); " if ignore_term else "")
            + "print('ready', flush=True); sys.stdin.buffer.read()",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline() == b"ready\n"
        proc = ZygoteRunnerProc(child.pid, ZygoteManager())
        with ThreadPoolExecutor(max_workers=1) as workers:
            stopped = workers.submit(HostProcess._stop_runner_proc, proc)
            stopped.result(timeout=8)
        assert not _proc.process_alive(child.pid)
        assert proc.returncode is None
        assert child.wait(timeout=1) == -(signal.SIGKILL if ignore_term else signal.SIGTERM)
    finally:
        child.kill()
        child.wait(timeout=5)
        if child.stdin is not None:
            child.stdin.close()
        if child.stdout is not None:
            child.stdout.close()


def test_stop_forked_runner_preserves_cached_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    proc = ZygoteRunnerProc(os.getpid(), ZygoteManager())
    proc.returncode = 7
    monkeypatch.setattr("psutil.Process.terminate", lambda _self: pytest.fail("already exited"))

    HostProcess._stop_runner_proc(proc)

    assert proc.returncode == 7


@pytest.mark.parametrize("already_gone", [False, True], ids=["reused", "gone-before-handle"])
def test_stop_forked_runner_does_not_signal_a_missing_identity(
    monkeypatch: pytest.MonkeyPatch, already_gone: bool
) -> None:
    original_process = Mock()
    original_process.is_running.return_value = False
    process_factory = Mock(return_value=original_process)
    if already_gone:
        process_factory.side_effect = psutil.NoSuchProcess(123)
    monkeypatch.setattr("psutil.Process", process_factory)
    proc = ZygoteRunnerProc(123, ZygoteManager())
    process_factory.side_effect = AssertionError("must not recapture a recycled PID")

    HostProcess._stop_runner_proc(proc)

    original_process.terminate.assert_not_called()
    original_process.kill.assert_not_called()
    assert proc.returncode is None


def test_stop_forked_runner_reports_a_signal_permission_failure(
    monkeypatch: pytest.MonkeyPatch, managed_child
) -> None:
    manager, child = managed_child
    proc = ZygoteRunnerProc(child.pid, manager)
    monkeypatch.setattr(
        "psutil.Process.terminate", Mock(side_effect=psutil.AccessDenied(proc.pid))
    )

    with pytest.raises(psutil.AccessDenied):
        HostProcess._stop_runner_proc(proc)


@pytest.mark.asyncio
async def test_abandoned_forked_spawn_consumes_its_exit_status(
    manager: ZygoteManager, tmp_path: Path
) -> None:
    proc = manager.fork_runner(_sleep_env(30), str(tmp_path / "runner.log"), str(tmp_path))
    host = HostProcess(
        identity=HostIdentity(host_id="host-abandoned", name="test"),
        server_url="http://localhost:8000",
    )
    spawn = asyncio.get_running_loop().create_future()
    spawn.set_result((proc, tmp_path / "runner.log"))
    try:
        await host._stop_abandoned_spawn(spawn)
        assert proc.returncode == -signal.SIGTERM
        assert not _proc.process_alive(proc.pid)
        assert manager.poll(proc.pid) is None
    finally:
        proc.kill()


def test_poll_after_stop_reports_live_runner_as_none(manager: ZygoteManager, tmp_path) -> None:
    """A still-live runner polls as None once the zygote is stopped.

    With the control socket gone the manager can't learn the exit code, so it
    probes the pid: a still-live runner reports None (the runner's own orphan
    watchdog handles teardown) rather than a bogus exit or a crash.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    proc = manager.fork_runner(_sleep_env(30), str(tmp_path / "runner.log"), str(tmp_path))
    manager.stop()
    try:
        assert proc.poll() is None  # pid still alive -> honestly "still live"
    finally:
        proc.kill()


@pytest.mark.parametrize("exit_before_restart", [False, True])
def test_old_runner_exit_is_detected_after_zygote_restart(
    manager: ZygoteManager, tmp_path: Path, exit_before_restart: bool
) -> None:
    """A new forkserver cannot supply exit status for the old one's children."""
    proc = manager.fork_runner(_sleep_env(30), str(tmp_path / "old.log"), str(tmp_path))
    manager.stop()
    try:
        if exit_before_restart:
            proc.kill()
        manager.start()
        if not exit_before_restart:
            assert proc.poll() is None
            proc.kill()

        deadline = time.monotonic() + 10
        while _proc.process_alive(proc.pid):
            assert time.monotonic() < deadline, "old runner did not exit"
            time.sleep(0.01)
        assert proc.poll() == _ZYGOTE_LOST_EXIT_CODE
        assert proc.wait(timeout=1) == _ZYGOTE_LOST_EXIT_CODE

        fresh = manager.fork_runner(_fork_env(7), str(tmp_path / "new.log"), str(tmp_path))
        assert _wait_exit(fresh) == 7
    finally:
        proc.kill()


def test_cached_runner_exit_survives_zygote_restart(manager: ZygoteManager, tmp_path) -> None:
    proc = manager.fork_runner(_fork_env(3), str(tmp_path / "old.log"), str(tmp_path))
    assert _wait_exit(proc) == 3
    manager.stop()
    manager.start()
    assert proc.poll() == 3


@pytest.mark.parametrize("actual_exit", [0, 7, -signal.SIGTERM])
def test_concurrent_poll_preserves_known_exit(
    monkeypatch: pytest.MonkeyPatch, actual_exit: int
) -> None:
    """A late unavailable-control fallback cannot replace a real exit reply."""
    monkeypatch.setattr(psutil, "Process", Mock(return_value=Mock()))
    manager = ZygoteManager()
    proc = ZygoteRunnerProc(123, manager)
    actual_reply_ready = threading.Event()
    release_actual_reply = threading.Event()
    second_poll_ready = threading.Event()
    release_fallback = threading.Event()
    poll_lock = getattr(proc, "_poll_lock", threading.Lock())
    exchanges: list[str] = []

    class ObservePollLock:
        def __enter__(self):
            if not poll_lock.acquire(blocking=False):
                second_poll_ready.set()
                poll_lock.acquire()

        def __exit__(self, *_exc):
            poll_lock.release()

    class PausedExitReply(dict):
        def get(self, key, default=None):
            # The manager's exchange lock has already been released here.
            actual_reply_ready.set()
            assert release_actual_reply.wait(timeout=5)
            return super().get(key, default)

    def exchange(request, *, zygote_generation=None):
        with manager._lock:
            exchanges.append(request["cmd"])
            if len(exchanges) == 1:
                return PausedExitReply(returncode=actual_exit)
            raise ZygoteUnavailable("control lost after the real exit reply")

    def runner_alive(pid):
        assert pid == 123
        second_poll_ready.set()
        assert release_fallback.wait(timeout=5)
        return False

    # The lock observation and fallback provide the same barrier on old/new code.
    monkeypatch.setattr(proc, "_poll_lock", ObservePollLock(), raising=False)
    monkeypatch.setattr(manager, "_exchange", exchange)
    monkeypatch.setattr(_proc, "process_alive", runner_alive)
    with ThreadPoolExecutor(max_workers=2) as workers:
        try:
            first = workers.submit(proc.poll)
            assert actual_reply_ready.wait(timeout=5)
            second = workers.submit(proc.poll)
            assert second_poll_ready.wait(timeout=5)
            release_actual_reply.set()
            assert first.result(timeout=5) == actual_exit
            assert proc.returncode == actual_exit
            release_fallback.set()

            assert second.result(timeout=5) == actual_exit
            assert proc.returncode == actual_exit
            assert exchanges == ["poll"]
        finally:
            release_actual_reply.set()
            release_fallback.set()


def test_fork_after_stop_raises_unavailable(manager: ZygoteManager, tmp_path) -> None:
    """Forking after stop() raises ZygoteUnavailable so the daemon can fall back.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    manager.stop()
    with pytest.raises(ZygoteUnavailable):
        manager.fork_runner(_fork_env(0), str(tmp_path / "runner.log"), str(tmp_path))


@pytest.mark.parametrize(
    ("initial_reply", "late_reply"),
    [
        (b"", b'{"pid":123456}\n'),
        (b'{"pid":', b"123456}\n"),
        (b"invalid\n", b'{"pid":123456}\n'),
        (b"[]\n", b'{"pid":123456}\n'),
        (b"\xff\n", b'{"pid":123456}\n'),
    ],
    ids=["timeout", "partial-timeout", "malformed", "non-object", "invalid-utf8"],
)
def test_failed_control_channel_never_assigns_a_late_reply(
    tmp_path: Path, initial_reply: bytes, late_reply: bytes
) -> None:
    """A concurrent launch must not receive an earlier fork's delayed PID."""
    client, peer = socket.socketpair()
    manager = ZygoteManager()
    manager._sock = client
    client.settimeout(0.02)
    try:
        peer.sendall(initial_reply)
        with pytest.raises(ZygoteUnavailable):
            manager.fork_runner(_fork_env(0), str(tmp_path / "first.log"), str(tmp_path))
        assert json.loads(peer.recv(65536))["cmd"] == "fork"
        peer.sendall(late_reply)

        with pytest.raises(ZygoteUnavailable):
            manager.fork_runner(_fork_env(0), str(tmp_path / "second.log"), str(tmp_path))
        peer.setblocking(False)
        with pytest.raises(BlockingIOError):
            peer.recv(1)
        assert client.fileno() >= 0
    finally:
        manager.stop()
        peer.close()


def test_failed_control_channel_preserves_live_children(
    manager: ZygoteManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Losing control replies cannot stop the shared parent or fail live runners."""
    child = manager.fork_runner(_sleep_env(30), str(tmp_path / "runner.log"), str(tmp_path))
    original_socket = manager._sock
    try:
        with monkeypatch.context() as fault:

            def timeout(_socket: socket.socket) -> dict[str, object]:
                raise TimeoutError("control reply timed out")

            fault.setattr(manager, "_read_reply", timeout)
            assert child.poll() is None

        assert manager._sock is original_socket
        assert original_socket is not None and original_socket.fileno() >= 0
        assert manager.is_running()
        assert _proc.process_alive(child.pid)
        assert child.poll() is None
        with pytest.raises(ZygoteUnavailable):
            manager.start()
        child.kill()
        assert _wait_exit(child) == _ZYGOTE_LOST_EXIT_CODE
        manager.stop()
        manager.start()
        fresh = manager.fork_runner(_fork_env(7), str(tmp_path / "fresh.log"), str(tmp_path))
        assert _wait_exit(fresh) == 7
    finally:
        child.kill()


def test_fork_refusal_keeps_control_channel_usable(tmp_path: Path) -> None:
    """A complete refusal reply leaves later fork replies aligned."""
    client, peer = socket.socketpair()
    manager = ZygoteManager()
    manager._sock = client
    client.settimeout(1)
    try:
        peer.sendall(b'{"error":"fork refused"}\n')
        with pytest.raises(ZygoteUnavailable, match="fork refused"):
            manager.fork_runner(_fork_env(0), str(tmp_path / "first.log"), str(tmp_path))
        assert json.loads(peer.recv(65536))["cmd"] == "fork"
        peer.sendall(b'{"pid":123456}\n')
        child = manager.fork_runner(_fork_env(0), str(tmp_path / "second.log"), str(tmp_path))
        assert child.pid == 123456
        assert json.loads(peer.recv(65536))["cmd"] == "fork"
    finally:
        manager.stop()
        peer.close()


def test_child_env_is_isolated_between_forks(manager: ZygoteManager, tmp_path) -> None:
    """Each fork's env fully replaces the child environment (no cross-leak).

    The test-seam child echoes its view of ``OMNIGENT_ZYGOTE_MARKER`` to its
    log; two forks with different markers must each see only their own value.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child logs.
    """
    log_a = tmp_path / "a.log"
    log_b = tmp_path / "b.log"
    env_a = _fork_env(0)
    env_a["OMNIGENT_ZYGOTE_MARKER"] = "aaa"
    env_b = _fork_env(0)
    env_b["OMNIGENT_ZYGOTE_MARKER"] = "bbb"

    proc_a = manager.fork_runner(env_a, str(log_a), str(tmp_path))
    assert _wait_exit(proc_a) == 0
    proc_b = manager.fork_runner(env_b, str(log_b), str(tmp_path))
    assert _wait_exit(proc_b) == 0

    assert proc_a.pid != proc_b.pid
    assert "marker=aaa" in log_a.read_text()
    assert "marker=bbb" in log_b.read_text()


def test_forked_runner_runs_in_the_requested_workspace(manager: ZygoteManager, tmp_path) -> None:
    """The forked child chdirs into the workspace, not the zygote's own cwd.

    A daemon may outlive the checkout it started from, so a runner that
    inherited its cwd would raise ``FileNotFoundError`` from every
    ``Path.cwd()``. The seam child echoes its cwd to its log.

    :param manager: The started manager fixture (cwd = the pytest process's).
    :param tmp_path: Temp dir for the workspace and the child's log.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = tmp_path / "runner.log"

    proc = manager.fork_runner(_fork_env(0), str(log), str(workspace))
    assert _wait_exit(proc) == 0

    assert f"cwd={workspace.resolve()}\n" in log.read_text()


def test_runner_setup_failure_lands_in_the_runner_log(manager: ZygoteManager, tmp_path) -> None:
    """A child that fails before the runner starts writes the cause to its own log.

    The host's exit report reads only the runner log, so a setup failure such
    as a vanished workspace must not leave that log empty.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    log = tmp_path / "runner.log"

    proc = manager.fork_runner(_fork_env(0), str(log), str(tmp_path / "gone"))

    assert _wait_exit(proc) == 1
    assert "FileNotFoundError" in log.read_text()


def test_stale_payload_tty_fd_is_cleared_in_child(manager: ZygoteManager, tmp_path) -> None:
    """A daemon-side OMNIGENT_LOG_TTY_FD in the payload never leaks as-is.

    The terminal-mirror fd is only valid as its zygote-local number. With no
    terminal mirror on the zygote, a stale payload value must be cleared in the
    child rather than passed through (a wrong fd number would misdirect writes).

    :param manager: The started manager fixture (no terminal mirror).
    :param tmp_path: Temp dir for the child's log.
    """
    env = _fork_env(0)
    env["OMNIGENT_LOG_TTY_FD"] = "999"  # bogus daemon-side number
    log = tmp_path / "runner.log"
    proc = manager.fork_runner(env, str(log), str(tmp_path))
    assert _wait_exit(proc) == 0
    assert "tty_fd=\n" in log.read_text()


def test_discarded_manager_never_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start that arrives after the manager was discarded spawns nothing."""
    mgr = ZygoteManager()
    monkeypatch.setattr(
        mgr, "_spawn_zygote_process", lambda _fd: pytest.fail("a discarded zygote spawned")
    )

    mgr.discard()

    with pytest.raises(ZygoteUnavailable, match="discarded"):
        mgr.start()
    assert not mgr.is_running()


def test_discard_stops_a_started_zygote(manager: ZygoteManager) -> None:
    """Discarding a running zygote reaps it."""
    zygote = psutil.Process(manager.pid)

    manager.discard()

    assert not manager.is_running()
    assert not zygote.is_running()


@pytest.mark.parametrize(
    ("usable_cpus", "enabled", "starts"),
    [(1, "1", False), (2, "1", True), (2, "0", False)],
    ids=["one-cpu", "two-cpus", "opted-out"],
)
def test_start_before_imports_needs_two_usable_cpus(
    monkeypatch: pytest.MonkeyPatch, usable_cpus: int, enabled: str, starts: bool
) -> None:
    """One usable CPU, or the opt-out, leaves the zygote start to the host process."""
    started = threading.Event()
    zygote = Mock(start=started.set)
    build = Mock(return_value=zygote)
    monkeypatch.setattr(runner_zygote, "ZygoteManager", build)
    monkeypatch.setenv(ZYGOTE_ENABLED_ENV_VAR, enabled)
    monkeypatch.setattr(_proc, "usable_cpu_count", lambda: usable_cpus)

    handed_over = runner_zygote.prestart_runner_zygote_before_imports()

    if starts:
        assert handed_over is zygote
        assert started.wait(timeout=budget(10.0))
    else:
        assert handed_over is None
        build.assert_not_called()


def test_unstarted_manager_reports_not_running() -> None:
    """A manager that was never started is not running and has no pid."""
    mgr = ZygoteManager()
    assert not mgr.is_running()
    assert mgr.pid is None


def test_malloc_tuning_is_applied_at_the_zygote_exec(monkeypatch, tmp_path) -> None:
    """The glibc arena cap rides on the zygote's exec, not on a fork payload.

    glibc reads MALLOC_ARENA_MAX once, when its allocator initializes at exec.
    The zygote's Popen is the only exec on this path — forked runners merely
    replace ``os.environ``, far too late to configure an allocator — so the cap
    must be set here or it silently stops applying to every runner.

    :param monkeypatch: Fixture used to force the Linux tuning branch.
    :param tmp_path: Temp dir for the zygote log path.
    """
    monkeypatch.setattr("omnigent.inner._proc.IS_LINUX", True)
    captured: dict[str, str] = {}

    class _FakePopen:
        pid = 4321

        def __init__(self, argv, env, **kwargs) -> None:
            captured.update(env)

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    mgr = ZygoteManager(log_path=tmp_path / "zygote.log")
    mgr._spawn_zygote_process(child_fd=7)

    assert captured["MALLOC_ARENA_MAX"] == "2"
    assert captured["MALLOC_TRIM_THRESHOLD_"] == "134217728"


def test_zygote_exec_starts_its_own_session(monkeypatch, tmp_path) -> None:
    """The zygote, and so every runner and harness it forks, leaves the daemon's session.

    A hangup of the daemon's terminal would otherwise reach them mid-turn.

    :param monkeypatch: Fixture used to stub the zygote's Popen.
    :param tmp_path: Temp dir for the zygote log path.
    """
    captured: dict[str, object] = {}

    class _FakePopen:
        pid = 4321

        def __init__(self, argv, env, **kwargs) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    mgr = ZygoteManager(log_path=tmp_path / "zygote.log")
    mgr._spawn_zygote_process(child_fd=7)

    assert captured["start_new_session"] is True


def test_operator_malloc_override_wins_at_the_zygote_exec(monkeypatch, tmp_path) -> None:
    """An explicit MALLOC_ARENA_MAX in the daemon env is not overwritten.

    The tuning is merged with setdefault so an operator who exported a value
    keeps it.

    :param monkeypatch: Fixture used to force Linux and seed the parent env.
    :param tmp_path: Temp dir for the zygote log path.
    """
    monkeypatch.setattr("omnigent.inner._proc.IS_LINUX", True)
    monkeypatch.setenv("MALLOC_ARENA_MAX", "16")
    captured: dict[str, str] = {}

    class _FakePopen:
        pid = 4321

        def __init__(self, argv, env, **kwargs) -> None:
            captured.update(env)

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)
    mgr = ZygoteManager(log_path=tmp_path / "zygote.log")
    mgr._spawn_zygote_process(child_fd=7)

    assert captured["MALLOC_ARENA_MAX"] == "16"


def test_zygote_boots_from_inside_an_omnigent_checkout(monkeypatch, tmp_path) -> None:
    """A daemon whose cwd holds an ``omnigent/`` package still starts a zygote.

    The zygote inherits the daemon's cwd, which ``python -m`` would prepend to
    ``sys.path``, so a daemon started inside an omnigent checkout would import
    that checkout instead of the installed package. Booting against a poisoned
    package proves the spawn keeps cwd off ``sys.path``.

    :param monkeypatch: Fixture used to run from the poisoned directory.
    :param tmp_path: Temp dir holding the poisoned package and the zygote log.
    """
    package = tmp_path / "omnigent"
    package.mkdir()
    (package / "__init__.py").write_text('raise ImportError("poisoned omnigent")\n')
    monkeypatch.chdir(tmp_path)

    mgr = ZygoteManager(log_path=tmp_path / "zygote.log")
    mgr.start()
    try:
        assert mgr.is_running()
    finally:
        mgr.stop()


# ── Harness-fork path (fork_harness) ──────────────────────────────
#
# The zygote also forks HARNESS children on request, sharing the harness import
# graph copy-on-write. In production the request arrives on a per-runner control
# socket (minted by a runner fork); the zygote handles ``fork_harness`` on any
# socket, so these tests drive it over the manager's daemon socket directly.


def _control_exchange(manager: ZygoteManager, request: dict) -> dict:
    """Send one request on the manager's control socket and read one reply.

    :param manager: A started manager (its ``_sock`` is the daemon control end).
    :param request: The protocol request.
    :returns: The decoded reply.
    """
    sock = manager._sock
    assert sock is not None
    sock.sendall(json.dumps(request).encode("utf-8") + b"\n")
    buf = bytearray()
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        assert chunk, "zygote closed the control socket"
        buf.extend(chunk)
    return json.loads(bytes(buf).partition(b"\n")[0])


def _wait_harness_exit(manager: ZygoteManager, pid: int, timeout: float = 10.0) -> int:
    """Poll the zygote for a forked harness's exit code.

    :param manager: The started manager.
    :param pid: The forked harness pid.
    :param timeout: Max seconds to wait.
    :returns: The observed exit code.
    :raises AssertionError: If it does not exit in time.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        reply = _control_exchange(manager, {"cmd": "poll", "pid": pid})
        if reply.get("returncode") is not None:
            return reply["returncode"]
        time.sleep(0.05)
    raise AssertionError("forked harness did not exit in time")


def test_fork_harness_reports_pid_and_reaps(manager: ZygoteManager, tmp_path) -> None:
    """fork_harness forks a child, returns its pid, and the zygote reaps it.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "harness.log"),
    }
    reply = _control_exchange(
        manager,
        {"cmd": "fork_harness", "argv": ["--harness", "x", "--conversation-id", "c"], "env": env},
    )
    assert isinstance(reply.get("pid"), int)
    assert _wait_harness_exit(manager, reply["pid"]) == 0


def test_fork_harness_nonzero_exit_is_reported(manager: ZygoteManager, tmp_path) -> None:
    """A non-zero harness child exit surfaces through poll().

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "9",
        "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "harness.log"),
    }
    reply = _control_exchange(
        manager,
        {"cmd": "fork_harness", "argv": ["--harness", "x", "--conversation-id", "c"], "env": env},
    )
    assert _wait_harness_exit(manager, reply["pid"]) == 9


def test_fork_harness_argv_round_trips_to_child(manager: ZygoteManager, tmp_path) -> None:
    """The harness child runs with the argv the request carried.

    The test-seam harness child echoes its argv to its log, proving the payload
    reached ``_runner.main(argv)`` intact.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    log = tmp_path / "harness.log"
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(log),
    }
    argv = ["--harness", "claude-native", "--conversation-id", "conv-42"]
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": argv, "env": env})
    assert _wait_harness_exit(manager, reply["pid"]) == 0
    assert f"harness_argv={' '.join(argv)}" in log.read_text()


def test_forked_harness_runs_in_the_session_workspace(manager: ZygoteManager, tmp_path) -> None:
    """A harness fork chdirs to the session workspace, not the zygote's cwd.

    The zygote inherits the daemon's start cwd — possibly a since-deleted
    transient worktree — so a harness child that kept it would root every
    ``os.getcwd()`` fallback in its executors at the FIRST dispatch's
    directory. The payload env carries the session workspace; the child must
    chdir there, matching what a directly-exec'd harness inherits from its
    runner.

    :param manager: The started manager fixture (cwd = the pytest process's).
    :param tmp_path: Temp dir for the workspace and the harness child's log.
    """
    workspace = tmp_path / "session-workspace"
    workspace.mkdir()
    log = tmp_path / "harness.log"
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(log),
        "OMNIGENT_RUNNER_WORKSPACE": str(workspace),
    }
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": [], "env": env})
    assert _wait_harness_exit(manager, reply["pid"]) == 0
    assert f"harness_cwd={workspace.resolve()}\n" in log.read_text()


def test_forked_harness_survives_a_missing_workspace(manager: ZygoteManager, tmp_path) -> None:
    """A workspace that vanished between launch and fork must not kill the fork.

    The chdir is best-effort, matching direct exec (which never validates the
    workspace either): a deleted workspace leaves the child in the zygote's
    cwd rather than crashing the harness, and the failure is surfaced in the
    harness log so a wrong-cwd session is diagnosable.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    log = tmp_path / "harness.log"
    gone = tmp_path / "gone"
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(log),
        "OMNIGENT_RUNNER_WORKSPACE": str(gone),
    }
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": [], "env": env})
    assert _wait_harness_exit(manager, reply["pid"]) == 0
    text = log.read_text()
    # The child stayed alive in the zygote's cwd — never the vanished one —
    # and logged why.
    assert "harness_cwd=" in text
    assert f"harness_cwd={gone}\n" not in text
    assert "cannot chdir to workspace" in text


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param(
            'BUILD_TIME_EPOCH = 1754848860\nCOMMIT_SHA = "b703a28b"\n',
            (1754848860.0, "b703a28b"),
            id="generated",
        ),
        pytest.param(None, None, id="missing"),
        pytest.param("BUILD_TIME_EPOCH = (\n", None, id="half-written"),
        pytest.param('COMMIT_SHA = "b703a28b"\n', None, id="field-missing"),
    ],
)
def test_disk_build_stamp_reads_the_on_disk_file(tmp_path, content, expected) -> None:
    """``_disk_build_stamp`` parses the generated file; any failure reads as unknown.

    :param tmp_path: Directory standing in for the installed package dir.
    :param content: ``_build_info.py`` body, or ``None`` to leave it absent.
    :param expected: The stamp the probe must return.
    """
    if content is not None:
        (tmp_path / "_build_info.py").write_text(content)
    assert _disk_build_stamp(package_dir=tmp_path) == expected


def test_disk_build_stamp_resolves_package_dir_without_top_level_file(monkeypatch) -> None:
    """The probe finds ``_build_info.py`` even when ``omnigent.__file__`` is None.

    The zygote is spawned as ``python -m``, which puts the daemon's cwd on
    sys.path, so a daemon started from a directory that holds an ``omnigent``
    checkout binds the top-level name to a namespace package with no
    ``__file__``. Reading it raised ``TypeError`` and killed the zygote at boot
    before it served a single fork, so the probe keys off its own module path.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    probed: list[Path] = []
    monkeypatch.setattr(omnigent, "__file__", None)
    monkeypatch.setattr(
        importlib.util,
        "spec_from_file_location",
        lambda name, location: probed.append(Path(location)),
    )
    assert _disk_build_stamp() is None
    assert probed == [Path(_zygote.__file__).resolve().parents[1] / "_build_info.py"]


def test_package_source_stamps_include_lazy_modules(tmp_path) -> None:
    """The source baseline covers modules that the imported graph has not loaded."""
    package_dir = tmp_path / "omnigent"
    lazy_module = package_dir / "provider" / "lazy.py"
    lazy_module.parent.mkdir(parents=True)
    lazy_module.write_text("VALUE = 1\n")

    stamps = _package_source_stamps(package_dir)

    assert stamps is not None
    assert [stamp.path for stamp in stamps] == [lazy_module]


def test_source_stamps_ignore_metadata_only_changes(tmp_path) -> None:
    """Permission changes do not force direct spawning when source is unchanged."""
    source = tmp_path / "module.py"
    source.write_text("VALUE = 1\n")
    stamps = _source_file_stamps([source])
    assert stamps is not None

    source.chmod(source.stat().st_mode ^ 0o100)

    assert _source_files_match(stamps)


def test_source_stamp_capture_fails_closed_for_missing_file(tmp_path) -> None:
    """An unreadable baseline is represented as incomplete rather than omitted."""
    assert _source_file_stamps([tmp_path / "missing.py"]) is None


def _dispatch_fork(
    server: _ZygoteServer, conn: socket.socket, peer: socket.socket, cmd: str
) -> dict:
    """Dispatch one in-process fork request and return the reply.

    :param server: The server under test.
    :param conn: The socket end handed to the dispatcher.
    :param peer: The other end, read for the reply.
    :param cmd: ``"fork"`` (runner) or ``"fork_harness"``.
    :returns: The decoded reply.
    """
    request = {"cmd": cmd, "argv": [], "env": {}}
    server._dispatch(conn, json.dumps(request).encode("utf-8"))
    return json.loads(peer.recv(65536).decode("utf-8"))


@pytest.mark.parametrize(("cmd", "kind"), [("fork", "runner"), ("fork_harness", "harness")])
def test_fork_refused_after_in_place_upgrade(monkeypatch, cmd, kind) -> None:
    """A disk stamp differing from the boot stamp refuses the fork.

    The child resolves its lazily-imported modules from the NEW on-disk files
    against the OLD pre-imported graph. Both observed failures are this: a
    harness missing ``describe_exception`` from an in-memory
    ``omnigent.inner.executor`` that predates it, and a runner whose
    ``create_app`` cannot import ``omnigent.cli_auth`` from the swapped-out
    package directory. Refusing makes the caller fall back to a fresh
    interpreter, which runs the new code coherently.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param cmd: The fork command under test.
    :param kind: Child kind the error message must name.
    """
    daemon, daemon_peer = socket.socketpair()
    conn, peer = socket.socketpair()
    server = _ZygoteServer(
        daemon,
        graph_stamp=_GraphStamp(build=(1000.0, "oldsha"), sources=()),
    )
    monkeypatch.setattr(_zygote, "_disk_build_stamp", lambda: (2000.0, "newsha"))
    monkeypatch.setattr(os, "fork", lambda: pytest.fail(f"must not fork a mixed-version {kind}"))
    try:
        reply = _dispatch_fork(server, conn, peer, cmd)
        assert "changed on disk" in reply["error"]
        assert kind in reply["error"]
        assert server._live == set()
    finally:
        server._sel.close()
        for sock in (daemon, daemon_peer, conn, peer):
            sock.close()


@pytest.mark.parametrize("cmd", ["fork", "fork_harness"])
def test_fork_proceeds_while_disk_stamp_matches(monkeypatch, cmd) -> None:
    """An unchanged disk stamp forks exactly as before the gate existed.

    ``os.fork`` is faked to a pid so the assertion is purely about the gate
    letting the request through to the fork path.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param cmd: The fork command under test.
    """
    daemon, daemon_peer = socket.socketpair()
    conn, peer = socket.socketpair()
    server = _ZygoteServer(
        daemon,
        graph_stamp=_GraphStamp(build=(1000.0, "sha"), sources=()),
    )
    monkeypatch.setattr(_zygote, "_disk_build_stamp", lambda: (1000.0, "sha"))
    monkeypatch.setattr(os, "fork", lambda: 4242)
    try:
        reply = _dispatch_fork(server, conn, peer, cmd)
        assert reply == {"pid": 4242}
        assert 4242 in server._live
    finally:
        server._sel.close()
        for sock in (daemon, daemon_peer, conn, peer):
            sock.close()


@pytest.mark.parametrize(("cmd", "kind"), [("fork", "runner"), ("fork_harness", "harness")])
def test_fork_refused_after_source_change_with_stale_build_info(
    monkeypatch, tmp_path, cmd, kind
) -> None:
    """Changed package source refuses a fork even when build metadata is stale."""
    source = tmp_path / "service.py"
    source.write_text("old = True\n")
    graph_stamp = _GraphStamp(
        build=(1000.0, "stale-sha"),
        sources=_source_file_stamps([source]),
    )
    source.write_text("new = True\n")

    daemon, daemon_peer = socket.socketpair()
    conn, peer = socket.socketpair()
    server = _ZygoteServer(daemon, graph_stamp=graph_stamp)
    monkeypatch.setattr(_zygote, "_disk_build_stamp", lambda: (1000.0, "stale-sha"))
    monkeypatch.setattr(os, "fork", lambda: pytest.fail(f"must not fork a mixed-version {kind}"))
    try:
        reply = _dispatch_fork(server, conn, peer, cmd)
        assert "changed on disk" in reply["error"]
        assert kind in reply["error"]
        assert server._live == set()
    finally:
        server._sel.close()
        for sock in (daemon, daemon_peer, conn, peer):
            sock.close()


@pytest.mark.parametrize(("cmd", "kind"), [("fork", "runner"), ("fork_harness", "harness")])
def test_fork_refused_when_source_baseline_is_incomplete(monkeypatch, cmd, kind) -> None:
    """An incomplete initial source baseline fails closed onto direct spawning."""
    daemon, daemon_peer = socket.socketpair()
    conn, peer = socket.socketpair()
    server = _ZygoteServer(
        daemon,
        graph_stamp=_GraphStamp(build=(1000.0, "sha"), sources=None),
    )
    monkeypatch.setattr(_zygote, "_disk_build_stamp", lambda: (1000.0, "sha"))
    monkeypatch.setattr(os, "fork", lambda: pytest.fail(f"must not fork a mixed-version {kind}"))
    try:
        reply = _dispatch_fork(server, conn, peer, cmd)
        assert "changed on disk" in reply["error"]
        assert kind in reply["error"]
        assert server._live == set()
    finally:
        server._sel.close()
        for sock in (daemon, daemon_peer, conn, peer):
            sock.close()


def test_zygote_still_serves_daemon_after_harness_fork(manager: ZygoteManager, tmp_path) -> None:
    """A ping still round-trips after a harness fork — the multiplexer survives.

    Guards the selectors loop: forking a harness must not disturb the daemon
    socket registration.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "harness.log"),
    }
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": [], "env": env})
    assert _wait_harness_exit(manager, reply["pid"]) == 0
    assert _control_exchange(manager, {"cmd": "ping"}).get("pong") is True


# ── Failure paths (unhappy lifecycle) ─────────────────────────────
#
# The happy protocol is covered above. These cover the paths flagged in review:
# an unexpected zygote crash must not strand the daemon's view of a runner, and
# a dropped runner's harness exit codes must not leak in the zygote's map.


def _sleep_env(seconds: float) -> dict[str, str]:
    """A fork payload whose child stays alive for *seconds* (no early exit).

    :param seconds: How long the forked child sleeps before exiting 0.
    :returns: Minimal runner env carrying the sleep test-seam marker.
    """
    return {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_SLEEP_ENV_VAR: str(seconds),
    }


def test_poll_after_zygote_crash_reports_dead_runner(manager: ZygoteManager, tmp_path) -> None:
    """A vanished zygote surfaces a dead runner as failed, never eternal alive.

    Without this the daemon's ``_watch_runner`` loops forever on ``poll() is
    None`` and reports a gone session as alive.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir used as the forked child's workspace.
    """
    proc = manager.fork_runner(_sleep_env(30), "/dev/null", str(tmp_path))
    assert proc.poll() is None  # child is alive

    # Kill the zygote out from under the still-live runner.
    zpid = manager.pid
    assert zpid is not None
    os.kill(zpid, 9)
    os.waitpid(zpid, 0)

    # Zygote gone but runner still alive: honestly "still live".
    assert proc.poll() is None

    # Runner now dead too: its code is unrecoverable, so a dead-and-failed
    # sentinel — not None (eternal alive) and not 0 (clean exit).
    os.kill(proc.pid, 9)
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            break
        time.sleep(0.05)
    assert code == _ZYGOTE_LOST_EXIT_CODE


def test_dropped_runner_harness_exit_codes_do_not_leak(manager: ZygoteManager, tmp_path) -> None:
    """A dropped runner's harness codes are discarded, not leaked in the map.

    Forks a runner, has it request a (short-lived) harness fork, then drops the
    runner's control socket. The harness is reaped but its exit code must not
    accumulate in the zygote's ``_exit_codes`` (unbounded growth + pid-reuse
    misattribution over a long-lived daemon).

    We can't introspect the zygote subprocess's memory directly, so we assert
    the observable contract: after the runner drops and its harness exits, a
    fresh ``poll`` for that harness pid over the daemon socket reports it as
    unknown (``None``) rather than returning a retained code.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    # A runner that lives long enough to host a harness fork, then exits.
    proc = manager.fork_runner(_sleep_env(2), "/dev/null", str(tmp_path))
    runner_pid = proc.pid

    # The runner's own control socket back to the zygote is internal to the
    # forked runner; a unit test can't reach it. Instead we drive fork_harness
    # over the daemon socket (the zygote accepts it on any socket) and then
    # simulate the runner dropping by letting the runner exit and polling the
    # harness from the daemon side, asserting no stale code sticks around.
    harness_env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "harness.log"),
    }
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": [], "env": harness_env})
    harness_pid = reply["pid"]
    assert _wait_harness_exit(manager, harness_pid) == 0

    # Once reaped-and-polled, the code is popped: a second poll is None, proving
    # the map does not retain it.
    assert _control_exchange(manager, {"cmd": "poll", "pid": harness_pid})["returncode"] is None

    # Let the runner exit so the test leaves nothing live.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    assert not _proc_alive(runner_pid)


def _proc_alive(pid: int) -> bool:
    """Whether *pid* is a live process (test helper)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ── Malformed-request robustness ──────────────────────────────────
#
# The zygote is a single-threaded forkserver shared by every session, so an
# unhandled exception in its dispatch loop would tear down all runners and
# harnesses forked from it. Each bad request must answer with an error and
# leave the server serving.


def _raw_exchange(manager: ZygoteManager, raw: bytes) -> dict:
    """Send raw bytes on the control socket and read one reply.

    :param manager: A started manager (its ``_sock`` is the daemon control end).
    :param raw: Exact bytes to write, including the trailing newline.
    :returns: The decoded reply.
    """
    sock = manager._sock
    assert sock is not None
    sock.sendall(raw)
    buf = bytearray()
    while b"\n" not in buf:
        chunk = sock.recv(65536)
        assert chunk, "zygote closed the control socket"
        buf.extend(chunk)
    return json.loads(bytes(buf).partition(b"\n")[0])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(b"[]\n", "must be a JSON object", id="json-list"),
        pytest.param(b"5\n", "must be a JSON object", id="json-scalar"),
        pytest.param(b'"str"\n', "must be a JSON object", id="json-string"),
        pytest.param(b'{"cmd":"poll","pid":[]}\n', "integer pid", id="pid-list"),
        pytest.param(b'{"cmd":"poll","pid":"abc"}\n', "integer pid", id="pid-string"),
        pytest.param(b"{oops\n", "malformed request", id="undecodable"),
    ],
)
def test_malformed_request_errors_without_killing_zygote(
    manager: ZygoteManager, raw: bytes, expected: str
) -> None:
    """A bad request replies with an error and the forkserver keeps serving.

    Without the guard, ``json.loads`` returning a non-dict makes ``.get()``
    raise (and a non-int ``pid`` makes ``int()`` raise), killing the shared
    zygote and every session forked from it.

    :param manager: The started manager fixture.
    :param raw: The malformed request bytes.
    :param expected: Substring the error reply must contain.
    """
    reply = _raw_exchange(manager, raw)
    assert expected in reply["error"]
    # The decisive assertion: the server is still alive and answering.
    assert _raw_exchange(manager, b'{"cmd":"ping"}\n').get("pong") is True
    assert manager.is_running()


def test_zygote_still_forks_after_a_malformed_request(manager: ZygoteManager, tmp_path) -> None:
    """A bad request does not poison the fork path that follows it.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the child's log.
    """
    assert "error" in _raw_exchange(manager, b"[]\n")
    proc = manager.fork_runner(_fork_env(0), str(tmp_path / "runner.log"), str(tmp_path))
    assert _wait_exit(proc) == 0


def test_polled_harness_pid_is_released_from_its_owner(manager: ZygoteManager, tmp_path) -> None:
    """A successful poll drops the harness pid from the runner-ownership map.

    Left in place, the set grows unbounded and — once the OS recycles that pid
    for a new harness under a different runner — the stale owner's teardown
    would orphan the reused pid and discard the new harness's real exit code,
    hanging its legitimate owner's poll forever.

    :param manager: The started manager fixture.
    :param tmp_path: Temp dir for the harness child's log.
    """
    env = {
        "PATH": os.environ.get("PATH", ""),
        _ZYGOTE_TEST_CHILD_EXIT_ENV_VAR: "0",
        "OMNIGENT_PROCESS_LOG_FILE": str(tmp_path / "harness.log"),
    }
    reply = _control_exchange(manager, {"cmd": "fork_harness", "argv": [], "env": env})
    pid = reply["pid"]
    # The poll that returns the code must also release ownership.
    assert _wait_harness_exit(manager, pid) == 0
    # Re-polling is None (code popped) and the zygote is still healthy.
    assert _control_exchange(manager, {"cmd": "poll", "pid": pid})["returncode"] is None
    assert _control_exchange(manager, {"cmd": "ping"}).get("pong") is True


class _ChildExited(Exception):
    """Raised by the stubbed ``os._exit`` so the guard can be driven in-process."""

    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


@pytest.fixture
def child_sink(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, object]]]:
    """Attach a capturing debug-log sink to the runner logger, as a child would.

    Delivery is slowed to model a real upload in flight, so rows only arrive
    by the time the guard returns if it drained the sink before ``os._exit``.

    :param monkeypatch: Restores the process-wide sink and excepthook.
    :returns: Rows delivered by the sink.
    """
    import logging

    from omnigent import debug_logging as dl
    from omnigent.runner._entry import _install_crash_logging

    rows: list[dict[str, object]] = []

    def _slow_send(batch: list[dict[str, object]]) -> None:
        time.sleep(0.2)
        rows.extend(batch)

    monkeypatch.setattr(dl, "_active_sink", None)
    monkeypatch.setattr(sys, "excepthook", sys.__excepthook__)
    monkeypatch.setattr(_zygote.os, "_exit", _raise_child_exited)
    runner_logger = logging.getLogger("omnigent.runner._entry")
    dl.attach_debug_log_sink([runner_logger], source="runner", level=logging.INFO, send=_slow_send)
    sink = dl._active_sink
    assert sink is not None
    _install_crash_logging()
    try:
        yield rows
    finally:
        sink.close()
        for name in ("omnigent.runner._entry", dl.SSE_LOGGER_NAME, dl.AUDIT_LOGGER_NAME):
            logging.getLogger(name).removeHandler(sink)


def _raise_child_exited(code: int) -> None:
    """Stand-in for ``os._exit`` that unwinds instead of killing the test.

    :param code: Exit code the guard requested.
    :raises _ChildExited: Always.
    """
    raise _ChildExited(code)


def test_child_guard_logs_uncaught_exception_before_exit(
    child_sink: list[dict[str, object]],
) -> None:
    """An uncaught runner exception reaches the crash hook and its row ships.

    The guard previously printed the traceback itself and hard-exited, so the
    runner's excepthook never ran and no crash row reached the table.

    :param child_sink: Rows delivered by the child's debug-log sink.
    """

    def _crash() -> None:
        raise RuntimeError("boom")

    with pytest.raises(_ChildExited) as exited:
        _ZygoteServer._exit_child(_crash)

    assert exited.value.code == 1
    crash_rows = [row for row in child_sink if row.get("level") == "CRITICAL"]
    assert [row["message"] for row in crash_rows] == [
        "runner exiting: uncaught RuntimeError: boom"
    ]


@pytest.mark.parametrize(
    ("body_exit", "expected_code"),
    [(None, 0), (SystemExit(3), 3)],
    ids=["normal-return", "system-exit"],
)
def test_child_guard_drains_final_rows_before_exit(
    child_sink: list[dict[str, object]],
    body_exit: SystemExit | None,
    expected_code: int,
) -> None:
    """Rows logged just before the child exits are drained, not dropped.

    :param child_sink: Rows delivered by the child's debug-log sink.
    :param body_exit: Exception the body ends with, or ``None`` to return.
    :param expected_code: Exit code the guard must preserve.
    """
    import logging

    def _body() -> None:
        logging.getLogger("omnigent.runner._entry").info("runner exiting: idle timeout reached")
        if body_exit is not None:
            raise body_exit

    with pytest.raises(_ChildExited) as exited:
        _ZygoteServer._exit_child(_body)

    assert exited.value.code == expected_code
    assert [row["message"] for row in child_sink] == ["runner exiting: idle timeout reached"]


def test_child_guard_exits_even_if_flush_is_interrupted(
    child_sink: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted flush must not let the child return into the zygote loop.

    :param child_sink: Installs the stubbed ``os._exit``.
    :param monkeypatch: Replaces the flush with one that is interrupted.
    """

    def _interrupted_flush() -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(_zygote, "_flush_child_telemetry", _interrupted_flush)

    with pytest.raises(_ChildExited) as exited:
        _ZygoteServer._exit_child(lambda: None)

    assert exited.value.code == 0


def test_child_telemetry_flush_swallows_interrupts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The flush helper absorbs BaseException so the guard reaches os._exit.

    :param monkeypatch: Makes the sink drain raise KeyboardInterrupt.
    """
    from omnigent import debug_logging as dl

    def _interrupted_close(timeout: float = 5.0) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(dl, "close_debug_log_sink", _interrupted_close)
    _zygote._flush_child_telemetry()
