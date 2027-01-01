"""Tests for host daemon crash and exit reporting."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from omnigent.host import crash_reporting as cr
from omnigent.process_logging import LOG_TTY_FD_ENV_VAR
from tests.budgets import budget


def _events(caplog: pytest.LogCaptureFixture, name: str) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event_name", None) == name]


@pytest.fixture
def fresh_hooks(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Install the hooks against sentinel previous hooks; restore after."""
    monkeypatch.setattr(cr, "_hooks_installed", False)
    monkeypatch.setattr(cr, "_state", cr._HostExitState())
    monkeypatch.setattr(sys, "excepthook", sys.excepthook)
    monkeypatch.setattr(threading, "excepthook", threading.excepthook)
    yield


def test_report_host_exit_logs_once(fresh_hooks: None, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger=cr.__name__)
    cr.install_host_crash_hooks()
    cr.set_host_exit_context(daemon_target="local", host_id="host_1")

    assert cr.report_host_exit("fatal_connect", exit_code=78, error="HTTP 403") is True
    assert cr.report_host_exit("uncaught", exit_code=1) is False

    (record,) = _events(caplog, cr.HOST_EXITING_EVENT)
    assert record.levelno == logging.ERROR
    attrs = record.attributes  # type: ignore[attr-defined]
    assert attrs["reason"] == "fatal_connect"
    assert attrs["exit_code"] == 78
    assert attrs["error"] == "HTTP 403"
    assert attrs["host_id"] == "host_1"
    assert attrs["daemon_target"] == "local"
    assert attrs["pid"] == os.getpid()


