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


@pytest.mark.parametrize("drain_s", [0.0, 5.0, 20.0])
def test_pair_shutdown_covers_application_drain(drain_s):
    # The process deadline must cover lifespan work after uvicorn's separate connection drain.
    from omnigent.host.local_server import _STOP_GRACE_S
    from omnigent.planes.supervisor import shutdown_grace
    from omnigent.server.graceful_shutdown import SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S

    assert shutdown_grace(drain_s) >= (
        drain_s + SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S + _STOP_GRACE_S
    )


@pytest.mark.parametrize("extra_byte", [False, True])
def test_plane_socket_path_length_boundary(extra_byte):
    # Unix sockets count encoded bytes, so a valid data directory can still exceed the limit.
    import os
    import sys

    from omnigent.planes.supervisor import validate_socket_paths

    limit = 104 if sys.platform == "darwin" else 108
    root = Path("/é" + "x" * (limit - len(os.fsencode("/é/plane-project.sock")) - 1))
    if extra_byte:
        with pytest.raises(ClickException, match="shorter OMNIGENT_DATA_DIR"):
            validate_socket_paths(Path(str(root) + "x"))
    else:
        validate_socket_paths(root)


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


@pytest.mark.parametrize(
    "args",
    [
        ["--plane", "unknown"],
        ["--plane", "project", "--agent"],
    ],
)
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
    monkeypatch.setenv("OMNIGENT_PLANE_TOKEN", "inherited-private-token")
    monkeypatch.setenv("OMNIGENT_PLANE_INTERNAL_SOCKET", str(tmp_path / "unexpected-session.sock"))
    monkeypatch.setenv("OMNIGENT_PLANE_PROJECT_SOCKET", str(tmp_path / "unexpected-project.sock"))
    monkeypatch.setattr("omnigent.cli._default_db_uri", lambda: db_uri)
    monkeypatch.setattr(
        "omnigent.cli._default_artifact_location", lambda: str(tmp_path / "artifacts")
    )
    monkeypatch.setattr(local_server, "pick_local_port", lambda port: 0)
    lookup = Mock(return_value=None)
    register = Mock()
    clear = Mock()
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lookup)
    monkeypatch.setattr(local_server, "register_local_server", register)
    monkeypatch.setattr(local_server, "clear_local_server_record", clear)
    held_ports = []
    run = Mock(
        side_effect=lambda sockets=(): held_ports.extend(s.getsockname()[1] for s in sockets)
    )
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
        from starlette.testclient import TestClient

        client = TestClient(apps[0])
        assert (
            client.post(
                "/internal/v1/sessions/missing/turns",
                json={},
                headers={"X-Omnigent-Plane-Token": "inherited-private-token"},
            ).status_code
            == 404
        )
        client.close()
        if plane in (None, "all"):
            lookup.assert_called_once()
            assert len(held_ports) == 1
            register.assert_called_once_with(held_ports[0])
            clear.assert_called_once()
        else:
            lookup.assert_not_called()
            register.assert_not_called()
            clear.assert_not_called()
    finally:
        for app in apps:
            if app.state.factory is not None:
                app.state.factory.close()


@pytest.mark.parametrize("plane", ["session", "project"])
def test_plane_commands_keep_config_credentials_private(tmp_path: Path, plane: str) -> None:
    # Resolved settings must survive both child commands without exposing file-only secrets in ps.
    from omnigent.cli import _load_config
    from omnigent.planes.supervisor import child_command

    config = tmp_path / "private.yaml"
    import yaml
    from sqlalchemy.engine import URL

    settings_from_file = {
        key: URL.create(
            "postgresql",
            username="fixture-user",
            password="config-only-secret",
            host="example.invalid",
            database=database,
        ).render_as_string(hide_password=False)
        for key, database in (
            ("database_uri", "main"),
            ("conversation_database_uri", "conversations"),
        )
    }
    config.write_text(yaml.safe_dump(settings_from_file))
    settings = _load_config(str(config))
    argv, env = child_command(
        plane,
        [
            "--database-uri",
            settings["database_uri"],
            "--conversation-database-uri",
            settings["conversation_database_uri"],
            "--config",
            str(config),
        ],
        {},
    )
    assert "config-only-secret" not in " ".join(argv)
    assert all(value not in " ".join(argv) for value in settings.values())
    assert env["OMNIGENT_DATABASE_URI"] == settings["database_uri"]
    assert env["OMNIGENT_CONVERSATION_DATABASE_URI"] == settings["conversation_database_uri"]


