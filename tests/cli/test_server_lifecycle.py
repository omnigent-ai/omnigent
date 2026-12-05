"""Tests for the server-lifecycle CLI: ``server`` (``--background``,
``stop``, ``status``) and top-level ``stop``."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from click import ClickException
from click.testing import CliRunner

from omnigent.cli import _HostDaemonRecord, _SessionPagesResult, cli
from omnigent.host.local_server import LocalServerInfo, LocalServerStartup


def _record(
    target: str = "local", *, mode: str = "local", pid: int = 999_999
) -> _HostDaemonRecord:
    """Build a real daemon record for stubbing the registry.

    :param target: Daemon target — ``"local"`` or a server URL.
    :param mode: ``"local"`` or ``"server"``.
    :param pid: Recorded daemon PID, e.g. ``999999``.
    :returns: A populated :class:`_HostDaemonRecord`.
    """
    return _HostDaemonRecord(
        pid=pid,
        target=target,
        mode=mode,
        server_url=None if mode == "local" else target,
        log_path=None,
        started_at=0,
    )


# ── server status ──────────────────────────────────────────────────


def test_server_status_not_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server status`` reports not-running when no background server is recorded."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(running=False, pid=None, port=None, url=None),
    )
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)

    result = CliRunner().invoke(cli, ["server", "status"])

    assert result.exit_code == 0, result.output
    assert "not running" in result.output


def test_server_status_running_reports_details(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server status`` prints url/pid/port, the live-session count, and daemon-attached state."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(running=True, pid=4321, port=8123, url="http://127.0.0.1:8123"),
    )
    # A record exists → "host daemon attached: yes".
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: _record())
    monkeypatch.setattr(
        "omnigent.cli._fetch_session_pages",
        lambda **kwargs: _SessionPagesResult(sessions=[], error=None),
    )

    result = CliRunner().invoke(cli, ["server", "status"])

    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:8123" in result.output
    assert "pid 4321" in result.output
    assert "live sessions: 0" in result.output  # empty fetch → 0 live sessions
    assert "host daemon attached: yes" in result.output


def test_server_status_json(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server status --json`` emits the structured fields incl. the log path."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(
            running=True,
            pid=4321,
            port=8123,
            url="http://127.0.0.1:8123",
            log_path=Path("/tmp/.omnigent/logs/server/server-ab12.log"),
        ),
    )
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)
    monkeypatch.setattr(
        "omnigent.cli._fetch_session_pages",
        lambda **kwargs: _SessionPagesResult(sessions=[], error=None),
    )

    result = CliRunner().invoke(cli, ["server", "status", "--json"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "running": True,
        "pid": 4321,
        "port": 8123,
        "url": "http://127.0.0.1:8123",
        "log_path": "/tmp/.omnigent/logs/server/server-ab12.log",
        "live_sessions": 0,
        "daemon_attached": False,
    }


def test_server_status_text_reports_log_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server status`` (text) names the running server's captured log file."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(
            running=True,
            pid=4321,
            port=8123,
            url="http://127.0.0.1:8123",
            log_path=Path.home() / ".omnigent" / "logs" / "server" / "server-ab12.log",
        ),
    )
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)
    monkeypatch.setattr(
        "omnigent.cli._fetch_session_pages",
        lambda **kwargs: _SessionPagesResult(sessions=[], error=None),
    )

    result = CliRunner().invoke(cli, ["server", "status"])

    assert result.exit_code == 0, result.output
    assert "running at http://127.0.0.1:8123" in result.output
    assert "log: ~/.omnigent/logs/server/server-ab12.log" in result.output


def test_server_status_session_count_failure_is_graceful(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed session fetch leaves the count unknown rather than erroring the command."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(running=True, pid=1, port=8123, url="http://127.0.0.1:8123"),
    )
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)

    def _boom(**kwargs: object) -> _SessionPagesResult:
        raise ClickException("server unreachable")

    monkeypatch.setattr("omnigent.cli._fetch_session_pages", _boom)

    result = CliRunner().invoke(cli, ["server", "status"])

    assert result.exit_code == 0, result.output
    assert "running at http://127.0.0.1:8123" in result.output
    assert "live sessions:" not in result.output  # count omitted on fetch failure


# ── server --background ────────────────────────────────────────────


def test_server_background_spawns(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server --background`` reports the URL and exact log file of a spawned server."""
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server",
        lambda: LocalServerStartup(
            url="http://127.0.0.1:8123",
            spawned=True,
            log_path=Path.home() / ".omnigent" / "logs" / "server" / "server-ab12.log",
        ),
    )

    result = CliRunner().invoke(cli, ["server", "--background"])

    assert result.exit_code == 0, result.output
    assert "Started background server at http://127.0.0.1:8123" in result.output
    # The exact captured-log file is surfaced so the detached server isn't a
    # black box — collapsed to ``~`` for readability.
    assert "log: ~/.omnigent/logs/server/server-ab12.log" in result.output