def test_exit_events_never_carry_url_credentials(
    fresh_hooks: None, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.debug_logging import record_to_row

    caplog.set_level(logging.INFO, logger=cr.__name__)
    cr.install_host_crash_hooks()
    cr.set_host_exit_context(
        daemon_target="https://synthetic-user:synthetic-password@example.invalid/api"
    )
    cr.log_host_started()
    cr.report_host_exit("clean", exit_code=0)

    records = _events(caplog, cr.HOST_STARTED_EVENT) + _events(caplog, cr.HOST_EXITING_EVENT)
    assert len(records) == 2
    for record in records:
        assert record.attributes["daemon_target"] == "https://example.invalid/api"  # type: ignore[attr-defined]
        assert "synthetic-password" not in json.dumps(record_to_row(record, "host"))


def test_host_started_reports_how_long_the_process_took_to_start(
    fresh_hooks: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=cr.__name__)

    cr.log_host_started()

    (started,) = _events(caplog, cr.HOST_STARTED_EVENT)
    assert started.attributes["process_age_ms"] >= 0  # type: ignore[attr-defined]


_CREDENTIAL_URL = "https://synthetic-user:synthetic-password@example.invalid/login"


def _emit_fatal_error() -> None:
    cr.report_host_exit(
        "fatal_connect", exit_code=78, error=f"HTTP 401. Sign in at {_CREDENTIAL_URL}"
    )


def _emit_uncaught() -> None:
    try:
        raise RuntimeError(f"could not reach {_CREDENTIAL_URL}")
    except RuntimeError as exc:
        cr.report_host_exit(
            "uncaught", exit_code=1, exc_info=(RuntimeError, exc, exc.__traceback__)
        )


def _emit_thread_crash() -> None:
    def _crash() -> None:
        raise ValueError(f"thread lost {_CREDENTIAL_URL}")

    thread = threading.Thread(target=_crash, name="crashy")
    thread.start()
    thread.join()


def _emit_task_error() -> None:
    async def _main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(cr.host_asyncio_exception_handler)
        loop.call_exception_handler(
            {
                "message": f"task failed for {_CREDENTIAL_URL}",
                "exception": KeyError(_CREDENTIAL_URL),
            }
        )

    asyncio.run(_main())


@pytest.mark.parametrize(
    "emit",
    [_emit_fatal_error, _emit_uncaught, _emit_thread_crash, _emit_task_error],
    ids=["fatal-error-attr", "uncaught-message-and-traceback", "thread-crash", "task-error"],
)
def test_host_events_never_upload_url_credentials(
    fresh_hooks: None,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    emit: Callable[[], None],
) -> None:
    """Message, stack trace and attributes all pass the sink's redaction."""
    from omnigent.debug_logging import record_to_row

    monkeypatch.setattr(threading, "excepthook", lambda _args: None)  # quiet chained hook
    caplog.set_level(logging.INFO, logger=cr.__name__)
    cr.install_host_crash_hooks()
    emit()

    records = [r for r in caplog.records if getattr(r, "event_name", "").startswith("host_")]
    assert records
    for record in records:
        row = json.dumps(record_to_row(record, "host"))
        assert "example.invalid" in row  # the URL is still there, minus its userinfo
        assert "synthetic-password" not in row
        assert "synthetic-user" not in row


def test_excepthook_reports_uncaught_and_chains(
    fresh_hooks: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    chained: list[type[BaseException]] = []
    monkeypatch.setattr(sys, "excepthook", lambda t, e, tb: chained.append(t))
    cr.install_host_crash_hooks()

    try:
        raise RuntimeError("boom")
    except RuntimeError as exc:
        sys.excepthook(RuntimeError, exc, exc.__traceback__)

    (record,) = _events(caplog, cr.HOST_EXITING_EVENT)
    assert record.levelno == logging.CRITICAL
    assert record.attributes["reason"] == "uncaught"  # type: ignore[attr-defined]
    assert record.exc_info is not None and record.exc_info[0] is RuntimeError
    assert chained == [RuntimeError]


def test_excepthook_skips_already_reported_exit(
    fresh_hooks: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``run_host_process`` reports first; the hook must not log a duplicate."""
    monkeypatch.setattr(sys, "excepthook", lambda t, e, tb: None)
    cr.install_host_crash_hooks()
    exc = RuntimeError("boom")
    cr.report_host_exit("uncaught", exit_code=1, exc_info=(RuntimeError, exc, None))

    sys.excepthook(RuntimeError, exc, None)

    assert len(_events(caplog, cr.HOST_EXITING_EVENT)) == 1


def test_thread_crash_is_logged_and_chained(
    fresh_hooks: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    chained: list[threading.ExceptHookArgs] = []
    monkeypatch.setattr(threading, "excepthook", chained.append)
    cr.install_host_crash_hooks()

    def _crash() -> None:
        raise ValueError("thread boom")

    thread = threading.Thread(target=_crash, name="crashy")
    thread.start()
    thread.join()

    (record,) = _events(caplog, cr.HOST_THREAD_CRASHED_EVENT)
    assert record.attributes["thread"] == "crashy"  # type: ignore[attr-defined]
    assert record.exc_info is not None and record.exc_info[0] is ValueError
    assert len(chained) == 1


def test_asyncio_handler_logs_unretrieved_task_error(caplog: pytest.LogCaptureFixture) -> None:
    async def _main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(cr.host_asyncio_exception_handler)
        task = asyncio.create_task(asyncio.sleep(0), name="host-test-task")
        await task
        loop.call_exception_handler(
            {
                "message": "Task exception was never retrieved",
                "exception": KeyError("k"),
                "task": task,
            }
        )

    asyncio.run(_main())

    (record,) = _events(caplog, cr.HOST_TASK_ERROR_EVENT)
    assert record.attributes["task"] == "host-test-task"  # type: ignore[attr-defined]
    assert record.exc_info is not None and record.exc_info[0] is KeyError


_CHILD_PRELUDE = """
import json, logging, sys, time
from omnigent import debug_logging as dl
from omnigent.host import crash_reporting as cr

out = sys.argv[1]

def send(batch):
    with open(out, "a") as f:
        for row in batch:
            f.write(json.dumps(row) + "\\n")

root = logging.getLogger()
root.setLevel(logging.INFO)
dl.attach_debug_log_sink([root], source="host", level=logging.INFO, send=send)
cr.install_host_crash_hooks()
"""


def _run_child(
    body: str, rows_path: Path, *, capture_stderr: bool = False
) -> subprocess.Popen[str]:
    script = _CHILD_PRELUDE + textwrap.dedent(body)
    return subprocess.Popen(
        [sys.executable, "-c", script, str(rows_path)],
        stdout=subprocess.PIPE,
        # Capture stderr only when the caller reads it, so an unread pipe cannot fill.
        stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
        text=True,
    )


def _exit_rows(rows_path: Path) -> list[dict[str, object]]:
    if not rows_path.exists():
        return []
    rows = [json.loads(line) for line in rows_path.read_text().splitlines()]
    return [r for r in rows if r["event_name"] == cr.HOST_EXITING_EVENT]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_stop_signal_reaches_sink_then_dies_by_signal(tmp_path: Path, signum: int) -> None:
    rows_path = tmp_path / "rows.jsonl"
    marker = tmp_path / "hangup"
    stopped = tmp_path / "stopped"
    proc = _run_child(
        f"""
        cr.set_hangup_callback(lambda: open({str(marker)!r}, "w").close())
        cr.set_signal_exit_callback(lambda: open({str(stopped)!r}, "w").close())
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signum)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    # Supervisors still see a signal death, exactly as before the handler.
    assert proc.returncode == -signum
    # A terminal hangup lets runners finish their turns first; a stop does not.
    assert marker.exists() is (signum == signal.SIGHUP)
    # Either signal stops what the host owns, such as its Chrome.
    assert stopped.exists()
    (row,) = _exit_rows(rows_path)
    attrs = row["attributes"]
    assert isinstance(attrs, dict)
    assert attrs["reason"] == "signal"
    assert attrs["signal"] == signal.Signals(signum).name
    assert attrs["exit_code"] == str(128 + signum)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stop_signal_exit_row_reaches_the_terminal_mirror(tmp_path: Path) -> None:
    """The terminal mirror writes from a thread, so the signal exit waits for it briefly."""
    read_fd, write_fd = os.pipe()
    script = _CHILD_PRELUDE + textwrap.dedent(
        """
        from omnigent.process_logging import nonblocking_terminal_stdio, terminal_stream_handler
        nonblocking_terminal_stdio()  # as the host does, so the mirror writes from a thread
        mirror = terminal_stream_handler()
        mirror.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(mirror)
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """
    )
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path / "rows.jsonl")],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            env={**os.environ, LOG_TTY_FD_ENV_VAR: str(write_fd)},
            pass_fds=(write_fd,),
        )
    finally:
        os.close(write_fd)
    with os.fdopen(read_fd, encoding="utf-8") as mirror_output:
        try:
            assert proc.stdout is not None
            assert proc.stdout.readline().strip() == "ready"
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=10)
        finally:
            if proc.poll() is None:
                proc.kill()
        mirrored = mirror_output.read()

    assert proc.returncode == -signal.SIGTERM
    assert "host exiting (signal)" in mirrored