@pytest.mark.posix_only
@pytest.mark.parametrize(
    "case",
    [
        "loopback",
        "non-loopback",
        "dedicated-record",
        "stopping",
        "clock-shift",
        "runner-token-replaced",
        "explicit-port",
        "explicit-database",
        "explicit-artifact",
    ],
)
def test_identical_base_path_invocation_reuses_recorded_pair(tmp_path, monkeypatch, case):
    # Health permits canonical foreground reuse; adoption also verifies the runtime signature.
    import contextlib
    import fcntl
    import os

    import httpx
    import yaml

    from omnigent.host import local_server
    from omnigent.planes.supervisor import _identity

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy")
    monkeypatch.delenv("OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD", raising=False)
    for variable in (
        "OMNIGENT_AUTH_PROVIDER",
        "OMNIGENT_AUTH_ENABLED",
        "OMNIGENT_LOCAL_SINGLE_USER",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", raising=False)
    if case == "runner-token-replaced":
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "runner-policy-before")
    host = "0.0.0.0" if case == "non-loopback" else "127.0.0.1"
    if host == "0.0.0.0":
        monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
    config = tmp_path / "server.yaml"
    settings = {
        "sandbox": {"provider": "e2b", "server_url": "https://example.test", "shutdown_drain_s": 5}
    }
    config.write_text(yaml.safe_dump(settings))
    arguments = [
        "--two-process",
        "--host",
        host,
        "--config",
        str(config),
        "--base-path",
        "/proxy",
        "--no-open",
    ]
    runtime_signature = local_server.server_config_signature(two_process=True)
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH")
    if case == "runner-token-replaced":
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "runner-policy-after")
    health = httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    with contextlib.ExitStack() as stack:
        identity = _identity(os.getpid())
        (tmp_path / "plane-pair.json").write_text(
            json.dumps(
                {
                    "ready": True,
                    "stopping": case == "stopping",
                    "runtime_signature": runtime_signature,
                    **(
                        {"local_signature": runtime_signature}
                        if case != "dedicated-record"
                        else {}
                    ),
                    "url": "http://127.0.0.1:9100",
                    "parent": identity,
                    "children": [identity, identity],
                }
            )
        )
        if case == "clock-shift":
            import sys

            if not sys.platform.startswith("linux"):
                pytest.skip("Boot-time reader adjustment is Linux-only")
            import psutil._pslinux as pslinux

            original_boot_time = pslinux.boot_time
            monkeypatch.setattr(pslinux, "boot_time", lambda: original_boot_time() - 3600)
        lock = stack.enter_context((tmp_path / "plane-pair.lock").open("w"))
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        client = stack.enter_context(httpx.Client(transport=health))

        def health_request(url, **kwargs):
            kwargs.pop("trust_env", None)
            return client.get(url, **kwargs)

        monkeypatch.setattr(httpx, "get", health_request)
        monkeypatch.setattr(
            httpx,
            "HTTPTransport",
            lambda **kwargs: httpx.MockTransport(lambda request: httpx.Response(401)),
        )
        extra = {
            "explicit-port": ["--port", "9101"],
            "explicit-database": ["--database-uri", "sqlite:///other.db"],
            "explicit-artifact": ["--artifact-location", str(tmp_path / "other-artifacts")],
        }.get(case, [])
        arguments.extend(extra)
        before = (tmp_path / "plane-pair.json").read_text()
        result = CliRunner().invoke(cli, ["server", *arguments])
        if case in {"stopping", "non-loopback", "dedicated-record"} or case.startswith(
            "explicit-"
        ):
            assert result.exit_code != 0, result.output
            assert "reusing" not in result.output
            assert ("stopping" if case == "stopping" else "already running") in result.output
        else:
            assert result.exit_code == 0, result.output
            assert "reusing" in result.output
    stored = (tmp_path / "plane-pair.json").read_text()
    assert stored == before
    assert "runner-policy-before" not in stored and "runner-policy-after" not in stored
    assert (
        "runner-policy-before" not in result.output and "runner-policy-after" not in result.output
    )


