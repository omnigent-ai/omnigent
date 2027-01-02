"""Tests for the cross-platform process/platform primitives and Windows backend.

Covers omnigent._platform, omnigent.inner._proc, the harness IPC endpoint
abstraction, and the windows_jobobject sandbox backend. The platform-specific
assertions are gated with ``posix_only`` / ``windows_only`` markers so the
file runs on both Linux CI and a Windows box.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import psutil
import pytest

from omnigent import _platform
from omnigent.inner import _proc


def _spin_cmd() -> list[str]:
    """A short-lived child process that does nothing but sleep."""
    if os.name == "nt":
        return ["cmd", "/c", "ping -n 30 127.0.0.1 >NUL"]
    return ["sleep", "30"]


# --------------------------------------------------------------------------
# _platform
# --------------------------------------------------------------------------


def test_platform_flags_are_mutually_consistent() -> None:
    assert (os.name == "nt") == _platform.IS_WINDOWS
    assert (os.name == "posix") == _platform.IS_POSIX
    # Exactly one OS family is true.
    assert _platform.IS_WINDOWS != _platform.IS_POSIX


def test_default_shell_argv_runs_an_echo() -> None:
    argv = _platform.default_shell_argv("echo omnigent-shell-ok")
    out = subprocess.run(argv, capture_output=True, text=True, check=True)
    assert "omnigent-shell-ok" in out.stdout


@pytest.mark.posix_only
def test_default_interactive_shell_honors_known_shell_on_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``$SHELL`` naming a known shell that resolves on PATH is kept.

    Returns the basename (not the ``$SHELL`` path) so it stays resolvable
    when the terminal launches under a runner on a different host.
    """
    # An explicit SHELL takes precedence even if account lookup is unavailable.
    monkeypatch.setattr("pwd.getpwuid", lambda uid: pytest.fail("unexpected account lookup"))
    monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
    for shell_path, expected in (
        ("/bin/zsh", "zsh"),
        ("/usr/local/bin/fish", "fish"),
        ("/bin/bash", "bash"),
    ):
        monkeypatch.setenv("SHELL", shell_path)
        assert _platform.default_interactive_shell() == expected


@pytest.mark.posix_only
@pytest.mark.parametrize("shell", ["", "nologin", "zsh"])
def test_default_interactive_shell_falls_back_to_bash(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shell: str
) -> None:
    """Neither source can select an empty, unsupported or non-executable shell."""
    candidate = tmp_path / shell
    if shell:
        candidate.touch(mode=0o755 if shell == "nologin" else 0o644)
    login_shell = str(candidate) if shell else ""
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(_platform, "_INTERACTIVE_SHELL_DIRS", ())
    monkeypatch.setattr("pwd.getpwuid", lambda uid: Mock(pw_shell=login_shell))
    monkeypatch.delenv("SHELL", raising=False)
    assert _platform.default_interactive_shell() == "bash"

    monkeypatch.setenv("SHELL", login_shell)
    assert _platform.default_interactive_shell() == "bash"


def test_normalize_interactive_shells_filters_and_deduplicates() -> None:
    """Host and server accept only supported shell basenames."""
    assert _platform.normalize_interactive_shells(["zsh", "bash", "zsh", "not-a-shell", 42]) == [
        "zsh",
        "bash",
    ]
    assert _platform.normalize_interactive_shells("bash") == []


@pytest.mark.posix_only
def test_default_interactive_shell_trusts_shell_absolute_path_off_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A known ``$SHELL`` whose absolute path is executable is honored even
    when it does not resolve on a stripped ``PATH``.

    Reproduces the frozen-PATH host daemon (GUI/launchd launch): ``$SHELL`` is
    ``/bin/zsh`` but ``PATH`` omits ``/bin``, so a bare ``shutil.which("zsh")``
    misses it. The login shell must still be honored.
    """
    zsh = tmp_path / "zsh"
    zsh.write_text("#!/bin/sh\n")
    zsh.chmod(0o755)
    # Nothing resolves on PATH or in the standard shell dirs.
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr(_platform, "_INTERACTIVE_SHELL_DIRS", ())
    monkeypatch.setenv("SHELL", str(zsh))
    assert _platform.default_interactive_shell() == "zsh"
    assert _platform._resolve_interactive_shell("zsh") == str(zsh)


@pytest.mark.posix_only
def test_resolve_interactive_shell_uses_matching_absolute_login_shell(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An account's Nix-style login shell remains executable with SHELL unset."""
    fish = tmp_path / "profiles" / "default" / "bin" / "fish"
    fish.parent.mkdir(parents=True)
    fish.write_text("#!/bin/sh\n")
    fish.chmod(0o755)
    monkeypatch.delenv("SHELL", raising=False)
    monkeypatch.setattr("pwd.getpwuid", lambda uid: Mock(pw_shell=str(fish)))
    monkeypatch.setattr("shutil.which", lambda _name: None)
    monkeypatch.setattr(_platform, "_INTERACTIVE_SHELL_DIRS", ())

    assert _platform.default_interactive_shell() == "fish"
    assert _platform._resolve_interactive_shell("fish") == str(fish)