def test_uncaught_crash_reaches_sink(tmp_path: Path) -> None:
    rows_path = tmp_path / "rows.jsonl"
    proc = _run_child('raise RuntimeError("daemon exploded")\n', rows_path, capture_stderr=True)
    _, stderr = proc.communicate(timeout=30)

    assert proc.returncode == 1
    # The chained default hook still prints the traceback to the log file.
    assert "daemon exploded" in stderr
    (row,) = _exit_rows(rows_path)
    assert row["level"] == "CRITICAL"
    attrs = row["attributes"]
    assert isinstance(attrs, dict)
    assert attrs["reason"] == "uncaught"
    assert attrs["exception_type"] == "RuntimeError"
    assert "daemon exploded" in str(row["stack_trace"])


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_wedged_flush_still_dies_by_signal_after_the_deadline(tmp_path: Path) -> None:
    """The hard-deadline fallback re-raises the signal instead of a plain exit."""
    rows_path = tmp_path / "rows.jsonl"
    proc = _run_child(
        """
        import threading

        class _WedgedFlush(logging.Handler):
            def emit(self, record):
                pass

            def flush(self):
                threading.Event().wait()  # never returns

        root.addHandler(_WedgedFlush())
        cr._SIGNAL_EXIT_DEADLINE_S = 0.5
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
        elapsed = time.monotonic() - started
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == -signal.SIGTERM
    assert elapsed < 3.0
    # The exit row was drained before the wedged flush.
    (row,) = _exit_rows(rows_path)
    assert isinstance(row["attributes"], dict)
    assert row["attributes"]["reason"] == "signal"


_STARTUP_CHILD = """
import faulthandler
import functools, json, signal, sys, threading, time
from pathlib import Path
import omnigent.git_credential_github as git_credential_github
import omnigent.host.connect as connect
import omnigent.host.crash_reporting as cr
import omnigent.process_logging as process_logging

rows_path = sys.argv[1]
stacks_file = open(sys.argv[3], "w")
trace_file = open(sys.argv[4], "ab", buffering=0)
faulthandler.register(signal.SIGUSR2, file=stacks_file, all_threads=True)
# An inherited SIG_IGN would make the host skip its stop-signal handler.
signal.signal(signal.SIGTERM, signal.SIG_DFL)

# Temporary diagnostic to remove with the startup signal fix.
def trace(event):
    try:
        line = (
            f"{time.time():.6f} {threading.current_thread().name} "
            f"_signal_exit_started={cr._signal_exit_started.is_set()} {event}\\n"
        )
        trace_file.write(line.encode())
    except Exception:
        pass

def snapshot(when):
    threads = [
        dict(name=thread.name, ident=thread.ident, native_id=thread.native_id,
             daemon=thread.daemon, alive=thread.is_alive())
        for thread in threading.enumerate()
    ]
    handler = signal.getsignal(signal.SIGTERM)
    module = getattr(handler, "__module__", "?")
    name = getattr(handler, "__qualname__", handler)
    trace(f"{when} SIGTERM={module}.{name} wrapped={handler is stop_wrapper} threads={threads}")

def traced(original):
    @functools.wraps(original)
    def wrapper(signum, *args):
        trace(f"enter {original.__name__} signum={signum}")
        try:
            return original(signum, *args)
        finally:
            trace(f"exit {original.__name__} signum={signum}")
    return wrapper

real_install = cr.install_host_signal_handlers

def install_and_snapshot():
    restore = real_install()
    snapshot("after install")
    return restore

cr.install_host_signal_handlers = install_and_snapshot
stop_wrapper = traced(cr._on_stop_signal)
cr._on_stop_signal = stop_wrapper
cr._exit_on_signal = traced(cr._exit_on_signal)
# The exit worker normally re-raises the signal without returning.
cr._die_by_signal = traced(cr._die_by_signal)

def send(batch):
    with open(rows_path, "a") as f:
        for row in batch:
            f.write(json.dumps(row) + "\\n")

connect.configure_process_logging = functools.partial(
    process_logging.configure_process_logging, debug_log_send=send
)

def stuck_startup(*_args, **_kwargs):
    snapshot("before SIGTERM")
    print("ready", flush=True)
    while True:
        time.sleep(0.05)

git_credential_github.begin_host_github_setup = stuck_startup
connect.run_host_process(
    server_url="https://app.example.databricks.com", config_path=Path(sys.argv[2])
)
"""


def _startup_timeout_diagnostics(proc: subprocess.Popen[str], stacks_path: Path) -> str:
    """Capture the stuck child's signal state and stacks before reaping it."""
    process_path = Path(f"/proc/{proc.pid}")
    details = []
    try:
        status = (process_path / "status").read_text()
        details.extend(
            line
            for line in status.splitlines()
            if line.startswith(("State:", "SigBlk:", "SigPnd:", "ShdPnd:", "SigIgn:", "SigCgt:"))
        )
    except OSError as exc:
        details.append(f"Child status unavailable: {exc}")
    proc.send_signal(signal.SIGUSR2)
    dump_deadline = time.monotonic() + 1.0
    for path in sorted((process_path / "task").glob("*/wchan")):
        try:
            details.append(f"Thread {path.parent.name}: {path.read_text().strip()}")
        except OSError as exc:
            details.append(f"Thread {path.parent.name} wait channel unavailable: {exc}")
    previous_size = 0
    while time.monotonic() < dump_deadline:
        size = stacks_path.stat().st_size
        if size > 0 and size == previous_size:
            break
        previous_size = size
        time.sleep(min(0.05, max(0.0, dump_deadline - time.monotonic())))
    else:
        details.append("Child stack dump did not stabilize within 1 second.")
    if proc.poll() is None:
        proc.kill()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        details.append("Diagnostic could not reap the child within 5 seconds after SIGKILL.")
    try:
        with stacks_path.open("rb") as stacks_file:
            stack_bytes = stacks_file.read(64 * 1024)
            total_bytes = os.fstat(stacks_file.fileno()).st_size
        stacks = stack_bytes.decode("utf-8", errors="replace") or "No stack dump received."
        if total_bytes > len(stack_bytes):
            stacks += f"\n[truncated, {total_bytes} bytes total]"
        details.append("Child stacks:\n" + stacks)
    except OSError as exc:
        details.append(f"Child stack dump unavailable: {exc}")
    return "\n".join(details)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stop_signal_during_startup_is_reported(tmp_path: Path) -> None:
    """A stop signal before the host loop starts still reports and drains."""
    rows_path = tmp_path / "rows.jsonl"
    stacks_path = tmp_path / "child-stacks.txt"
    trace_path = tmp_path / "child-signals.txt"
    proc = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _STARTUP_CHILD,
            str(rows_path),
            str(tmp_path / "config.yaml"),
            str(stacks_path),
            str(trace_path),
        ],
        stdout=subprocess.PIPE,
        # The test never reads stderr, so discard it before a full pipe can block the child.
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        while line and line.strip() != "ready":  # skip run_host_process's banner lines
            line = proc.stdout.readline()
        assert line.strip() == "ready"
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=budget(10))
        except subprocess.TimeoutExpired as exc:
            try:
                exc.add_note(_startup_timeout_diagnostics(proc, stacks_path))
            except OSError as diagnostic_error:
                exc.add_note(f"Child diagnostics unavailable: {diagnostic_error}")
            try:
                exc.add_note("Child signal trace:\n" + trace_path.read_text(errors="replace"))
            except OSError as trace_error:
                exc.add_note(f"Child signal trace unavailable: {trace_error}")
            raise
    finally:
        pending_error = sys.exception()
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            if pending_error is None:
                raise
            pending_error.add_note(
                "Cleanup could not reap the child within 5 seconds after SIGKILL."
            )

    assert proc.returncode == -signal.SIGTERM
    (row,) = _exit_rows(rows_path)
    assert isinstance(row["attributes"], dict)
    assert row["attributes"]["reason"] == "signal"