def test_server_background_rejects_a_memory_backend_it_would_ignore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The detached server is spawned without the flag; it reads the global config instead."""
    spawned: list[bool] = []
    monkeypatch.setattr("omnigent.cli.ensure_local_omnigent_server", lambda: spawned.append(True))

    result = CliRunner().invoke(cli, ["server", "--background", "--memory-backend", "hindsight"])

    assert result.exit_code == 2, result.output
    assert "--memory-backend can't be combined with --background" in result.output
    assert "memory.backend" in result.output
    assert spawned == []


def test_server_background_with_base_path_sets_env_before_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``--base-path`` combined with ``--background`` still folds the env var.

    ``--background`` returns early (before running uvicorn in-process), so
    the env-var fold must happen ahead of that branch — otherwise the
    detached server (which inherits this process's environ) spawns without
    ever seeing the configured base path.
    """
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)
    seen_env: dict[str, str | None] = {}

    def _fake_ensure() -> LocalServerStartup:
        import os

        seen_env["OMNIGENT_WEB_BASE_PATH"] = os.environ.get("OMNIGENT_WEB_BASE_PATH")
        return LocalServerStartup(url="http://127.0.0.1:8123", spawned=True, log_path=None)

    monkeypatch.setattr("omnigent.cli.ensure_local_omnigent_server", _fake_ensure)

    result = CliRunner().invoke(cli, ["server", "--background", "--base-path", "/proxy/6767"])

    assert result.exit_code == 0, result.output
    assert seen_env["OMNIGENT_WEB_BASE_PATH"] == "/proxy/6767"


def test_server_background_reuses(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server --background`` reports reuse and the reused server's log file."""
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server",
        lambda: LocalServerStartup(
            url="http://127.0.0.1:8123",
            spawned=False,
            log_path=Path.home() / ".omnigent" / "logs" / "server" / "server-cd34.log",
        ),
    )

    result = CliRunner().invoke(cli, ["server", "--background"])

    assert result.exit_code == 0, result.output
    assert "already running at http://127.0.0.1:8123" in result.output
    # Even a reused server (one this invocation didn't spawn) names its log,
    # read back from the sidecar.
    assert "log: ~/.omnigent/logs/server/server-cd34.log" in result.output


def test_server_background_omits_log_when_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """No log line when the running server has no captured-log file.

    A foreground ``omnigent server`` streams logs to its terminal, so a
    reuse of it carries ``log_path=None`` and ``server --background`` must not
    print a bogus or empty ``log:`` line.
    """
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server",
        lambda: LocalServerStartup(url="http://127.0.0.1:8123", spawned=False, log_path=None),
    )

    result = CliRunner().invoke(cli, ["server", "--background"])

    assert result.exit_code == 0, result.output
    assert "log:" not in result.output


