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
        "agent",
        "memory",
        "timeout",
        "auto-open",
        "config-path",
        "database",
        "conversations",
        "artifacts",
        "drain",
        "stopping",
        "bad-key",
        "unreadable-key",
        "missing-key",
        "admin-password",
        "clock-shift",
        "background-equivalent",
        "background-config-differs",
        "yaml-keys",
        "adopt-missing-key",
        "adopt-bad-record",
        "adopt-runner-token",
        "public-key",
        "runner-token-replaced",
        "runner-token-added",
        "runner-token-removed",
        "auth-header",
        "runner-token-empty",
        "ambient-provider",
        "environment-config",
        "foreground-config-parity",
        "proxy-trust",
        "proxy-default",
        "adopt-proxy-trust",
        "sharing-mode",
        "future-setting",
        "runner-shell",
        "cwd-agent",
        "cwd-database",
        "cwd-conversations",
        "cwd-artifacts",
        "cwd-equivalent",
        "ipv6-signature-bare",
        "ipv6-signature-bracketed",
        "ipv6-cli-bare",
        "ipv6-cli-bracketed",
    ],
)
def test_identical_base_path_invocation_reuses_recorded_pair(
    tmp_path, monkeypatch, caplog, case, db_uri
):
    # A held lease guards the whole effective-config boundary without booting another server.
    import contextlib
    import fcntl
    import os

    import httpx
    import yaml

    from omnigent.cli import _apply_bind_auth_defaults, _resolve_server_configuration
    from omnigent.host.local_server import server_config_signature
    from omnigent.planes.supervisor import _identity, policy_signature, signature

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy")
    monkeypatch.delenv("OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD", raising=False)
    auth_vars = ("OMNIGENT_AUTH_PROVIDER", "OMNIGENT_AUTH_ENABLED", "OMNIGENT_LOCAL_SINGLE_USER")
    for variable in auth_vars:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("OMNIGENT_SHARING_MODE", raising=False)
    monkeypatch.delenv("OMNIGENT_EXAMPLE_SETTING", raising=False)
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    if case == "proxy-default":
        monkeypatch.delenv("FORWARDED_ALLOW_IPS")
    launch_context = {
        "OMNIGENT_PLANE": "session",
        "OMNIGENT_PLANE_TEST_CONTEXT": "plane",
        "OMNIGENT_RUNNER_ID": "original-runner",
        "OMNIGENT_TERMINAL_ID": "terminal",
        "OMNIGENT_HARNESS_ZYGOTE_FORKED": "1",
        "OMNIGENT_LAUNCHER_PARENT_PID": "123",
        "OMNIGENT_HOST_DAEMON_CONFIG_SIG": "daemon-signature",
        "OMNIGENT_USER_ID": "caller",
        "OMNIGENT_SESSION_ID": "session",
        "OMNIGENT_CLIENT_SURFACE": "runner-shell",
        "OMNIGENT_POLICY_URL": "http://runner",
        "OMNIGENT_POLICY_HEADERS": "{}",
        "OMNIGENT_RELAY_FILE": "/tmp/relay",
        "OMNIGENT_INFERENCE_CONFIG": "/tmp/inference",
        "OMNIGENT_STARTUP_CONTEXT": "launch",
    }
    if case == "runner-shell":
        for name, value in launch_context.items():
            monkeypatch.setenv(name, value)
    monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", raising=False)
    if case in {"runner-token-replaced", "runner-token-removed"}:
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "runner-policy-before")
    host = "0.0.0.0" if case == "non-loopback" else "127.0.0.1"
    if case.startswith("ipv6-"):
        host = "[::1]" if case.endswith("bracketed") else "::1"
        monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")
        monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
        monkeypatch.setenv("OMNIGENT_ACCOUNTS_COOKIE_SECRET", "ab" * 32)
        monkeypatch.setenv("OMNIGENT_ACCOUNTS_BASE_URL", "http://[::1]:6767")
    if host == "0.0.0.0":
        monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
    if case in {"background-equivalent", "background-config-differs"}:
        monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
        from omnigent.host import local_server

        monkeypatch.setattr(
            local_server, "_LOCAL_SERVER_BASE_PATH_PATH", tmp_path / "local_server.base_path"
        )
        (tmp_path / "local_server.base_path").write_text("/proxy")
    config = tmp_path / (
        "config.yaml"
        if case in {"background-equivalent", "background-config-differs"}
        else "server.yaml"
    )
    settings = {
        "sandbox": {"provider": "e2b", "server_url": "https://example.test", "shutdown_drain_s": 5}
    }
    if case == "background-equivalent":
        settings = {}  # Only invocations with the same effective config can reuse.
    if case == "yaml-keys":
        settings[True] = "valid YAML boolean key"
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
    if case.startswith("ipv6-signature-"):
        # Accounts policy parses the listener authority while comparing the configured base URL.
        effective = _resolve_server_configuration(str(config), None, None, None)
        with cli.commands["server"].make_context("server", list(arguments)) as ctx:
            assert signature(ctx.params, configuration=effective).startswith("hmac-sha256:")
        return
    if case.startswith("cwd-"):
        monkeypatch.setenv("OMNIGENT_PLANE_LOCAL_PAIR", "1")
        for directory in ("a", "b"):
            bundle = tmp_path / directory / "x"
            bundle.mkdir(parents=True)
            (bundle / "config.yaml").write_text(
                f"spec_version: 1\nname: {directory}\n"
                "executor:\n  type: omnigent\n  config:\n    harness: claude-sdk\n"
            )
            from omnigent.spec import load

            assert load(bundle).name == directory
        monkeypatch.chdir(tmp_path / "a")
        arguments += {
            "cwd-agent": ["--agent", "./x"],
            "cwd-database": ["--database-uri", "sqlite:///relative.db"],
            "cwd-conversations": ["--conversation-database-uri", "sqlite:///relative.db"],
            "cwd-artifacts": ["--artifact-location", "./artifacts"],
            "cwd-equivalent": ["--agent", str(tmp_path / "a" / "x")],
        }[case]
    if case in {"environment-config", "foreground-config-parity"} or case.startswith("ipv6-cli-"):
        monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "user"))
        user = tmp_path / "user" / "config.yaml"
        user.parent.mkdir()
        user.write_text("admins: [global-admin]\n")
        if case == "foreground-config-parity" or case.startswith("ipv6-cli-"):
            monkeypatch.delenv("OMNIGENT_CONFIG", raising=False)
            data_config = tmp_path / "config.yaml"
            data_config.write_text("admins: [server-admin]\n")
            monkeypatch.setenv(
                "OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials")
            )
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
    with cli.commands["server"].make_context("server", list(arguments)) as ctx:
        effective = _resolve_server_configuration(
            ctx.params["config_path"],
            ctx.params["database_uri"],
            ctx.params["conversation_database_uri"],
            ctx.params["artifact_location"],
        )
    if case in {"background-equivalent", "background-config-differs"}:
        arguments.remove("--no-open")
        arguments += [
            "--port",
            "9100",
            "--database-uri",
            effective["database_uri"],
            "--artifact-location",
            effective["artifact_location"],
        ]
    _apply_bind_auth_defaults(host)
    if case == "non-loopback":
        from omnigent.server.accounts_secret import load_or_generate_cookie_secret

        monkeypatch.setenv(
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET",
            load_or_generate_cookie_secret(effective["artifact_location"]),
        )
    with cli.commands["server"].make_context("server", list(arguments)) as ctx:
        recorded_signature = signature(
            ctx.params, configuration=effective, local_server=host != "0.0.0.0"
        )
    recorded_policy = policy_signature(
        tmp_path, local_server=host != "0.0.0.0", url="http://127.0.0.1:9100"
    )
    runtime_signature = server_config_signature(two_process=True)
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH")
    for variable in auth_vars:
        monkeypatch.delenv(variable, raising=False)
    changed = case not in {
        "loopback",
        "non-loopback",
        "clock-shift",
        "background-equivalent",
        "yaml-keys",
        "runner-token-empty",
        "ambient-provider",
        "proxy-default",
        "runner-shell",
        "cwd-equivalent",
    }
    if case in {"background-equivalent", "background-config-differs"}:
        arguments = ["--two-process"]
    if case in {"agent", "memory", "timeout"}:
        arguments += {
            "agent": ["--agent", str(tmp_path)],
            "memory": ["--memory-backend", "hindsight"],
            "timeout": ["--execution-timeout", "50"],
        }[case]
    elif case == "auto-open":
        arguments.remove("--no-open")
    elif case == "config-path":
        other = tmp_path / "other.yaml"
        other.write_text(config.read_text() + "\nexecution_timeout: 50\n")
        arguments[arguments.index(str(config))] = str(other)
    elif case in {"database", "conversations", "artifacts", "drain"}:
        if case == "drain":
            settings["sandbox"]["shutdown_drain_s"] = 20
        else:
            field = {
                "database": "database_uri",
                "conversations": "conversation_database_uri",
                "artifacts": "artifact_location",
            }[case]
            settings[field] = (
                str(tmp_path / "different") if case == "artifacts" else "sqlite:///different.db"
            )
        config.write_text(yaml.safe_dump(settings))
    elif case == "bad-key":
        (tmp_path / "plane-signature.key").write_bytes(b"malformed")
    elif case == "unreadable-key":
        (tmp_path / "plane-signature.key").chmod(0)
    elif case == "missing-key":
        (tmp_path / "plane-signature.key").unlink()
    elif case in {"runner-token-replaced", "runner-token-added"}:
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "runner-policy-after")
    elif case == "runner-token-removed":
        monkeypatch.delenv("OMNIGENT_RUNNER_TUNNEL_TOKEN")
    elif case == "runner-token-empty":
        monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "")
    elif case == "runner-shell":
        for name in launch_context:
            monkeypatch.delenv(name)
    elif case == "sharing-mode":
        monkeypatch.setenv("OMNIGENT_SHARING_MODE", "private")
    elif case == "future-setting":
        monkeypatch.setenv("OMNIGENT_EXAMPLE_SETTING", "new-server-policy")
    elif case in {"proxy-trust", "proxy-default"}:
        monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
    elif case == "auth-header":
        monkeypatch.setenv("OMNIGENT_AUTH_HEADER", "X-Other-Principal")
    elif case == "ambient-provider":
        monkeypatch.setenv("OPENAI_API_KEY", "unrelated-provider-value")
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "unrelated-profile")
    elif case == "public-key":
        (tmp_path / "plane-signature.key").chmod(0o644)
    elif case == "admin-password":
        arguments += ["--admin-password", "test-bootstrap-value"]
    health = httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    with contextlib.ExitStack() as stack:
        identity = _identity(os.getpid())
        (tmp_path / "plane-pair.json").write_text(
            json.dumps(
                {
                    "ready": True,
                    "stopping": case == "stopping",
                    "signature": recorded_signature,
                    "policy_signature": recorded_policy,
                    "runtime_signature": runtime_signature,
                    "local_signature": runtime_signature,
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
        if case.startswith("adopt-"):
            from omnigent.planes.supervisor import adoptable

            monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy")
            if case == "adopt-missing-key":
                (tmp_path / "plane-signature.key").unlink()
                assert adoptable(tmp_path) is None
                assert not (tmp_path / "plane-signature.key").exists()
                assert "not adoptable" in caplog.text
            elif case in {"adopt-runner-token", "adopt-proxy-trust"}:
                assert adoptable(tmp_path) == "http://127.0.0.1:9100"
                if case == "adopt-proxy-trust":
                    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "127.0.0.1")
                else:
                    monkeypatch.setenv("OMNIGENT_RUNNER_TUNNEL_TOKEN", "changed-adoption-policy")
                assert adoptable(tmp_path) is None
                assert "policy differs" in caplog.text
            else:
                (tmp_path / "plane-pair.json").write_text("invalid JSON")
                assert adoptable(tmp_path) is None
                assert "not adoptable" in caplog.text
            return
        if case.startswith("cwd-"):
            monkeypatch.chdir(tmp_path / "b")
        result = CliRunner().invoke(cli, ["server", *arguments])
        if changed:
            assert result.exit_code != 0, result.output
            assert "reusing" not in result.output
            assert (
                "stopping"
                if case == "stopping"
                else "key"
                if case in {"bad-key", "unreadable-key", "missing-key", "public-key"}
                else "already running"
            ) in result.output
            if case not in {"stopping", "bad-key", "unreadable-key", "missing-key", "public-key"}:
                assert (
                    "different settings" in result.output
                    and "omnigent server stop" in result.output
                )
        else:
            assert result.exit_code == 0, result.output
            assert "reusing" in result.output
    stored = (tmp_path / "plane-pair.json").read_text()
    assert "runner-policy-before" not in stored and "runner-policy-after" not in stored
    assert "test-bootstrap-value" not in stored
    assert (
        "runner-policy-before" not in result.output and "runner-policy-after" not in result.output
    )
    if case == "missing-key":
        assert not (tmp_path / "plane-signature.key").exists()
    if case not in {"bad-key", "unreadable-key", "missing-key", "public-key"}:
        key = tmp_path / "plane-signature.key"
        assert len(key.read_bytes()) == 32
        assert key.stat().st_mode & 0o777 == 0o600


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


@pytest.mark.parametrize("listen_fd", [None, -1])
def test_server_background_rejects_a_memory_backend_it_would_ignore(monkeypatch, listen_fd):
    # Background mode ignores listener descriptors, but still refuses unsupported memory flags.
    arguments = ["server", "--background", "--memory-backend", "hindsight"]
    spawned = []
    monkeypatch.setattr("omnigent.cli.ensure_local_omnigent_server", lambda: spawned.append(True))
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