_RACING_CHILD = """
import functools, json, os, signal, sys, time
from pathlib import Path
from omnigent import debug_logging
from omnigent.host import crash_reporting
import omnigent.host.connect as connect
import omnigent.process_logging as process_logging

rows_path, signum, when, config_path = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]

def send(batch):
    with open(rows_path, "a") as f:
        for row in batch:
            f.write(json.dumps(row) + "\\n")

connect.configure_process_logging = functools.partial(
    process_logging.configure_process_logging, debug_log_send=send
)

def kill_self():
    os.kill(os.getpid(), signum)  # e.g. `host stop` while the host is already exiting
    time.sleep(0.5)  # let a default action land before continuing

def serve(*_args, **_kwargs):
    if when.startswith("in-body"):
        kill_self()
    return False

connect._serve_host_until_exit = serve

def previous_handler(*_args):
    pass  # e.g. a launcher's own handler; it must not swallow the re-raise

if when.endswith("with-previous-handler"):
    signal.signal(signum, previous_handler)

if when.startswith("mid-restore"):
    real_install = crash_reporting.install_host_signal_handlers

    def install_then_race_the_restore():
        restore = real_install()
        real_signal = signal.signal

        def signal_racing_restore(sig, handler):
            if handler is not previous_handler:  # only _restore() putting it back
                return real_signal(sig, handler)
            signal.signal = real_signal
            os.kill(os.getpid(), sig)  # lands mid-restore, after its guard
            time.sleep(0.05)  # our still-installed handler takes ownership
            result = real_signal(sig, handler)  # overwrites its SIG_DFL...
            time.sleep(0.3)  # ...and the fast exit worker re-raises right here
            return result

        signal.signal = signal_racing_restore
        return restore

    crash_reporting.install_host_signal_handlers = install_then_race_the_restore
    real_drain = crash_reporting.drain_debug_sink

    def drain_into_the_window():
        import threading

        if threading.current_thread().name == "host-signal-exit":
            time.sleep(0.15)  # re-raise lands after the overwrite, before the re-arm
        real_drain()

    crash_reporting.drain_debug_sink = drain_into_the_window

if when == "in-body-no-thread":
    import threading

    real_start = threading.Thread.start

    def start_unless_exit_thread(self):
        if self.name == "host-signal-exit":
            raise RuntimeError("can't start new thread")
        real_start(self)

    threading.Thread.start = start_unless_exit_thread

if when.startswith("during-drain"):
    real_close = debug_logging.close_debug_log_sink

    def close_with_signal(timeout=5.0):
        crash_reporting.close_debug_log_sink = real_close  # signal the first drain only
        os.kill(os.getpid(), signum)
        real_close(timeout=timeout)

    crash_reporting.close_debug_log_sink = close_with_signal

if when == "after-restore":
    real_install = crash_reporting.install_host_signal_handlers

    def install_then_signal_after_restore():
        restore = real_install()

        def restore_then_signal():
            restore()
            kill_self()

        return restore_then_signal

    crash_reporting.install_host_signal_handlers = install_then_signal_after_restore

connect.run_host_process(
    server_url="https://app.example.databricks.com", config_path=Path(config_path)
)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize(
    ("when", "reason"),
    [
        # The signal path owns an exit it reaches first.
        ("in-body", "signal"),
        # The exit was already reported; the signal waits for its drain.
        ("during-drain", "clean"),
        # ...and restoring a previous handler must not swallow the re-raise.
        ("during-drain-with-previous-handler", "clean"),
        # A signal landing inside the restore loop still owns the exit.
        ("mid-restore-with-previous-handler", "clean"),
        # Handlers are back to default, but the row was drained first.
        ("after-restore", "clean"),
    ],
)
def test_stop_signal_racing_a_normal_return_still_owns_the_exit(
    tmp_path: Path, signum: int, when: str, reason: str
) -> None:
    """Exactly one exit row is delivered, and the process dies by the signal."""
    rows_path = tmp_path / "rows.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _RACING_CHILD,
            str(rows_path),
            str(int(signum)),
            when,
            str(tmp_path / "config.yaml"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == -signum, proc.stderr
    (row,) = _exit_rows(rows_path)
    assert isinstance(row["attributes"], dict)
    assert row["attributes"]["reason"] == reason


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_inherited_ignored_sighup_stays_ignored(tmp_path: Path) -> None:
    """A host started under nohup keeps ignoring SIGHUP; SIGTERM still works."""
    rows_path = tmp_path / "rows.jsonl"
    proc = _run_child(
        """
        import signal
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # as inherited from nohup
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGHUP)
        time.sleep(1.0)
        assert proc.poll() is None, "SIGHUP killed a host that inherited SIG_IGN"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == -signal.SIGTERM
    (row,) = _exit_rows(rows_path)
    assert isinstance(row["attributes"], dict)
    assert row["attributes"]["signal"] == "SIGTERM"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stop_signal_still_kills_when_the_exit_thread_cannot_start(tmp_path: Path) -> None:
    """Thread exhaustion skips the report but keeps signal death and doesn't hang."""
    rows_path = tmp_path / "rows.jsonl"
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _RACING_CHILD,
            str(rows_path),
            str(int(signal.SIGTERM)),
            "in-body-no-thread",
            str(tmp_path / "config.yaml"),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert proc.returncode == -signal.SIGTERM, proc.stderr
    assert "cannot join thread" not in proc.stderr


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_stop_signal_still_kills_when_the_watchdog_cannot_start(tmp_path: Path) -> None:
    """Without a watchdog there's no deadline: die by the signal right away."""
    rows_path = tmp_path / "rows.jsonl"
    proc = _run_child(
        """
        import threading

        def _refuse(self):
            raise RuntimeError("can't start new thread")

        threading.Timer.start = _refuse  # the exit thread itself still starts
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == -signal.SIGTERM


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_hangup_callback_runs_when_the_exit_thread_cannot_start(tmp_path: Path) -> None:
    """Thread exhaustion still lets a hangup finish in-flight work before dying."""
    rows_path = tmp_path / "rows.jsonl"
    marker = tmp_path / "hangup"
    proc = _run_child(
        f"""
        import threading

        real_start = threading.Thread.start

        def start_unless_exit_thread(self):
            if self.name == "host-signal-exit":
                raise RuntimeError("can't start new thread")
            real_start(self)

        threading.Thread.start = start_unless_exit_thread
        cr.set_hangup_callback(lambda: open({str(marker)!r}, "w").close())
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGHUP)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == -signal.SIGHUP
    assert marker.exists(), "hangup callback did not run on the thread-exhaustion path"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_hangup_callback_runs_when_the_watchdog_cannot_start(tmp_path: Path) -> None:
    """Without a watchdog, a hangup still finishes in-flight work before dying."""
    rows_path = tmp_path / "rows.jsonl"
    marker = tmp_path / "hangup"
    proc = _run_child(
        f"""
        import threading

        def _refuse(self):
            raise RuntimeError("can't start new thread")

        threading.Timer.start = _refuse  # the exit thread itself still starts
        cr.set_hangup_callback(lambda: open({str(marker)!r}, "w").close())
        cr.install_host_signal_handlers()
        print("ready", flush=True)
        while True:
            time.sleep(0.05)
        """,
        rows_path,
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "ready"
        proc.send_signal(signal.SIGHUP)
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()

    assert proc.returncode == -signal.SIGHUP
    assert marker.exists(), "hangup callback did not run on the no-watchdog path"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_failing_hangup_callback_does_not_block_the_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> None:
        raise RuntimeError("callback failed")

    logged: list[str] = []
    monkeypatch.setattr(cr, "_hangup_callback", explode)
    monkeypatch.setattr(cr._logger, "debug", lambda *a, **k: logged.append("debug"))

    cr._run_hangup_callback(signal.SIGHUP)  # must not raise
    assert logged == ["debug"], "a failing callback is logged on the thread exit path"

    # Called from a signal handler, the failure must stay silent: logging there
    # could deadlock on a lock the interrupted main thread already holds.
    logged.clear()
    cr._run_hangup_callback(signal.SIGHUP, log_failures=False)  # must not raise
    assert logged == []