def test_server_start_alias_still_starts_background_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The deprecated ``server start`` alias behaves like ``--background``.

    Desktop clients built before v0.7.0 shell out to ``omni server start`` and
    parse the URL off stdout. Removing the subcommand broke every such client
    against a newer CLI (#3578) — the app updates on its own channel, so the
    version skew is a normal steady state. Guards that the alias exists and
    that its stdout contract is byte-identical to the flag's.
    """
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server",
        lambda: LocalServerStartup(
            url="http://127.0.0.1:8123",
            spawned=True,
            log_path=Path.home() / ".omnigent" / "logs" / "server" / "server-ab12.log",
        ),
    )

    result = CliRunner().invoke(cli, ["server", "start"])

    assert result.exit_code == 0, result.output
    assert "Started background server at http://127.0.0.1:8123" in result.stdout
    assert "log: ~/.omnigent/logs/server/server-ab12.log" in result.stdout


def test_server_start_alias_warns_on_stderr_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The deprecation notice goes to stderr, never into the parsed stdout.

    The desktop reads stdout to find the server URL, so a notice printed there
    would be a second breakage dressed as a fix. Interactive users still see
    the migration hint.
    """
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server",
        lambda: LocalServerStartup(url="http://127.0.0.1:8123", spawned=False, log_path=None),
    )

    result = CliRunner().invoke(cli, ["server", "start"])

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.stderr
    assert "server --background" in result.stderr
    assert "deprecated" not in result.stdout


def test_server_start_alias_is_hidden_from_help() -> None:
    """``server --help`` documents only the flag, not the compat alias.

    The alias exists for old binaries, not for new users — surfacing it in
    help would re-establish the spelling #3105 set out to remove.
    """
    result = CliRunner().invoke(cli, ["server", "--help"])

    assert result.exit_code == 0, result.output
    assert "--background" in result.output
    assert "\n  start" not in result.output


# ── server stop ────────────────────────────────────────────────────


def test_server_stop_stops_server_and_local_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server stop`` terminates the local daemon, then stops the background server."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    local_record = _record()
    monkeypatch.setattr(
        "omnigent.cli._find_daemon_record",
        lambda target: local_record if target == "local" else None,
    )
    terminated: list[_HostDaemonRecord] = []
    monkeypatch.setattr(
        "omnigent.cli._terminate_daemon",
        lambda record, *, force: terminated.append(record),
    )
    stop_server = Mock()
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", stop_server)
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    result = CliRunner().invoke(cli, ["server", "stop"])

    assert result.exit_code == 0, result.output
    assert "Stopped the background server." in result.output
    assert terminated == [local_record]  # the local daemon was terminated
    stop_server.assert_called_once_with()  # and the server stopped


def test_server_stop_no_server_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """``server stop`` reports nothing running when no background server exists."""
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)
    stop_server = Mock()
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", stop_server)
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    result = CliRunner().invoke(cli, ["server", "stop"])

    assert result.exit_code == 0, result.output
    assert "No background server is running." in result.output
    stop_server.assert_called_once_with()  # idempotent: still clears any stale pidfile


# ── top-level stop ─────────────────────────────────────────────────


def test_stop_terminates_all_daemons_and_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop`` terminates every daemon and stops the background server."""
    records = [_record("local"), _record("https://example.com", mode="server")]
    monkeypatch.setattr("omnigent.cli._list_daemon_records", lambda: records)
    terminated: list[_HostDaemonRecord] = []
    monkeypatch.setattr(
        "omnigent.cli._terminate_daemon",
        lambda record, *, force: terminated.append(record),
    )
    monkeypatch.setattr(
        "omnigent.cli.local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    stop_server = Mock()
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", stop_server)
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    result = CliRunner().invoke(cli, ["stop"])

    assert result.exit_code == 0, result.output
    assert terminated == records  # both daemons terminated
    stop_server.assert_called_once_with()
    assert "Stopped 2 daemon(s) and the background server." in result.output


def test_stop_nothing_running(monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop`` reports nothing to stop when no daemons or server exist."""
    monkeypatch.setattr("omnigent.cli._list_daemon_records", list)
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", Mock())
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    result = CliRunner().invoke(cli, ["stop"])

    assert result.exit_code == 0, result.output
    assert "Nothing to stop." in result.output


