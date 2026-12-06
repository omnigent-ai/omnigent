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


@pytest.mark.parametrize("plane", ["project", "session"])
@pytest.mark.parametrize("order", ["plane-first", "background-first", "alias"])
def test_split_plane_background_refuses_before_dispatch(monkeypatch, plane, order):
    spawn = Mock()
    monkeypatch.setattr("omnigent.cli._run_background_server", spawn)
    options = ["--plane", plane, "--background"]
    if order == "background-first":
        options = ["--background", "--plane", plane]
    elif order == "alias":
        options = ["--plane", plane, "start"]
    result = CliRunner().invoke(cli, ["server", *options])
    assert result.exit_code != 0
    assert "foreground" in result.output
    spawn.assert_not_called()


@pytest.mark.parametrize("args", [["--plane", "unknown"], ["--plane", "project", "--agent"]])
def test_server_plane_rejects_invalid_input(monkeypatch, tmp_path, args):
    spawn = Mock()
    monkeypatch.setattr("omnigent.cli._run_background_server", spawn)
    if args[-1] == "--agent":
        args = [*args, str(tmp_path)]
    result = CliRunner().invoke(cli, ["server", *args])
    assert result.exit_code != 0
    assert ("Invalid value" if "unknown" in args else "Agent registration") in result.output
    spawn.assert_not_called()


@pytest.mark.parametrize("plane", [None, "all", "project", "session"])
def test_foreground_plane_is_explicit_and_not_advertised(monkeypatch, tmp_path, db_uri, plane):
    import uvicorn.server

    from omnigent.host import local_server
    from omnigent.server import app as app_module
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    SqlAlchemyConversationStore(db_uri)  # Prepare the database as an all server would.

    monkeypatch.setenv("OMNIGENT_PLANE", "project")  # Obsolete configuration has no effect.
    monkeypatch.setattr("omnigent.cli._default_db_uri", lambda: db_uri)
    monkeypatch.setattr(
        "omnigent.cli._default_artifact_location", lambda: str(tmp_path / "artifacts")
    )
    monkeypatch.setattr(local_server, "pick_local_port", lambda port: port)
    lookup = Mock(return_value=None)
    register = Mock()
    clear = Mock()
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lookup)
    monkeypatch.setattr(local_server, "register_local_server", register)
    monkeypatch.setattr(local_server, "clear_local_server_record", clear)
    run = Mock()
    monkeypatch.setattr(uvicorn.server.Server, "run", run)
    monkeypatch.setattr("omnigent.cli._server_uvicorn_log_config", lambda path: None)
    apps = []
    original = app_module.create_app

    def build(**kwargs):
        assert kwargs["plane"] == (plane or "all")
        app = original(**kwargs)
        apps.append(app)
        return app

    monkeypatch.setattr(app_module, "create_app", build)
    try:
        result = CliRunner().invoke(
            cli, ["server", "--no-open", *(["--plane", plane] if plane else [])]
        )
        assert result.exit_code == 0, result.output
        run.assert_called_once()
        assert len(apps) == 1
        if plane in (None, "all"):
            lookup.assert_called_once()
            register.assert_called_once()
            clear.assert_called_once()
        else:
            lookup.assert_not_called()
            register.assert_not_called()
            clear.assert_not_called()
    finally:
        for app in apps:
            if app.state.factory is not None:
                app.state.factory.close()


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
        "https_url": None,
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


def test_server_plane_is_hidden_from_help() -> None:
    result = CliRunner().invoke(cli, ["server", "--help"])

    assert result.exit_code == 0, result.output
    assert "--plane" not in result.output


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