@pytest.mark.parametrize(
    "case",
    ["environment-config", "foreground-config-parity", "ipv6-cli-bare", "ipv6-cli-bracketed"],
)
def test_pair_configuration_resolution(tmp_path, monkeypatch, db_uri, case):
    # Child arguments must preserve resolved settings without a live server or process grid.
    import contextlib
    import os

    import yaml

    from omnigent.cli import _resolve_server_configuration

    host = (
        "[::1]"
        if case == "ipv6-cli-bracketed"
        else "::1"
        if case == "ipv6-cli-bare"
        else "127.0.0.1"
    )
    if case.startswith("ipv6-cli-"):
        monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")
        monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
        monkeypatch.setenv("OMNIGENT_ACCOUNTS_COOKIE_SECRET", "ab" * 32)
        monkeypatch.setenv("OMNIGENT_ACCOUNTS_BASE_URL", "http://[::1]:6767")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)
    config = tmp_path / "server.yaml"
    settings = {
        "sandbox": {"provider": "e2b", "server_url": "https://example.test", "shutdown_drain_s": 5}
    }
    config.write_text(yaml.safe_dump(settings))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "user"))
    user = tmp_path / "user" / "config.yaml"
    user.parent.mkdir()
    user.write_text("admins: [global-admin]\n")
    if case == "foreground-config-parity" or case.startswith("ipv6-cli-"):
        monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
        data_config = tmp_path / "config.yaml"
        data_config.write_text("admins: [server-admin]\n")
        monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
        import uvicorn.server

        from omnigent.planes import supervisor
        from omnigent.server import app as app_module

        # Intercept startup after real CLI resolution; no listener serves or runner starts.
        configurations = []
        apps = []
        original_create_app = app_module.create_app

        def observe_app(**kwargs):
            app = original_create_app(**kwargs)
            apps.append(app)
            configurations.append(
                {
                    name: kwargs[name]
                    for name in (
                        "server_config",
                        "admins",
                        "allowed_domains",
                        "policy_modules",
                        "sandbox_config",
                    )
                }
            )
            return app

        def observe_pair(lease, *, arguments, **kwargs):
            # Resolve the actual child arguments emitted by the supervised CLI branch.
            duplicate = os.dup(kwargs["listener"].fileno())
            try:
                child = CliRunner().invoke(
                    cli,
                    [
                        "server",
                        *arguments,
                        "--plane",
                        "session",
                        "--listen-fd",
                        str(duplicate),
                    ],
                )
                assert child.exit_code == 0, child.output
            finally:
                with contextlib.suppress(OSError):
                    os.close(duplicate)

        monkeypatch.setattr(app_module, "create_app", observe_app)
        monkeypatch.setattr(supervisor, "run_pair", observe_pair)
        monkeypatch.setattr(uvicorn.server.Server, "run", lambda *args, **kwargs: None)
        try:
            for flags in ([], ["--two-process"]):
                monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
                result = CliRunner().invoke(
                    cli,
                    [
                        "server",
                        "--host",
                        host,
                        "--no-open",
                        "--port",
                        "0",
                        "--database-uri",
                        db_uri,
                        "--artifact-location",
                        str(tmp_path / "artifacts"),
                        *flags,
                    ],
                )
                assert result.exit_code == 0, result.output
            assert len(configurations) == 2
            assert configurations[0] == configurations[1]
            assert configurations[1] == {
                "server_config": {"admins": ["server-admin"]},
                "admins": [],
                "allowed_domains": [],
                "policy_modules": None,
                "sandbox_config": None,
            }
        finally:
            for app in apps:
                if app.state.factory is not None:
                    app.state.factory.close()
        return
    monkeypatch.setenv("OMNIGENT_CONFIG", str(config))
    resolved = _resolve_server_configuration(None, None, None, None)
    assert resolved["server_config"] == settings
    assert resolved["cfg"] == {} and resolved["config_path"] is None
    assert os.environ["OMNIGENT_CONFIG"] == str(config)
    return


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
        lambda **kwargs: LocalServerStartup(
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


@pytest.mark.parametrize("listen_fd", [None, -1])
def test_server_background_rejects_a_memory_backend_it_would_ignore(monkeypatch, listen_fd):
    # Background mode ignores listener descriptors, but still refuses unsupported memory flags.
    arguments = ["server", "--background", "--memory-backend", "hindsight"]
    spawned = []
    monkeypatch.setattr(
        "omnigent.cli.ensure_local_omnigent_server", lambda **kwargs: spawned.append(True)
    )
    if listen_fd is not None:
        arguments += ["--listen-fd", str(listen_fd)]
    result = CliRunner().invoke(cli, arguments)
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

    def _fake_ensure(*, two_process: bool = False) -> LocalServerStartup:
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
        lambda **kwargs: LocalServerStartup(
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
        lambda **kwargs: LocalServerStartup(
            url="http://127.0.0.1:8123", spawned=False, log_path=None
        ),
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
        lambda **kwargs: LocalServerStartup(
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
        lambda **kwargs: LocalServerStartup(
            url="http://127.0.0.1:8123", spawned=False, log_path=None
        ),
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


@pytest.mark.parametrize("outcome", ["served", "startup_failure"])
def test_foreground_server_pauses_gc_for_startup_and_always_restores_it(
    monkeypatch, tmp_path, db_uri, outcome
):
    import gc

    import uvicorn.server

    from omnigent.host import local_server
    from omnigent.server import app as app_module
    from omnigent.server import startup_gc
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    SqlAlchemyConversationStore(db_uri)
    monkeypatch.setattr(startup_gc, "_paused", False)
    monkeypatch.setattr("omnigent.cli._default_db_uri", lambda: db_uri)
    monkeypatch.setattr(
        "omnigent.cli._default_artifact_location", lambda: str(tmp_path / "artifacts")
    )
    monkeypatch.setattr(local_server, "pick_local_port", lambda port: 0)
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", Mock(return_value=None))
    monkeypatch.setattr(local_server, "register_local_server", Mock())
    monkeypatch.setattr(local_server, "clear_local_server_record", Mock())
    monkeypatch.setattr("omnigent.cli._server_uvicorn_log_config", lambda path: None)
    states = []
    monkeypatch.setattr(
        uvicorn.server.Server, "run", lambda self, sockets=(): states.append(gc.isenabled())
    )
    original = app_module.create_app
    apps = []

    def build(**kwargs):
        states.append(gc.isenabled())
        if outcome == "startup_failure":
            raise RuntimeError("startup failed")
        apps.append(original(**kwargs))
        return apps[-1]

    monkeypatch.setattr(app_module, "create_app", build)
    gc.enable()
    try:
        result = CliRunner().invoke(cli, ["server", "--no-open"])
        assert states[0] is False, "the collector ran while the server built its startup heap"
        assert (result.exit_code == 0) == (outcome == "served"), result.output
        assert gc.isenabled(), "a finished or failed boot left the collector off"
    finally:
        gc.enable()
        for built in apps:
            if built.state.factory is not None:
                built.state.factory.close()