def test_stop_surfaces_failures_and_suggests_force(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stubborn daemon makes ``stop`` exit nonzero and suggest ``--force``."""
    records = [_record("local"), _record("https://example.com", mode="server")]
    monkeypatch.setattr("omnigent.cli._list_daemon_records", lambda: records)

    def _terminate(record: _HostDaemonRecord, *, force: bool) -> None:
        if record.target == "local":
            raise ClickException(f"daemon {record.pid} did not exit")

    monkeypatch.setattr("omnigent.cli._terminate_daemon", _terminate)
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", Mock())
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    result = CliRunner().invoke(cli, ["stop"])

    assert result.exit_code != 0  # the stubborn daemon surfaces as a failure
    assert "retry with --force" in result.output


def test_stop_clears_stale_legacy_host_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``stop`` clears a stale legacy ``host.pid`` (tracked only by the legacy pidfile).

    Regression for the phantom where ``_delete_daemon_record`` removed only the
    JSON record, leaving ``host.pid`` to reappear on every subsequent ``stop``.
    Uses a dead PID so termination falls straight through to record deletion.
    """
    host_pid = tmp_path / "host.pid"
    # 2147483647 is not a real PID, so _pid_alive() is False → delete-only path.
    host_pid.write_text("2147483647\nhttps://stale.example\n")
    monkeypatch.setattr("omnigent.cli._HOST_PID_PATH", host_pid)
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", Mock())
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: None)

    first = CliRunner().invoke(cli, ["stop"])
    assert first.exit_code == 0, first.output
    assert not host_pid.exists()  # the legacy pidfile is cleared

    second = CliRunner().invoke(cli, ["stop"])
    assert "Nothing to stop." in second.output  # phantom does not reappear