def test_server_status_reports_the_https_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server started with ``start --https`` shows its browser origin."""
    monkeypatch.setattr(
        "omnigent.cli.local_server_status",
        lambda: LocalServerInfo(
            running=True,
            pid=4321,
            port=6767,
            url="http://127.0.0.1:6767",
            https_url="https://127.0.0.1:6768",
        ),
    )
    monkeypatch.setattr("omnigent.cli._find_daemon_record", lambda target: None)
    monkeypatch.setattr(
        "omnigent.cli._fetch_session_pages",
        lambda **kwargs: _SessionPagesResult(sessions=[], error=None),
    )

    text = CliRunner().invoke(cli, ["server", "status"])
    assert text.exit_code == 0, text.output
    assert "web (HTTPS, HTTP/2): https://127.0.0.1:6768" in text.output

    as_json = CliRunner().invoke(cli, ["server", "status", "--json"])
    assert json.loads(as_json.output)["https_url"] == "https://127.0.0.1:6768"


@pytest.mark.parametrize(
    ("flags", "expected"), [(["--https"], "1"), (["--no-https"], "0"), ([], None)]
)
def test_start_https_flag_sets_the_local_opinion(
    monkeypatch: pytest.MonkeyPatch, flags: list[str], expected: str | None
) -> None:
    """The flag reaches the daemon and server spawn through the environment;
    without one, no opinion is set and the running server's choice holds."""
    monkeypatch.setenv("OMNIGENT_LOCAL_HTTPS", "")
    monkeypatch.delenv("OMNIGENT_LOCAL_HTTPS")
    monkeypatch.setattr("omnigent.cli._resolve_host_server", lambda server: None)
    seen: list[str | None] = []

    def _fake_background_host(server: str | None, **_kwargs: object) -> None:
        import os

        seen.append(os.environ.get("OMNIGENT_LOCAL_HTTPS"))

    monkeypatch.setattr("omnigent.cli._run_background_host", _fake_background_host)

    result = CliRunner().invoke(cli, ["start", *flags, "--no-open"])

    assert result.exit_code == 0, result.output
    assert seen == [expected]


def test_start_https_rejects_a_remote_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "omnigent.cli._resolve_host_server", lambda server: "https://omnigent.example.com"
    )

    def _must_not_start(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("started a host for a rejected flag")

    monkeypatch.setattr("omnigent.cli._run_background_host", _must_not_start)

    result = CliRunner().invoke(cli, ["start", "--https", "--no-open"])

    assert result.exit_code == 2
    assert "applies to the local server only" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--https-port", "6768", "--background"], "start --https"),
        (["--https-port", "6768", "--host", "0.0.0.0"], "localhost only"),
    ],
)
def test_server_https_port_rejects_unservable_combinations(args: list[str], message: str) -> None:
    result = CliRunner().invoke(cli, ["server", *args])

    assert result.exit_code == 2
    assert message in result.output


def test_host_report_names_the_https_origin_and_trust_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.cli import _echo_local_https_fields
    from omnigent.host import local_https, local_server

    monkeypatch.setattr(local_server, "local_server_https_port", lambda url: 6768)
    monkeypatch.setattr(local_server, "local_server_base_path", lambda url: "")
    trusted = [False]
    monkeypatch.setattr(local_https, "authority_marked_trusted", lambda: trusted[0])
    runner = CliRunner()

    with runner.isolation() as (out, _err, _in):
        _echo_local_https_fields("http://127.0.0.1:6767")
    untrusted_output = out.getvalue().decode()
    assert "web:    https://127.0.0.1:6768" in untrusted_output
    assert "https trust" in untrusted_output

    trusted[0] = True
    with runner.isolation() as (out, _err, _in):
        _echo_local_https_fields("http://127.0.0.1:6767")
    assert "https trust" not in out.getvalue().decode()


def test_https_trust_command_reports_the_certificate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.host import local_https

    ca = tmp_path / "tls" / "ca.pem"
    monkeypatch.setattr(
        local_https,
        "trust_local_authority",
        lambda: local_https.LocalCertificate(
            ca_cert_path=ca, cert_path=tmp_path / "leaf.pem", key_path=tmp_path / "key.pem"
        ),
    )

    result = CliRunner().invoke(cli, ["https", "trust"])

    assert result.exit_code == 0, result.output
    assert "Trusted the Omnigent local certificate authority." in result.output
    assert "ca.pem" in result.output


@pytest.mark.parametrize(
    ("https_port", "base_path", "expected"),
    [
        (None, "", "http://127.0.0.1:6767"),
        (6768, "", "https://127.0.0.1:6768"),
        (6768, "/proxy/6767", "https://127.0.0.1:6768/proxy/6767"),
    ],
)
def test_host_web_ui_origin_prefers_the_https_listener(
    monkeypatch: pytest.MonkeyPatch, https_port: int | None, base_path: str, expected: str
) -> None:
    from omnigent.cli import _host_web_ui_origin
    from omnigent.host import local_server

    monkeypatch.setattr(local_server, "local_server_https_port", lambda url: https_port)
    monkeypatch.setattr(local_server, "local_server_base_path", lambda url: base_path)

    assert _host_web_ui_origin("http://127.0.0.1:6767") == expected