@pytest.mark.parametrize("name", ["/bin/bash", "../bash", "unknown"])
def test_resolve_interactive_shell_rejects_paths_and_unknown_names(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolver accepts allowlisted basenames only."""
    monkeypatch.setattr("shutil.which", lambda value: pytest.fail(f"resolved {value}"))
    assert _platform._resolve_interactive_shell(name) is None


def _set_installed_shells(monkeypatch: pytest.MonkeyPatch, installed: set[str]) -> None:
    """Keep the machine's real shell installations out of inventory tests."""
    monkeypatch.setattr(_platform, "_INTERACTIVE_SHELL_DIRS", ())
    monkeypatch.setattr(
        "shutil.which", lambda name: f"/usr/bin/{name}" if name in installed else None
    )


@pytest.mark.posix_only
@pytest.mark.parametrize(
    ("shell", "expected"),
    [("zsh", ["zsh", "bash", "fish"]), ("bash", ["bash", "zsh"])],
    ids=["zsh-first", "fish-absent"],
)
def test_installed_interactive_shells_lists_default_first_then_alternatives(
    monkeypatch: pytest.MonkeyPatch, shell: str, expected: list[str]
) -> None:
    """The default leads, followed only by installed alternatives, without duplicates."""
    _set_installed_shells(monkeypatch, set(expected))
    monkeypatch.setenv("SHELL", shell)
    assert _platform.installed_interactive_shells() == expected


@pytest.mark.posix_only
@pytest.mark.parametrize("shell", [None, "", "  "], ids=["unset", "empty", "whitespace"])
def test_installed_interactive_shells_use_account_when_shell_is_blank(
    monkeypatch: pytest.MonkeyPatch, shell: str | None
) -> None:
    """A service started without SHELL offers the account's login shell first."""
    if shell is None:
        monkeypatch.delenv("SHELL", raising=False)
    else:
        monkeypatch.setenv("SHELL", shell)
    getpwuid = Mock()
    getpwuid.return_value.pw_shell = "/bin/zsh"
    monkeypatch.setattr("pwd.getpwuid", getpwuid)
    _set_installed_shells(monkeypatch, {"bash", "zsh"})

    assert _platform.installed_interactive_shells() == ["zsh", "bash"]
    getpwuid.assert_called_once_with(os.getuid())


@pytest.mark.posix_only
def test_installed_interactive_shells_offers_shells_off_stripped_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shells in a standard dir are offered even when ``PATH`` omits it.

    Regression for the frozen-PATH host daemon: with ``SHELL=/bin/zsh`` but a
    ``PATH`` missing ``/bin``, ``shutil.which`` finds nothing, yet the standard
    shell dirs still resolve zsh/bash — so the picker must offer both instead of
    collapsing to a lone (phantom) ``bash``.
    """
    monkeypatch.setattr("shutil.which", lambda name: None)  # nothing on PATH

    # Both live in /bin, off the stripped PATH.
    def in_bin(path: str) -> bool:
        return os.path.basename(path) in {"zsh", "bash"} and path.startswith("/bin/")

    monkeypatch.setattr("os.path.isfile", in_bin)
    monkeypatch.setattr("os.access", lambda p, mode: True)
    monkeypatch.setenv("SHELL", "/bin/zsh")
    assert _platform.installed_interactive_shells() == ["zsh", "bash"]


@pytest.mark.posix_only
@pytest.mark.parametrize("error", [KeyError, OSError])
def test_installed_interactive_shells_always_nonempty(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    """A missing account or failed lookup still leaves a usable fallback."""
    monkeypatch.setattr("pwd.getpwuid", Mock(side_effect=error))
    _set_installed_shells(monkeypatch, set())
    monkeypatch.delenv("SHELL", raising=False)
    assert _platform.installed_interactive_shells() == ["bash"]


def test_stable_user_id_is_stable_and_path_safe() -> None:
    uid = _platform.stable_user_id()
    assert uid == _platform.stable_user_id()
    assert uid and not set(uid) & set("/\\: ")


@pytest.mark.windows_only
def test_resolve_repo_symlink_dereferences_git_stub(tmp_path: Path) -> None:
    # Real target the Git symlink points at.
    target = tmp_path / "examples" / "polly"
    target.mkdir(parents=True)
    (target / "config.yaml").write_text("name: polly\n", encoding="utf-8")
    # Stub file Git leaves on a no-symlink Windows checkout: content is the
    # relative link target, no trailing newline.
    stub = tmp_path / "resources" / "polly"
    stub.parent.mkdir(parents=True)
    stub.write_text("../examples/polly", encoding="utf-8")

    resolved = _platform.resolve_repo_symlink(stub)
    assert resolved == target.resolve()


@pytest.mark.windows_only
def test_resolve_repo_symlink_leaves_real_specs_untouched(tmp_path: Path) -> None:
    # A genuine single-file YAML spec must not be mistaken for a symlink stub.
    spec = tmp_path / "agent.yaml"
    spec.write_text("name: hello\nharness: claude-sdk\n", encoding="utf-8")
    assert _platform.resolve_repo_symlink(spec) == spec
    # A real directory is returned unchanged.
    d = tmp_path / "bundle"
    d.mkdir()
    assert _platform.resolve_repo_symlink(d) == d


# --------------------------------------------------------------------------
# _proc
# --------------------------------------------------------------------------


def test_spawn_kwargs_shape_matches_platform() -> None:
    kw = _proc.spawn_kwargs()
    if os.name == "nt":
        assert kw == {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    else:
        assert kw == {"start_new_session": True}


def test_process_alive_is_a_nondestructive_probe() -> None:
    proc = subprocess.Popen(_spin_cmd(), **_proc.spawn_kwargs())
    # Bind to the live PID so psutil pins its creation time; a recycled PID
    # after teardown can't masquerade as the reaped child, so the final
    # liveness check is free of the process_alive(pid) TOCTOU race.
    handle = psutil.Process(proc.pid)
    try:
        assert _proc.process_alive(proc.pid) is True
        # Probing repeatedly must NOT kill the process (the os.kill(pid, 0)
        # bug on Windows would terminate it here).
        for _ in range(3):
            assert _proc.process_alive(proc.pid) is True
    finally:
        _proc.kill_tree(proc)
        proc.wait(timeout=5)
    # A reaped PID raises NoSuchProcess, which also means it isn't running.
    with contextlib.suppress(psutil.NoSuchProcess):
        assert not handle.is_running() or handle.status() == psutil.STATUS_ZOMBIE


def test_process_alive_false_for_bogus_pid() -> None:
    assert _proc.process_alive(2_000_000_000) is False
    assert _proc.process_alive(-1) is False


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (psutil.STATUS_RUNNING, True),
        (psutil.STATUS_SLEEPING, True),
        (psutil.STATUS_STOPPED, True),
        (psutil.STATUS_ZOMBIE, False),
        (psutil.STATUS_DEAD, False),
    ],
)
def test_process_alive_checks_exit_status(
    monkeypatch: pytest.MonkeyPatch, status: str, expected: bool
) -> None:
    process = Mock()
    process.status.return_value = status
    monkeypatch.setattr(_proc.psutil, "Process", lambda pid: process)

    assert _proc.process_alive(1234) is expected


@pytest.mark.parametrize("status", [psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD])
def test_process_alive_false_for_exited_process(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    monkeypatch.setattr(psutil.Process, "status", lambda self: status)
    assert _proc.process_alive(os.getpid()) is False


@pytest.mark.posix_only
@pytest.mark.parametrize("exit_code", [0, 7])
def test_pipe_supervisor_preserves_command_io_and_status(tmp_path: Path, exit_code: int) -> None:
    """Both output pipes can exceed capacity without deadlocking the supervisor."""
    script = (
        "import os, sys; "
        "data = sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(data + b'o' * 200000); "
        "sys.stderr.buffer.write(b'e' * 200000); "
        "print(os.getcwd(), sys.argv[1], os.environ['PROBE_TEST_VALUE'], flush=True); "
        "sys.exit(int(sys.argv[2]))"
    )
    literal_arg = "spaces; $literal `argument`"
    result = subprocess.run(
        _proc.pipe_supervised_command(sys.executable, "-c", script, literal_arg, str(exit_code)),
        input=b"probe input\n",
        capture_output=True,
        cwd=tmp_path,
        env={**os.environ, "PROBE_TEST_VALUE": "inherited"},
        timeout=5,
        check=False,
        **_proc.spawn_kwargs(),
    )
    assert result.returncode == exit_code
    assert result.stdout == (
        b"probe input\n" + b"o" * 200000 + f"{tmp_path} {literal_arg} inherited\n".encode()
    )
    assert result.stderr == b"e" * 200000


@pytest.mark.posix_only
def test_pipe_supervisor_reports_missing_command(tmp_path: Path) -> None:
    missing = str(tmp_path / "missing-command")
    result = subprocess.run(
        _proc.pipe_supervised_command(missing), capture_output=True, timeout=5, check=False
    )
    assert result.returncode == 127
    assert missing.encode() in result.stderr


def test_pipe_supervisor_keeps_windows_direct_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_proc, "IS_POSIX", False)
    assert _proc.pipe_supervised_command("claude", "-p", "/model") == ("claude", "-p", "/model")


def test_process_create_time_is_stable_for_a_live_process() -> None:
    proc = subprocess.Popen(_spin_cmd(), **_proc.spawn_kwargs())
    try:
        identity = _proc.process_create_time(proc.pid)
        assert identity is not None and identity > 0
        assert _proc.process_create_time(proc.pid) == identity
    finally:
        _proc.kill_tree(proc)
        proc.wait(timeout=5)


def _machine_wide_scan(*_args: object, **_kwargs: object) -> list[psutil.Process]:
    raise AssertionError("listed children by scanning every process on the machine")


@pytest.mark.skipif(
    not os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children"),
    reason="needs Linux per-thread children lists",
)
def test_direct_child_pids_reads_only_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Children spawned from the main and a worker thread are listed without a machine scan."""
    import threading

    procs = [subprocess.Popen(_spin_cmd())]
    worker = threading.Thread(target=lambda: procs.append(subprocess.Popen(["true"])))
    worker.start()
    worker.join()
    procs[1].wait(timeout=5)  # an exited, reaped child must drop out
    zombie = subprocess.Popen(["true"])
    deadline = time.monotonic() + 5
    while psutil.Process(zombie.pid).status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline, "child never exited"
        time.sleep(0.01)
    monkeypatch.setattr(psutil.Process, "children", _machine_wide_scan)
    try:
        child_pids = _proc.direct_child_pids()
        assert procs[0].pid in child_pids
        assert zombie.pid in child_pids
        assert procs[1].pid not in child_pids
    finally:
        procs[0].kill()
        procs[0].wait(timeout=5)
        zombie.wait(timeout=5)


@pytest.mark.posix_only
@pytest.mark.parametrize("unreadable", ["no_children_lists", "read_error"])
def test_direct_child_pids_falls_back_to_psutil(
    monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    if unreadable == "no_children_lists":
        monkeypatch.setattr(_proc, "_proc_children_root", lambda: None)
    else:
        monkeypatch.setattr(_proc, "_proc_children_root", lambda: "/proc")
        monkeypatch.setattr(_proc, "_proc_child_pids", lambda _procfs, _pid: None)
    proc = subprocess.Popen(_spin_cmd())
    try:
        assert proc.pid in _proc.direct_child_pids()
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_process_create_time_is_none_for_a_bogus_pid() -> None:
    assert _proc.process_create_time(2_000_000_000) is None


def test_process_create_time_swallows_access_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    def _deny(pid: int) -> psutil.Process:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(_proc.psutil, "Process", _deny)
    assert _proc.process_create_time(1234) is None


def test_killpg_refuses_the_broadcast_group(monkeypatch: pytest.MonkeyPatch) -> None:
    """A target pgid of 1 must never be signalled.

    ``killpg(1, sig)`` is ``kill(-1, sig)`` -- a broadcast to every process
    the user can signal (a mocked pid that coerces to 1 killed the CI runner).
    """
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(_proc, "_getpgid_fn", lambda pid: 1 if pid else 54321)
    monkeypatch.setattr(_proc, "_killpg_fn", lambda pgid, sig: sent.append((pgid, sig)))
    assert _proc._killpg(1, signal.SIGTERM) is False
    assert sent == []


def test_identity_census_skips_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    reused = Mock()
    reused.create_time.return_value = 200.0
    monkeypatch.setattr(_proc.psutil, "Process", lambda pid: reused)

    _proc._signal_identities({43210: 100.0}, force=True)

    reused.kill.assert_not_called()


def test_kill_tree_does_not_adopt_reused_reaped_leader_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _ReapedProcess:
        pid = 43210
        returncode = 0

        def kill(self) -> None:
            raise AssertionError("must not kill a reused PID")

    process = _ReapedProcess()
    reused = Mock(pid=process.pid)
    reused.create_time.return_value = 200.0
    reused.children.return_value = []
    sent: list[tuple[int, int]] = []
    _proc._owned_process_groups[process] = process.pid
    _proc._owned_process_identities[process] = {process.pid: 100.0}
    monkeypatch.setattr(_proc.psutil, "Process", lambda pid: reused)
    monkeypatch.setattr(
        _proc,
        "_getpgid_fn",
        lambda pid: 99999 if pid == 0 else process.pid,
    )
    monkeypatch.setattr(
        _proc,
        "_killpg_fn",
        lambda pgid, sig: sent.append((pgid, sig)),
    )

    _proc.kill_tree(process)

    assert sent == []
    reused.kill.assert_not_called()


def test_terminate_tree_stops_the_process() -> None:
    proc = subprocess.Popen(_spin_cmd(), **_proc.spawn_kwargs())
    # Bind to the live PID so psutil pins its creation time; a recycled PID
    # after teardown can't masquerade as the reaped child, so the final
    # liveness check is free of the process_alive(pid) TOCTOU race.
    handle = psutil.Process(proc.pid)
    _proc.terminate_tree(proc, grace=5)
    proc.wait(timeout=5)
    # A reaped PID raises NoSuchProcess, which also means it isn't running.
    with contextlib.suppress(psutil.NoSuchProcess):
        assert not handle.is_running() or handle.status() == psutil.STATUS_ZOMBIE


@pytest.mark.skipif(os.name != "posix", reason="setsid is POSIX-only")
def test_kill_tree_reaps_descendant_that_left_process_group(tmp_path: Path) -> None:
    child_pid_path = tmp_path / "setsid-child.pid"
    script = (
        "import os, pathlib, time\n"
        "path = pathlib.Path(os.environ['CHILD_PID_PATH'])\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        # Publish atomically: the poll below must never read a created-but-empty file.
        "    pending = path.with_suffix('.pending')\n"
        "    pending.write_text(str(os.getpid()))\n"
        "    pending.replace(path)\n"
        "    while True: time.sleep(1)\n"
        "while True: time.sleep(1)\n"
    )
    env = {**os.environ, "CHILD_PID_PATH": str(child_pid_path)}
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        **_proc.spawn_kwargs(),
    )
    _proc.remember_process_group(proc)
    child_pid: int | None = None
    child_create_time: float | None = None
    try:
        deadline = time.monotonic() + 5
        while not child_pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert child_pid_path.exists()
        child_pid = int(child_pid_path.read_text())
        child_create_time = _proc.process_create_time(child_pid)

        _proc.kill_tree(proc)
        proc.wait(timeout=5)

        deadline = time.monotonic() + 5
        while (child_alive := _proc.process_alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not child_alive
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child_pid is not None and child_create_time is not None:
            with contextlib.suppress(psutil.Error):
                child = psutil.Process(child_pid)
                if _proc.process_create_time(child_pid) == child_create_time:
                    child.kill()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX shell")
def test_run_isolated_timeout_kills_the_whole_tree(tmp_path: Path) -> None:
    child_pid_path = tmp_path / "child.pid"
    # The direct child forks a long-lived grandchild, then hangs past the timeout.
    script = f"sleep 300 & echo $! > '{child_pid_path}'; exec sleep 300"
    child_pid: int | None = None
    child_create_time: float | None = None
    try:
        # A 2s timeout keeps the grandchild's pid write ahead of the kill even
        # on a loaded machine, so this does not race the process teardown.
        with pytest.raises(subprocess.TimeoutExpired):
            _proc.run_isolated(["sh", "-c", script], timeout=2, capture_output=True, text=True)
        assert child_pid_path.exists()
        child_pid = int(child_pid_path.read_text())
        child_create_time = _proc.process_create_time(child_pid)
        deadline = time.monotonic() + 5
        while (child_alive := _proc.process_alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not child_alive
    finally:
        if child_pid is not None and child_create_time is not None:
            with contextlib.suppress(psutil.Error):
                child = psutil.Process(child_pid)
                if _proc.process_create_time(child_pid) == child_create_time:
                    child.kill()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX shell")
@pytest.mark.parametrize("drain_fails", [False, True], ids=["drained", "drain-error"])
def test_run_isolated_kills_the_tree_on_non_timeout_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drain_fails: bool
) -> None:
    # A non-timeout failure from communicate() must still tear down the tree and
    # propagate the original exception, not just the timeout path.
    child_pid_path = tmp_path / "child.pid"
    script = f"sleep 300 & echo $! > '{child_pid_path}'; exec sleep 300"

    real_communicate = subprocess.Popen.communicate
    state = {"raised": False}

    def flaky_communicate(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        if not state["raised"]:
            # Let the grandchild come up so there is a real tree to tear down.
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if child_pid_path.exists() and child_pid_path.read_text().strip():
                    break
                time.sleep(0.02)
            state["raised"] = True
            raise RuntimeError("boom")
        if drain_fails:
            raise RuntimeError("cleanup drain failed")
        return real_communicate(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", flaky_communicate)

    child_pid: int | None = None
    child_create_time: float | None = None
    try:
        started = time.monotonic()
        with pytest.raises(RuntimeError, match="boom"):
            _proc.run_isolated(["sh", "-c", script], timeout=30, capture_output=True, text=True)
        assert time.monotonic() - started < 10
        assert child_pid_path.exists()
        child_pid = int(child_pid_path.read_text())
        child_create_time = _proc.process_create_time(child_pid)
        deadline = time.monotonic() + 5
        while (child_alive := _proc.process_alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not child_alive
    finally:
        if child_pid is not None and child_create_time is not None:
            with contextlib.suppress(psutil.Error):
                child = psutil.Process(child_pid)
                if _proc.process_create_time(child_pid) == child_create_time:
                    child.kill()


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX shell")
def test_run_isolated_timeout_kills_a_same_group_child_after_the_leader_exits(
    tmp_path: Path,
) -> None:
    # The leader exits right away, but a same-group child keeps the stdout/stderr
    # pipes open so communicate() blocks until the timeout; cleanup must still
    # reach that orphaned child through the remembered process group.
    child_pid_path = tmp_path / "child.pid"
    script = f"sleep 300 & echo $! > '{child_pid_path}'"
    child_pid: int | None = None
    child_create_time: float | None = None
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            _proc.run_isolated(["sh", "-c", script], timeout=2, capture_output=True, text=True)
        assert child_pid_path.exists()
        child_pid = int(child_pid_path.read_text())
        child_create_time = _proc.process_create_time(child_pid)
        deadline = time.monotonic() + 5
        while (child_alive := _proc.process_alive(child_pid)) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not child_alive
    finally:
        if child_pid is not None and child_create_time is not None:
            with contextlib.suppress(psutil.Error):
                child = psutil.Process(child_pid)
                if _proc.process_create_time(child_pid) == child_create_time:
                    child.kill()


# POSIX interrupts a genuinely hung waitpid() with SIGALRM for a clean per-test
# failure; Windows has no SIGALRM and skips these tests anyway, so fall back to
# the default thread timer there to avoid crashing pytest-timeout's setup.
_HANG_GUARD = pytest.mark.timeout(30, method="signal" if os.name == "posix" else "thread")


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process semantics")
@_HANG_GUARD
def test_run_isolated_timeout_kills_the_leader_when_group_teardown_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # If kill_tree cannot reach the leader (a denied killpg, say), the bounded
    # reap also times out, so run_isolated must still kill the leader directly;
    # otherwise Popen.__exit__'s unbounded wait() hangs past the probe timeout.
    seen: dict[str, int] = {}

    def noop_kill_tree(process: object) -> None:
        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            seen["pid"] = pid

    monkeypatch.setattr(_proc, "kill_tree", noop_kill_tree)

    leader_pid: int | None = None
    try:
        start = time.monotonic()
        with pytest.raises(subprocess.TimeoutExpired):
            _proc.run_isolated(["sleep", "300"], timeout=1, capture_output=True, text=True)
        # Without the direct kill, __exit__ would wait on the live leader for the
        # whole sleep; finishing in seconds proves the fallback bounded teardown.
        assert time.monotonic() - start < 15
        assert "pid" in seen
        leader_pid = seen["pid"]
        deadline = time.monotonic() + 5
        while _proc.process_alive(leader_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _proc.process_alive(leader_pid)
    finally:
        if leader_pid is not None and _proc.process_alive(leader_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(leader_pid).kill()


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX process semantics")
@_HANG_GUARD
def test_run_isolated_kills_the_leader_even_if_kill_tree_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # kill_tree can raise an unexpected error from its psutil descendant walk;
    # the teardown must still run so the live leader is killed and __exit__'s
    # unbounded wait() cannot hang. The original kill_tree error propagates.
    seen: dict[str, int] = {}

    def boom_kill_tree(process: object) -> None:
        pid = getattr(process, "pid", None)
        if isinstance(pid, int):
            seen["pid"] = pid
        raise OSError("descendant walk failed")

    monkeypatch.setattr(_proc, "kill_tree", boom_kill_tree)

    leader_pid: int | None = None
    try:
        start = time.monotonic()
        with pytest.raises(OSError, match="descendant walk failed"):
            _proc.run_isolated(["sleep", "300"], timeout=1, capture_output=True, text=True)
        assert time.monotonic() - start < 15
        assert "pid" in seen
        leader_pid = seen["pid"]
        deadline = time.monotonic() + 5
        while _proc.process_alive(leader_pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not _proc.process_alive(leader_pid)
    finally:
        if leader_pid is not None and _proc.process_alive(leader_pid):
            with contextlib.suppress(psutil.Error):
                psutil.Process(leader_pid).kill()


@pytest.mark.skipif(os.name != "posix", reason="setsid is POSIX-only")
@_HANG_GUARD
def test_kill_tree_and_reap_closes_pipes_held_by_a_detached_descendant(tmp_path: Path) -> None:
    helper_pid_path = tmp_path / "helper.pid"
    script = (
        "import os, pathlib, time\n"
        "path = pathlib.Path(os.environ['HELPER_PID_PATH'])\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    if os.fork() == 0:\n"
        "        pending = path.with_suffix('.pending')\n"
        "        pending.write_text(str(os.getpid()))\n"
        "        pending.replace(path)\n"
        "        time.sleep(300)\n"
        "    os._exit(0)\n"
        "os.wait()\n"
        "time.sleep(300)\n"
    )
    env = {**os.environ, "HELPER_PID_PATH": str(helper_pid_path)}
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        **_proc.spawn_kwargs(),
    )
    _proc.remember_process_group(proc)
    try:
        deadline = time.monotonic() + 10
        while not helper_pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert helper_pid_path.exists()

        assert _proc.kill_tree_and_reap(proc) is None

        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
        assert proc.wait(timeout=5) != 0
        assert _proc.process_alive(int(helper_pid_path.read_text()))
    finally:
        if helper_pid_path.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(helper_pid_path.read_text()), signal.SIGKILL)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_run_isolated_returns_the_completed_process() -> None:
    completed = _proc.run_isolated(
        [sys.executable, "-c", "import sys; print('out'); sys.exit(3)"],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert (completed.returncode, completed.stdout.strip()) == (3, "out")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc/stat btime is Linux-only")
@pytest.mark.parametrize("step", [-1.0, 1.0])
def test_kill_tree_survives_a_wall_clock_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: float
) -> None:
    """An NTP/hypervisor clock step moves btime; kill_tree must still reap the tree."""
    import psutil._pslinux as pslinux

    child_pid_path = tmp_path / "setsid-child.pid"
    script = (
        "import os, pathlib, time\n"
        "path = pathlib.Path(os.environ['CHILD_PID_PATH'])\n"
        "if os.fork() == 0:\n"
        "    os.setsid()\n"
        "    pending = path.with_suffix('.pending')\n"
        "    pending.write_text(str(os.getpid()))\n"
        "    pending.replace(path)\n"
        "    while True: time.sleep(1)\n"
        "while True: time.sleep(1)\n"
    )
    env = {**os.environ, "CHILD_PID_PATH": str(child_pid_path)}
    proc = subprocess.Popen([sys.executable, "-c", script], env=env, **_proc.spawn_kwargs())
    _proc.remember_process_group(proc)
    child: psutil.Process | None = None
    try:
        identity = _proc.process_create_time(proc.pid)
        deadline = time.monotonic() + 10
        while not child_pid_path.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        child = psutil.Process(int(child_pid_path.read_text()))
        _proc.refresh_process_tree(proc)
        real_boot_time = pslinux.boot_time
        monkeypatch.setattr(pslinux, "boot_time", lambda: real_boot_time() + step)
        assert _proc.process_create_time(proc.pid) == identity

        _proc.kill_tree(proc)

        proc.wait(timeout=5)
        child.wait(timeout=5)
    finally:
        monkeypatch.undo()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        if child is not None:
            with contextlib.suppress(psutil.Error):
                child.kill()


# --------------------------------------------------------------------------
# Harness IPC endpoint abstraction
# --------------------------------------------------------------------------


def test_endpoint_uds_variant_shape() -> None:
    from omnigent.runtime.harnesses.process_manager import _HarnessEndpoint

    ep = _HarnessEndpoint(socket_path=Path("/tmp/x/conv.sock"))
    assert ep.is_uds is True
    assert ep.spawn_args() == ["--socket", str(Path("/tmp/x/conv.sock"))]
    assert ep.base_url == "http://harness.local"


@pytest.mark.parametrize(
    "host, authority", [("127.0.0.1", "127.0.0.1:54321"), ("::1", "[::1]:54321")]
)
def test_endpoint_tcp_variant_shape(host: str, authority: str) -> None:
    from omnigent.runtime.harnesses.process_manager import _HarnessEndpoint

    ep = _HarnessEndpoint(host=host, port=54321)
    assert ep.is_uds is False
    assert ep.spawn_args() == ["--bind", authority]
    assert ep.base_url == f"http://{authority}"


def test_endpoint_create_picks_platform_transport() -> None:
    from omnigent.runtime.harnesses.process_manager import _HarnessEndpoint

    ep = _HarnessEndpoint.create(Path("/tmp/inst"), "conv_x")
    assert ep.is_uds == (os.name != "nt")


# --------------------------------------------------------------------------
# windows_jobobject backend
# --------------------------------------------------------------------------


@pytest.mark.windows_only
def test_windows_jobobject_is_platform_default() -> None:
    from omnigent.inner import sandbox

    assert sandbox._default_sandbox_for_platform().type == "windows_jobobject"


@pytest.mark.windows_only
def test_windows_jobobject_kill_on_close_terminates_tree() -> None:
    from omnigent.inner.sandbox import SandboxPolicy
    from omnigent.inner.windows_jobobject_sandbox import WindowsJobObjectSandboxBackend

    backend = WindowsJobObjectSandboxBackend()
    policy = SandboxPolicy(
        backend_type="windows_jobobject",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    proc = subprocess.Popen(_spin_cmd())
    handle = backend.post_spawn(policy, proc.pid)
    assert handle is not None
    assert _proc.process_alive(proc.pid) is True
    # Closing the job handle must terminate the contained process.
    handle.close()
    time.sleep(0.5)
    assert _proc.process_alive(proc.pid) is False
    if _proc.process_alive(proc.pid):
        proc.kill()


@pytest.mark.windows_only
def test_explicit_bwrap_errors_loudly_on_windows() -> None:
    from omnigent.inner import sandbox
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    sandbox._ensure_builtin_backends()
    backend = sandbox.get_backend("linux_bwrap")
    with pytest.raises(OSError):
        backend.resolve(OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")), Path("."))


@pytest.mark.posix_only
def test_posix_default_sandbox_is_not_jobobject() -> None:
    from omnigent.inner import sandbox

    assert sandbox._default_sandbox_for_platform().type in {"linux_bwrap", "darwin_seatbelt"}


@pytest.mark.windows_only
def test_helper_env_keeps_systemroot_so_child_can_import_asyncio() -> None:
    # Regression: a filtered (active-sandbox) helper env that drops SYSTEMROOT
    # makes any spawned `python -m omnigent...` die at `import asyncio` with
    # WinError 10106 (Winsock loads providers from %SystemRoot%). The os_env
    # allowlist must carry the Windows system vars.
    from omnigent.inner.os_env import build_helper_env
    from omnigent.inner.sandbox import SandboxPolicy

    policy = SandboxPolicy(
        backend_type="windows_jobobject",
        active=True,
        read_roots=None,
        write_roots=[],
        write_files=[],
        allow_network=True,
    )
    env = build_helper_env(os.environ, policy)
    assert "SYSTEMROOT" in env
    result = subprocess.run(
        [__import__("sys").executable, "-c", "import asyncio"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("env_filter", ["agent", "runner", "helper"])
def test_programdata_survives_env_filters(env_filter: str) -> None:
    from omnigent.host.connect import _build_runner_env
    from omnigent.inner.agent_env import clean_agent_env
    from omnigent.inner.os_env import build_helper_env
    from omnigent.inner.sandbox import SandboxPolicy

    source = {
        "PATH": r"C:\Windows\System32",
        "SYSTEMROOT": r"C:\Windows",
        "PROGRAMDATA": r"C:\ProgramData",
        "SOME_SECRET_TOKEN": "x",
    }
    if env_filter == "agent":
        env = clean_agent_env(source=source)
    elif env_filter == "runner":
        env = _build_runner_env(
            base_env=source,
            server_url="http://x",
            runner_id="r1",
            binding_token="t",
            workspace=".",
            parent_pid=os.getpid(),
        )
    else:
        policy = SandboxPolicy(
            backend_type="none",
            active=True,
            read_roots=None,
            write_roots=[],
            write_files=[],
            allow_network=True,
        )
        env = build_helper_env(source, policy)

    assert env["PROGRAMDATA"] == source["PROGRAMDATA"]
    assert "SOME_SECRET_TOKEN" not in env


@pytest.mark.windows_only
def test_parent_death_watchdog_does_not_false_fire_on_windows() -> None:
    # Regression: on Windows os.getppid() does not match the spawner (the venv
    # launcher breaks the parent link), so the getppid-based orphan check
    # reported the runner orphaned the instant it started and tore it down
    # (clean exit 0). With a live parent_pid the runner must NOT be orphaned.
    from omnigent.runner._entry import _parent_is_orphaned

    assert _parent_is_orphaned(os.getpid()) is False
    assert _parent_is_orphaned(2_000_000_000) is True


@pytest.mark.windows_only
def test_host_runner_env_lets_child_import_asyncio_and_resolve_home() -> None:
    # Regression: the host->runner env allowlist dropped SYSTEMROOT (asyncio /
    # WinError 10106) and USERPROFILE (Path.home() -> "Could not determine home
    # directory"). Both must pass through so a spawned runner can boot.
    import sys

    from omnigent.host.connect import _build_runner_env

    env = _build_runner_env(
        base_env=os.environ,
        server_url="http://x",
        runner_id="r1",
        binding_token="t",
        workspace=".",
        parent_pid=os.getpid(),
    )
    assert "SYSTEMROOT" in env
    assert "USERPROFILE" in env
    result = subprocess.run(
        [sys.executable, "-c", "import asyncio; from pathlib import Path; Path.home()"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# ---------------------------------------------------------------------------
# resolve_cli_binary — CLIs that may live off the daemon's frozen PATH
# ---------------------------------------------------------------------------


def test_resolve_cli_binary_prefers_path(monkeypatch):
    monkeypatch.delenv("OMNIGENT_TESTCLI_PATH", raising=False)
    monkeypatch.setattr(
        _platform.shutil, "which", lambda name: "/usr/bin/tool" if name == "tool" else None
    )
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: ())
    assert _platform.resolve_cli_binary("tool", env_var="OMNIGENT_TESTCLI_PATH") == "/usr/bin/tool"


def test_resolve_cli_binary_env_override_wins(monkeypatch, tmp_path):
    override = tmp_path / "tool"
    override.write_text("#!/bin/sh\n")
    override.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_TESTCLI_PATH", str(override))
    # PATH would resolve elsewhere, but the override takes precedence.
    monkeypatch.setattr(
        _platform.shutil, "which", lambda name: "/usr/bin/tool" if name == "tool" else None
    )
    assert _platform.resolve_cli_binary("tool", env_var="OMNIGENT_TESTCLI_PATH") == str(override)


def test_resolve_cli_binary_falls_back_to_global_dir(monkeypatch, tmp_path):
    """A binary off PATH is still found in a common global install dir.

    This is the nvm case: the host daemon's frozen PATH omits the bin dir,
    but the binary is present on disk. It is a POSIX scenario: Windows never
    resolves an extensionless file.
    """
    fallback_dir = tmp_path / "bin"
    fallback_dir.mkdir()
    tool = fallback_dir / "tool"
    tool.write_text("#!/bin/sh\n")
    tool.chmod(0o755)
    monkeypatch.setattr(_platform, "IS_WINDOWS", False)
    monkeypatch.delenv("OMNIGENT_TESTCLI_PATH", raising=False)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (fallback_dir,))
    assert _platform.resolve_cli_binary("tool", env_var="OMNIGENT_TESTCLI_PATH") == str(tool)


@pytest.mark.parametrize(("name", "ext"), [("claude", ".exe"), ("codex", ".cmd")])
def test_resolve_cli_binary_fallback_applies_pathext_on_windows(
    monkeypatch, tmp_path, name: str, ext: str
):
    """Windows installs the CLI as ``claude.exe`` / ``codex.cmd``, so the off-PATH
    fallback must match it the way ``shutil.which`` applies ``PATHEXT`` on PATH.
    A single lowercase PATHEXT entry keeps the probe meaningful on a
    case-sensitive POSIX filesystem."""
    fallback_dir = tmp_path / ".local" / "bin"
    fallback_dir.mkdir(parents=True)
    installed = fallback_dir / f"{name}{ext}"
    installed.write_text("")
    installed.chmod(0o755)
    frozen_path = tmp_path / "daemon-path"
    frozen_path.mkdir()
    monkeypatch.setenv("PATH", str(frozen_path))
    monkeypatch.setenv("PATHEXT", ext)
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (fallback_dir,))
    assert _platform.resolve_cli_binary(name) == str(installed)


def test_resolve_cli_binary_windows_fallback_prefers_pathext_match_over_bare_name(
    monkeypatch, tmp_path
):
    """npm drops a bare ``codex`` sh shim beside ``codex.cmd``; like ``shutil.which``,
    the Windows ladder must return the launchable ``.cmd`` rather than the shim."""
    fallback_dir = tmp_path / "npm-global" / "bin"
    fallback_dir.mkdir(parents=True)
    for shim in ("codex", "codex.cmd"):
        (fallback_dir / shim).write_text("")
        (fallback_dir / shim).chmod(0o755)
    monkeypatch.setenv("PATHEXT", ".com;.exe;.bat;.cmd")
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (fallback_dir,))
    assert _platform.resolve_cli_binary("codex") == str(fallback_dir / "codex.cmd")


def test_resolve_cli_binary_windows_bare_name_never_shadows_a_later_dir(monkeypatch, tmp_path):
    """A bare ``codex`` shim in an earlier fallback dir must not hide ``codex.cmd`` in a
    later one: ``shutil.which`` with ``X_OK`` never returns an extensionless file."""
    early_dir = tmp_path / ".local" / "bin"
    late_dir = tmp_path / ".npm-global" / "bin"
    for directory, shim in ((early_dir, "codex"), (late_dir, "codex.cmd")):
        directory.mkdir(parents=True)
        (directory / shim).write_text("")
        (directory / shim).chmod(0o755)
    monkeypatch.setenv("PATHEXT", ".com;.exe;.bat;.cmd")
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (early_dir, late_dir))
    assert _platform.resolve_cli_binary("codex") == str(late_dir / "codex.cmd")


@pytest.mark.parametrize("pathext", [".COM;.EXE;.BAT;.CMD", ".COM;.EXE.;."])
def test_resolve_cli_binary_windows_fallback_prefers_explicit_extension(
    monkeypatch, tmp_path, pathext
):
    """A configured ``claude.exe`` resolves to itself, not to a ``claude.exe.EXE`` beside it.
    Trailing dots in ``PATHEXT`` are ignored, and a lone ``.`` admits no extensionless shim."""
    installed = tmp_path / "claude.exe"
    for path in (installed, tmp_path / "claude.exe.EXE", tmp_path / "codex"):
        path.write_text("")
        path.chmod(0o755)
    monkeypatch.setenv("PATHEXT", pathext)
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (tmp_path,))
    assert _platform.resolve_cli_binary("claude.exe") == str(installed)
    assert _platform.resolve_cli_binary("codex") is None


@pytest.mark.parametrize("windows", [True, False])
def test_cli_fallback_dirs_skip_drive_root_dirs_on_windows(monkeypatch, tmp_path, windows: bool):
    """On Windows ``/usr/local/bin`` is ``C:\\usr\\local\\bin``, which any local user can
    create, so only home-based dirs are probed there; POSIX keeps both system dirs."""
    monkeypatch.setattr(_platform, "IS_WINDOWS", windows)
    monkeypatch.setattr(_platform.Path, "home", lambda: tmp_path)
    dirs = _platform._cli_fallback_dirs()
    system_dirs = {Path("/usr/local/bin"), Path("/opt/homebrew/bin")}
    if windows:
        assert all(directory.is_relative_to(tmp_path) for directory in dirs)
    else:
        assert system_dirs <= set(dirs)


@pytest.mark.parametrize("pathext", [None, ""])
def test_resolve_cli_binary_windows_fallback_defaults_pathext(monkeypatch, tmp_path, pathext):
    """An unset or empty ``PATHEXT`` falls back to the standard executable
    extensions, as ``shutil.which`` does."""
    installed = tmp_path / "claude.EXE"
    installed.write_text("")
    installed.chmod(0o755)
    if pathext is None:
        monkeypatch.delenv("PATHEXT", raising=False)
    else:
        monkeypatch.setenv("PATHEXT", pathext)
    monkeypatch.setattr(_platform, "IS_WINDOWS", True)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (tmp_path,))
    assert _platform.resolve_cli_binary("claude") == str(installed)


def test_resolve_cli_binary_posix_fallback_keeps_bare_name(monkeypatch, tmp_path):
    """The ``PATHEXT`` expansion is Windows-only: on POSIX a ``claude.EXE`` with no
    bare ``claude`` beside it stays unresolved."""
    shim = tmp_path / "claude.EXE"
    shim.write_text("")
    shim.chmod(0o755)
    monkeypatch.setenv("PATHEXT", ".COM;.EXE;.CMD")
    monkeypatch.setattr(_platform, "IS_WINDOWS", False)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (tmp_path,))
    assert _platform.resolve_cli_binary("claude") is None


def test_resolve_cli_binary_returns_none_when_absent(monkeypatch, tmp_path):
    monkeypatch.delenv("OMNIGENT_TESTCLI_PATH", raising=False)
    monkeypatch.setattr(_platform.shutil, "which", lambda name: None)
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: (tmp_path / "empty",))
    assert _platform.resolve_cli_binary("tool", env_var="OMNIGENT_TESTCLI_PATH") is None


def test_resolve_cli_binary_warns_on_bad_override(monkeypatch, tmp_path, caplog):
    """A set-but-unresolvable override warns (so a misconfig surfaces) and then
    falls back to PATH rather than launching nothing."""
    monkeypatch.setenv("OMNIGENT_TESTCLI_PATH", str(tmp_path / "does-not-exist"))
    monkeypatch.setattr(
        _platform.shutil, "which", lambda name: "/usr/bin/tool" if name == "tool" else None
    )
    monkeypatch.setattr(_platform, "_cli_fallback_dirs", lambda: ())
    with caplog.at_level("WARNING"):
        resolved = _platform.resolve_cli_binary("tool", env_var="OMNIGENT_TESTCLI_PATH")
    assert resolved == "/usr/bin/tool"
    assert "OMNIGENT_TESTCLI_PATH" in caplog.text


def test_resolve_cli_binary_no_env_var(monkeypatch):
    """Without an env_var, resolution is PATH then fallback dirs only."""
    monkeypatch.setattr(_platform.shutil, "which", lambda name: "/usr/bin/tool")
    assert _platform.resolve_cli_binary("tool") == "/usr/bin/tool"


def test_cli_fallback_dirs_includes_nvm_version_bins(monkeypatch, tmp_path):
    """nvm keeps global bins under ~/.nvm/versions/node/<ver>/bin; the ladder
    must include those (newest first) since that's the reported nvm case.

    Ordering is by parsed numeric version, so double-digit majors (v10) beat
    single-digit ones (v9) — a lexicographic sort would get this backwards.
    """
    nvm = tmp_path / ".nvm" / "versions" / "node"
    for ver in ("v9.11.0", "v10.2.0", "v20.5.0"):
        (nvm / ver / "bin").mkdir(parents=True)
    monkeypatch.setattr(_platform.Path, "home", staticmethod(lambda: tmp_path))
    dirs = _platform._cli_fallback_dirs()
    for ver in ("v9.11.0", "v10.2.0", "v20.5.0"):
        assert nvm / ver / "bin" in dirs
    # newest → oldest, numerically: v20 > v10 > v9 (not the lexicographic
    # order where "v9" would sort after "v10"/"v20").
    order = [dirs.index(nvm / v / "bin") for v in ("v20.5.0", "v10.2.0", "v9.11.0")]
    assert order == sorted(order)


def test_cli_fallback_dirs_no_nvm_dir_is_safe(monkeypatch, tmp_path):
    """Absent ~/.nvm, the ladder still returns the static dirs without error."""
    monkeypatch.setattr(_platform.Path, "home", staticmethod(lambda: tmp_path))
    dirs = _platform._cli_fallback_dirs()
    assert tmp_path / ".local" / "bin" in dirs


def test_malloc_tuning_env_empty_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off Linux the tuning helper is a no-op so callers need no platform branch."""
    monkeypatch.setattr(_proc, "IS_LINUX", False)
    assert _proc.malloc_tuning_env() == {}


def test_malloc_tuning_env_defaults_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux the helper caps arenas and sets a trim threshold by default."""
    monkeypatch.setattr(_proc, "IS_LINUX", True)
    monkeypatch.delenv("OMNIGENT_RUNNER_MALLOC_ARENA_MAX", raising=False)
    monkeypatch.delenv("OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD", raising=False)
    assert _proc.malloc_tuning_env() == {
        "MALLOC_ARENA_MAX": "2",
        "MALLOC_TRIM_THRESHOLD_": "134217728",
    }


def test_malloc_tuning_env_arena_max_zero_disables_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OMNIGENT_RUNNER_MALLOC_ARENA_MAX=0`` drops the arena cap (revert knob)."""
    monkeypatch.setattr(_proc, "IS_LINUX", True)
    monkeypatch.setenv("OMNIGENT_RUNNER_MALLOC_ARENA_MAX", "0")
    monkeypatch.delenv("OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD", raising=False)
    env = _proc.malloc_tuning_env()
    assert "MALLOC_ARENA_MAX" not in env
    assert env["MALLOC_TRIM_THRESHOLD_"] == "134217728"


def test_malloc_tuning_env_honors_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    """Operator overrides flow through to the child env values."""
    monkeypatch.setattr(_proc, "IS_LINUX", True)
    monkeypatch.setenv("OMNIGENT_RUNNER_MALLOC_ARENA_MAX", "1")
    monkeypatch.setenv("OMNIGENT_RUNNER_MALLOC_TRIM_THRESHOLD", "65536")
    assert _proc.malloc_tuning_env() == {
        "MALLOC_ARENA_MAX": "1",
        "MALLOC_TRIM_THRESHOLD_": "65536",
    }


@pytest.mark.skipif(not _platform.IS_LINUX, reason="reads Linux procfs clock ticks")
def test_linux_process_age_ms_uses_the_boot_relative_clock(tmp_path: Path) -> None:
    """Age is uptime minus the process start time, both boot-relative."""
    (tmp_path / "self").mkdir()
    (tmp_path / "uptime").write_text("1000.50 4000.00\n")
    ticks_per_s = os.sysconf("SC_CLK_TCK")
    start_ticks = int(998.25 * ticks_per_s)
    # A command name with spaces and ")" must not shift the fields.
    fields = ["S", *["0"] * 18, str(start_ticks), "0"]
    (tmp_path / "self" / "stat").write_text(f"123 (python (x) y) {' '.join(fields)}\n")

    assert _proc.linux_process_age_ms(str(tmp_path)) == 2250


def test_linux_process_age_ms_is_none_without_procfs(tmp_path: Path) -> None:
    assert _proc.linux_process_age_ms(str(tmp_path / "missing")) is None


def test_process_age_ms_falls_back_to_psutil_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without procfs, the age is wall time since psutil's creation time."""

    class _Process:
        def create_time(self) -> float:
            return 1_000.0

    monkeypatch.setattr(_proc, "linux_process_age_ms", lambda: None)
    monkeypatch.setattr("psutil.Process", _Process)
    monkeypatch.setattr(_proc.time, "time", lambda: 1_002.5)

    assert _proc.process_age_ms() == 2_500


def test_process_age_ms_is_none_when_the_process_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A psutil failure leaves the age unknown instead of failing the connect row."""

    class _Process:
        def create_time(self) -> float:
            raise psutil.AccessDenied()

    monkeypatch.setattr(_proc, "linux_process_age_ms", lambda: None)
    monkeypatch.setattr("psutil.Process", _Process)

    assert _proc.process_age_ms() is None


@pytest.mark.asyncio
async def test_pi_gateway_auth_helper_runs_and_kills_tree_cross_platform(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi's gateway auth helper runs under the platform shell and reaps its tree on timeout."""
    import shutil

    from omnigent.inner import pi_executor
    from omnigent.inner.databricks_executor import databricks_bearer_token_command
    from omnigent.onboarding.provider_config import FamilyConfig
    from omnigent.runtime.workflow import _provider_auth_command

    quoted_token = "tok with 'quotes' & $var %TEMP%"
    family = FamilyConfig(base_url="https://gateway.invalid/openai", api_key=quoted_token)
    assert (
        await pi_executor._fetch_shell_command_token(_provider_auth_command(family))
        == quoted_token
    )

    if shutil.which("sh") is not None:
        fake_bin = tmp_path / "fake_bin"
        fake_bin.mkdir()
        for tool_name in ("databricks", "jq"):
            fake_tool = fake_bin / tool_name
            fake_tool.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_tool.chmod(0o755)
        with monkeypatch.context() as bearer_env:
            bearer_env.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
            bearer_env.setenv("DATABRICKS_BEARER", "tok-from-bearer")
            assert (
                await pi_executor._fetch_shell_command_token(
                    databricks_bearer_token_command("https://example.invalid")
                )
                == "tok-from-bearer"
            )

    if _platform.IS_POSIX:
        stderr_child_pid_file = tmp_path / "stderr_child.pid"
        try:
            assert (
                await pi_executor._fetch_shell_command_token(
                    f"sleep 2 >/dev/null & echo $! > '{stderr_child_pid_file}'; "
                    "printf review-token",
                    timeout_s=0.5,
                )
                == "review-token"
            )
        finally:
            if stderr_child_pid_file.exists():
                stderr_pid = int(stderr_child_pid_file.read_text(encoding="utf-8").strip())
                if _proc.process_alive(stderr_pid):
                    with contextlib.suppress(psutil.Error, OSError):
                        psutil.Process(stderr_pid).kill()

    py = f'"{sys.executable}"'
    assert (
        await pi_executor._fetch_shell_command_token(f"{py} -c \"print('tok-123')\"") == "tok-123"
    )

    async def _assert_cancel_kills_descendant(pid_path: Path) -> None:
        task = asyncio.create_task(
            pi_executor._fetch_shell_command_token(
                f'{py} -c "import pathlib, subprocess, sys; '
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path('{pid_path.as_posix()}').write_text("
                "str(p.pid), encoding='utf-8')\"",
                timeout_s=10.0,
            )
        )
        try:
            wait_deadline = time.monotonic() + 5.0
            while not pid_path.exists() and time.monotonic() < wait_deadline:
                await asyncio.sleep(0.05)
            assert pid_path.exists()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            cancelled_pid = int(pid_path.read_text(encoding="utf-8").strip())
            kill_deadline = time.monotonic() + 2.0
            while _proc.process_alive(cancelled_pid) and time.monotonic() < kill_deadline:
                await asyncio.sleep(0.05)
            assert not _proc.process_alive(cancelled_pid)
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            if pid_path.exists():
                cancelled_pid = int(pid_path.read_text(encoding="utf-8").strip())
                if _proc.process_alive(cancelled_pid):
                    with contextlib.suppress(psutil.Error, OSError):
                        psutil.Process(cancelled_pid).kill()

    if _platform.IS_WINDOWS:
        with monkeypatch.context() as no_sh:
            no_sh.setattr(pi_executor.shutil, "which", lambda _: None)
            assert (
                await pi_executor._fetch_shell_command_token(f"{py} -c \"print('tok-cmd')\"")
                == "tok-cmd"
            )
            await _assert_cancel_kills_descendant(tmp_path / "cmd_cancel_child.pid")
    else:
        await _assert_cancel_kills_descendant(tmp_path / "posix_cancel_child.pid")

    with pytest.raises(OSError, match="command failed") as failed:
        await pi_executor._fetch_shell_command_token(
            f"{py} -c \"import sys; print('secret'); "
            "print('secret', file=sys.stderr); sys.exit(1)\""
        )
    assert "secret" not in str(failed.value)

    with pytest.raises(OSError, match="empty token"):
        await pi_executor._fetch_shell_command_token(f"{py} -c \"print('   ')\"")

    pid_file = tmp_path / "grandchild.pid"
    started = time.monotonic()
    try:
        with pytest.raises(OSError, match="timed out"):
            await pi_executor._fetch_shell_command_token(
                f'{py} -c "import pathlib, subprocess, sys, time; '
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path('{pid_file.as_posix()}').write_text(str(p.pid), encoding='utf-8'); "
                'time.sleep(30)"',
                timeout_s=1.5,
            )
        assert time.monotonic() - started < 10.0
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while _proc.process_alive(grandchild_pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not _proc.process_alive(grandchild_pid)
    finally:
        if pid_file.exists():
            grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
            if _proc.process_alive(grandchild_pid):
                with contextlib.suppress(psutil.Error, OSError):
                    psutil.Process(grandchild_pid).kill()

    exited_pid_file = tmp_path / "exited_parent_child.pid"
    started = time.monotonic()
    try:
        with pytest.raises(OSError, match="timed out"):
            await pi_executor._fetch_shell_command_token(
                f'{py} -c "import pathlib, subprocess, sys; '
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                f"pathlib.Path('{exited_pid_file.as_posix()}').write_text("
                "str(p.pid), encoding='utf-8')\"",
                timeout_s=1.5,
            )
        assert time.monotonic() - started < 10.0
        orphan_pid = int(exited_pid_file.read_text(encoding="utf-8").strip())
        deadline = time.monotonic() + 2.0
        while _proc.process_alive(orphan_pid) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert not _proc.process_alive(orphan_pid)
    finally:
        if exited_pid_file.exists():
            orphan_pid = int(exited_pid_file.read_text(encoding="utf-8").strip())
            if _proc.process_alive(orphan_pid):
                with contextlib.suppress(psutil.Error, OSError):
                    psutil.Process(orphan_pid).kill()


@pytest.mark.windows_only
def test_claude_bridge_accepts_long_path_when_tempdir_is_short_alias(tmp_path: Path) -> None:
    """Claude bridge normalizes an 8.3 short TEMP root to match resolved long bridge paths."""
    import ctypes

    long_temp = (tmp_path / "long_temp_directory_name").resolve()
    long_temp.mkdir()
    buf = ctypes.create_unicode_buffer(1024)
    kernel32 = ctypes.windll.kernel32
    length = kernel32.GetShortPathNameW(str(long_temp), buf, len(buf))
    short_temp = buf.value if length else ""
    if not short_temp or short_temp == str(long_temp):
        pytest.skip("volume does not expose an 8.3 short alias for temp paths")

    target = long_temp / f"omnigent-{_platform.stable_user_id()}" / "claude-native" / "case"
    env = {**os.environ, "TEMP": short_temp, "TMP": short_temp}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; "
            "from omnigent.harnesses.claude_native import bridge; "
            f"bridge._ensure_secure_dir(Path(r'{target}'))",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert target.is_dir()