def test_stop_reports_untracked_orphan_server(monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop`` sweeps and reports an orphaned server the pidfile lost track of.

    Reproduces the reported symptom: no daemons, no pidfile-tracked server,
    yet a live server lingers on :6767. The off-switch must stop it (via
    :func:`stop_untracked_local_server`) and say so — not "Nothing to stop."
    """
    monkeypatch.setattr("omnigent.cli._list_daemon_records", list)
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", Mock())
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: 93359)

    result = CliRunner().invoke(cli, ["stop"])

    assert result.exit_code == 0, result.output
    assert "untracked server on :6767 (pid 93359)" in result.output
    assert "Nothing to stop." not in result.output


def test_server_stop_finds_untracked_orphan_when_pidfile_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``server stop`` reports success when only an untracked orphan is found.

    The pidfile is gone (``local_server_url_if_healthy`` → ``None``), but a
    live server is still on :6767. Previously this printed "No background
    server is running" while the server kept running; now the orphan sweep
    catches it.
    """
    monkeypatch.setattr("omnigent.cli.local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", Mock())
    monkeypatch.setattr("omnigent.cli.stop_untracked_local_server", lambda: 93359)

    result = CliRunner().invoke(cli, ["server", "stop"])

    assert result.exit_code == 0, result.output
    assert "Stopped the background server." in result.output


@pytest.mark.parametrize(
    "plane,agents,message",
    [
        ("unknown", [], "OMNIGENT_PLANE"),
        ("project", ["--agent", "."], "supported only for a foreground"),
    ],
)
def test_background_validates_plane_before_dispatch(monkeypatch, plane, agents, message):
    called = []
    monkeypatch.setenv("OMNIGENT_PLANE", plane)
    monkeypatch.setattr("omnigent.cli._run_background_server", lambda: called.append(True))
    result = CliRunner().invoke(cli, ["server", "--background", *agents])
    assert result.exit_code != 0
    assert message in result.output
    assert called == []


@pytest.mark.parametrize(
    "running,requested,compatible",
    [
        ("all", "project", False),
        ("project", None, False),
        ("all", None, True),
        ("project", "project", True),
    ],
)
def test_foreground_server_checks_plane_before_reuse(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    running: str,
    requested: str | None,
    compatible: bool,
) -> None:
    from omnigent.host import local_server

    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text(f"4242\n8123\n{running}\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    if requested is None:
        monkeypatch.delenv("OMNIGENT_PLANE", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_PLANE", requested)
    stop = Mock()
    spawn = Mock()
    detach = Mock()
    monkeypatch.setattr(local_server, "stop_local_omnigent_server", stop)
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", stop)
    monkeypatch.setattr(local_server, "_spawn_local_server", spawn)
    monkeypatch.setattr("omnigent.cli._run_background_server", detach)

    result = CliRunner().invoke(cli, ["server"])

    if compatible:
        assert result.exit_code == 0, result.output
        assert "reusing it" in result.output
    else:
        assert result.exit_code != 0
        assert "Running server plane" in result.output
        assert "Stop the server" in result.output
        assert "reusing it" not in result.output
    stop.assert_not_called()
    spawn.assert_not_called()
    detach.assert_not_called()


@pytest.mark.parametrize("plane", ["session", "project"])
@pytest.mark.parametrize("command", [["server", "--background"], ["server", "start"]])
def test_background_server_refuses_non_all_planes(monkeypatch, plane, command):
    called = []
    monkeypatch.setenv("OMNIGENT_PLANE", plane)
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server", lambda: called.append("start")
    )
    monkeypatch.setattr("omnigent.cli.stop_local_omnigent_server", lambda: called.append("stop"))

    result = CliRunner().invoke(cli, command)

    assert result.exit_code != 0
    assert f"OMNIGENT_PLANE={plane}" in result.output
    assert "supported only for a foreground" in result.output
    assert called == []


@pytest.mark.parametrize("plane", ["session", "project"])
@pytest.mark.parametrize(
    "args",
    [
        ["--help", "server"],
        ["--version", "server"],
        ["--profiling", "server"],
        ["--debug", "server"],
        ["--log-to-stderr", "server"],
        ["server", "--help"],
    ],
)
def test_split_plane_refuses_root_eager_options(monkeypatch, plane, args):
    monkeypatch.setenv("OMNIGENT_PLANE", plane)
    calls = []
    for option in cli.params:
        if option.is_eager and option.name != "version":
            monkeypatch.setattr(
                option,
                "callback",
                lambda ctx, param, value: calls.append("option") if value else None,
            )
    monkeypatch.setattr(cli.commands["server"], "callback", lambda **kw: calls.append("server"))

    result = CliRunner().invoke(cli, args)

    if args == ["server", "--help"]:
        assert result.exit_code == 0, result.output
        assert "Usage:" in result.output
    else:
        assert result.exit_code != 0, result.output
        assert "supported only for a foreground" in result.output
    assert calls == []


@pytest.mark.parametrize("plane", ["all", "project", "session"])
@pytest.mark.parametrize(
    "args",
    [
        ["host"],
        ["host", "--server", "https://server.example.com"],
        ["usage"],
        ["session", "export", "--id", "session_test"],
        ["run"],
        ["server", "--background"],
        ["server", "stop"],
        ["server"],
        ["server", "--database-uri", "stop"],
    ],
)
def test_plane_is_checked_before_command_dispatch(monkeypatch, plane, args):
    from omnigent import cli as cli_module

    monkeypatch.setenv("OMNIGENT_PLANE", plane)
    calls = []
    command = cli.commands[args[0]]
    if args[:2] == ["session", "export"]:
        command = command.commands["export"]
    elif args[:2] == ["server", "stop"]:
        command = command.commands["stop"]
        monkeypatch.setattr(cli.commands["server"], "callback", lambda **kwargs: None)
    monkeypatch.setattr(command, "callback", lambda **kwargs: calls.append("command"))
    monkeypatch.setattr(
        cli_module, "_ensure_databricks_server_auth", lambda *a, **kw: calls.append("auth")
    )
    monkeypatch.setattr(cli_module, "ensure_local_omnigent_server", lambda: calls.append("spawn"))
    monkeypatch.setattr(cli_module, "stop_local_omnigent_server", lambda: calls.append("stop"))

    result = CliRunner().invoke(cli, args)

    foreground = args == ["server"] or args[:2] == ["server", "--database-uri"]
    if plane == "all" or foreground:
        assert result.exit_code == 0, result.output
        assert calls == ["command"]
    else:
        assert result.exit_code != 0
        assert "supported only for a foreground" in result.output
        assert calls == []
