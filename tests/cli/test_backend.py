"""Tests for the daemon-backed server resolution in the CLI.

Under the daemon model every ``run`` / ``claude`` invocation
ensures the host daemon and targets either the given ``--server`` URL or
a daemon-started local Omnigent server. Covers ``_ensure_host_daemon`` (local vs
remote spawn + reuse), ``_ensure_backend`` (the single resolver), and
``_discover_local_server_url`` (the CLI-side handshake), plus the command
wiring that routes ``--server`` through them.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import click
import pytest
from click.testing import CliRunner
from rich.console import Console

# Import the daemon's module chain eagerly: ``_ensure_host_daemon`` imports
# ``omnigent.host.connect`` lazily, and the daemon-spawn tests below patch
# the process-wide ``subprocess.Popen``. Running that import for the first
# time *while* Popen is patched would evaluate ``subprocess.Popen[...]``
# generic aliases in the import chain against the stub (not subscriptable).
import omnigent.host.connect
from omnigent import cli
from omnigent.cli import (
    _build_host_daemon_env,
    _discover_local_server_url,
    _ensure_backend,
    _ensure_host_daemon,
    _resolve_attach_server,
    _resolve_host_server,
)
from omnigent.cli import (
    cli as cli_group,
)
from omnigent.host.local_server import LocalServerStartup
from omnigent.server_rejection import BAN_DETAIL, rejection_of
from omnigent.telemetry.request_headers import client_user_agent


@pytest.fixture(autouse=True)
def _stable_current_host_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep daemon-reuse tests independent of the developer's real config."""
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: "host_abc")


class _Proc:
    """Subprocess stub returned by a patched ``Popen``.

    :param args: Command line passed to ``Popen``.
    :param env: Environment passed to ``Popen``.
    :param _kwargs: Remaining Popen kwargs (stdout/stderr/start_new_session).
    """

    pid = 7777

    def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
        self.args = args
        self.env = env


def _patch_daemon_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, captured: dict[str, object]
) -> None:
    """Patch ``_ensure_host_daemon``'s side effects to a tmp pidfile + stub Popen.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temp dir for the host pidfile + daemon logs.
    :param captured: Dict the Popen stub records ``args`` into.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")

    def _popen(args: list[str], *, env: dict[str, str], **_kwargs: object) -> _Proc:
        proc = _Proc(args, env=env)
        captured["args"] = args
        captured["env"] = env
        calls = captured.setdefault("calls", [])
        assert isinstance(calls, list)
        calls.append(proc)
        return proc

    monkeypatch.setattr(cli.subprocess, "Popen", _popen)

    def _claim(
        target: str,
        spawned: cli._SpawnedDaemonProcess,
        **_kwargs: object,
    ) -> cli._HostDaemonRecord | None:
        env = captured["env"]
        assert isinstance(env, dict)
        mode = "local" if target == "local" else "server"
        cli._write_daemon_record(
            cli._HostDaemonRecord(
                pid=spawned.pid,
                target=target,
                mode=mode,
                server_url=None if mode == "local" else target,
                log_path=spawned.log_path,
                started_at=int(cli.time.time()),
                host_id=cli._load_existing_host_id(),
                config_sig=str(env[cli.DAEMON_CONFIG_SIG_ENV_VAR]),
            )
        )
        cli._HOST_PID_PATH.write_text(f"{spawned.pid}\n{target}\n")
        return cli._find_daemon_record(target)

    monkeypatch.setattr(cli, "_wait_for_daemon_claim", _claim)


def _write_daemon_registry_record(
    tmp_path: Path,
    *,
    pid: int,
    target: str,
    mode: str,
    server_url: str | None,
    log_path: str | None = None,
    started_at: int = 100,
    host_id: str | None = "host_abc",
    config_sig: str | None = None,
    resolved_server_url: str | None = None,
) -> None:
    """Write a daemon registry JSON fixture.

    :param tmp_path: Temp directory containing the patched ``host.pid``.
    :param pid: Daemon process id, e.g. ``4242``.
    :param target: Normalized daemon target, e.g.
        ``"https://server.example.com"``.
    :param mode: Daemon mode, either ``"server"`` or ``"local"``.
    :param server_url: Server URL for server mode, e.g.
        ``"https://server.example.com"``.
    :param log_path: Optional daemon log path. A non-``None`` value marks
        the record as background-spawned (eligible for self-healing).
    :param started_at: Registry timestamp.
    :param host_id: Host id owned by the daemon.
    :param config_sig: Config signature the daemon was spawned under, e.g.
        ``"3f9a1c2b4d5e6f70"``, or ``None`` for a legacy record.
    :param resolved_server_url: Concrete local server URL, e.g.
        ``"http://127.0.0.1:8123"``, or ``None``.
    """
    digest = hashlib.sha256(target.encode("utf-8")).hexdigest()[:16]
    path = tmp_path / "daemons" / f"{digest}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "pid": pid,
                "target": target,
                "mode": mode,
                "server_url": server_url,
                "log_path": log_path,
                "started_at": started_at,
                "host_id": host_id,
                "resolved_server_url": resolved_server_url,
                "config_sig": config_sig,
            },
            sort_keys=True,
        )
        + "\n"
    )


def test_ensure_host_daemon_remote_spawns_server_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A remote URL spawns the daemon with ``--server <url>`` and records it.

    The host pidfile must key on the normalized URL so reuse and the
    local-vs-remote distinction work.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)

    _ensure_host_daemon("https://example.databricksapps.com/")

    args = captured["args"]
    assert isinstance(args, list)
    assert "--server" in args and "https://example.databricksapps.com/" in args
    assert "--local" not in args
    assert (tmp_path / "host.pid").read_text().splitlines()[1] == (
        "https://example.databricksapps.com"
    )


def test_ensure_host_daemon_local_spawns_local_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``server_url=None`` spawns the daemon with ``--local`` and marks it.

    The pidfile target is the ``"local"`` marker so a later local-mode
    invocation reuses it (and a remote request respawns).
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)

    _ensure_host_daemon(None)

    args = captured["args"]
    assert isinstance(args, list)
    assert "--local" in args
    assert "--server" not in args
    assert (tmp_path / "host.pid").read_text().splitlines()[1] == "local"


@pytest.mark.parametrize("server_url", [None, "https://server.example.com"])
def test_daemon_startup_preserves_runtime_identity_and_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server_url: str | None
) -> None:
    """Daemon interpreter options isolate imports without changing the workspace."""
    from omnigent.host.identity import load_or_create_host_identity

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    for name in ("PYTHONSAFEPATH", "PYTHONPATH", "OMNIGENT_HOST_ID", "OMNIGENT_HOST_NAME"):
        monkeypatch.delenv(name, raising=False)
    expected_identity = load_or_create_host_identity()

    captured: dict[str, object] = {}
    with monkeypatch.context() as spawn_patch:
        _patch_daemon_spawn(spawn_patch, tmp_path, captured)
        _ensure_host_daemon(server_url)

    args = captured["args"]
    env = captured["env"]
    assert isinstance(args, list)
    assert isinstance(env, dict)
    # Run a diagnostic with the actual daemon interpreter options, without
    # starting a server or inheriting the developer's credentials.
    probe_env = {
        name: value
        for name, value in env.items()
        if name in {"PATH", "SYSTEMROOT", "WINDIR", "OMNIGENT_CONFIG_HOME", "OMNIGENT_DATA_DIR"}
    }
    probe_env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    probe = textwrap.dedent("""\
        import json, os, sys

        startup_path = list(sys.path)
        import omnigent
        from omnigent.host.identity import load_or_create_host_identity

        print(json.dumps(dict(
            safe_path=sys.flags.safe_path,
            startup_path=startup_path,
            cwd=os.getcwd(),
            runtime=omnigent.__file__,
            host_id=load_or_create_host_identity().host_id,
        )))
    """)
    result = subprocess.run(
        [*args[: args.index("-m")], "-c", probe],
        env=probe_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    observed = json.loads(result.stdout)
    assert "" not in observed["startup_path"]
    assert workspace.resolve() not in {Path(entry).resolve() for entry in observed["startup_path"]}
    assert observed["safe_path"] is True
    assert Path(observed["cwd"]) == workspace.resolve()
    assert Path(observed["runtime"]).resolve() == Path(omnigent.__file__).resolve()
    assert observed["host_id"] == expected_identity.host_id


def test_ensure_host_daemon_local_inherits_data_dir_and_db_uri(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The local daemon inherits the runtime data-dir + DB URI vars.

    In local mode the daemon owns the local Omnigent server, so it must resolve the
    same config home, data dir, and DB URI the CLI assumes — otherwise the CLI
    reads the local-server pidfile from one dir while the daemon writes it to
    another and discovery times out.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "iso"))
    monkeypatch.setenv("OMNIGENT_DATABASE_URI", "postgresql://u:pw@h/db")

    _ensure_host_daemon(None)

    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMNIGENT_CONFIG_HOME"] == str(tmp_path / "iso")
    assert env["OMNIGENT_DATABASE_URI"] == "postgresql://u:pw@h/db"


def test_build_host_daemon_env_local_preserves_server_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Local daemon env carries credentials needed by its Omnigent server.

    The daemon's local server is the process that performs LLM calls, so
    stripping ``OPENAI_*`` here makes default persistent ``omnigent run``
    invocations hang or fail after booting a credential-less server.
    """
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.databricks.com/serving-endpoints")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("OMNIGENT_DATABASE_URI", "postgresql://u:pw@h/db")
    monkeypatch.setenv("GITHUB_TOKEN", "unrelated-github-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "unrelated-aws-secret")

    env = _build_host_daemon_env(server_url=None)
    empty_string_env = _build_host_daemon_env(server_url="")

    assert env["OPENAI_API_KEY"] == "test-key"
    assert env["OPENAI_BASE_URL"] == "https://example.databricks.com/serving-endpoints"
    assert env["ANTHROPIC_API_KEY"] == "test-anthropic-key"
    assert env["OMNIGENT_DATABASE_URI"] == "postgresql://u:pw@h/db"
    assert "GITHUB_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert empty_string_env["OPENAI_API_KEY"] == "test-key"


def test_build_host_daemon_env_local_forwards_bedrock_skip_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLAUDE_CODE_SKIP_BEDROCK_AUTH reaches the local daemon env.

    LiteLLM proxies fronting Bedrock need this flag to disable AWS SigV4
    auth. Without it in the daemon allowlist, ``omni claude`` drops the
    flag and Claude Code falls back to native AWS auth (which fails).
    """
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
    monkeypatch.setenv("CLAUDE_CODE_SKIP_BEDROCK_AUTH", "1")

    env = _build_host_daemon_env(server_url=None)

    assert env["CLAUDE_CODE_USE_BEDROCK"] == "1"
    assert env["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] == "1"


def test_build_host_daemon_env_remote_strips_provider_credentials(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Remote daemon env remains allowlisted and does not carry LLM keys."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.databricks.com/serving-endpoints")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setenv("DATABRICKS_TOKEN", "test-databricks-token")

    env = _build_host_daemon_env(server_url="https://example.databricksapps.com")

    assert env["PATH"] == "/usr/bin"
    assert "OPENAI_API_KEY" not in env
    assert "OPENAI_BASE_URL" not in env
    assert "ANTHROPIC_API_KEY" not in env
    # Databricks auth is intentionally preserved for the daemon's server auth.
    assert env["DATABRICKS_TOKEN"] == "test-databricks-token"


def test_build_host_daemon_env_remote_preserves_host_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remote daemon spawns must retain the requested host identity."""
    monkeypatch.setenv("OMNIGENT_HOST_ID", "d6d0ccebce7b4b706d21e23696bb462a")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "isolated-host")
    monkeypatch.setenv("OMNIGENT_HOST_TOKEN", "managed-token")

    env = _build_host_daemon_env(server_url="https://example.databricksapps.com")

    assert env["OMNIGENT_HOST_ID"] == "d6d0ccebce7b4b706d21e23696bb462a"
    assert env["OMNIGENT_HOST_NAME"] == "isolated-host"
    assert env["OMNIGENT_HOST_TOKEN"] == "managed-token"


def test_build_host_daemon_env_remote_keeps_runner_env_passthrough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The operator env-forwarding control var survives the remote daemon hop.

    ``OMNIGENT_RUNNER_ENV_PASSTHROUGH`` names extra env vars for the daemon to
    forward on to runners. In ``--server`` mode the daemon env is allowlisted by
    a prefix set that includes ``DATABRICKS_`` but *not* plain ``OMNIGENT_``, so
    without an explicit allowlist entry the control var itself is stripped here —
    and ``_build_runner_env`` never sees the names it lists, making the whole
    passthrough a silent no-op remotely. It carries only var names, not secrets.
    """
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", "MY_GATEWAY_TOKEN")

    env = _build_host_daemon_env(server_url="https://example.databricksapps.com")

    assert env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] == "MY_GATEWAY_TOKEN"


@pytest.mark.parametrize("server_url", [None, "https://server.example.com"])
@pytest.mark.parametrize("source", ["provider-config", "passthrough", "malformed-config"])
def test_host_daemon_preserves_explicit_credential_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    server_url: str | None,
    source: str,
) -> None:
    """A configured credential must survive both daemon and runner boundaries."""
    from omnigent.host.connect import _build_runner_env

    monkeypatch.delenv("OMNIGENT_INFERENCE_CONFIG", raising=False)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("MY_GATEWAY_TOKEN", "synthetic-provider-key")
    monkeypatch.setenv("UNRELATED_SHELL_SECRET", "unrelated-secret")
    if source == "provider-config":
        (tmp_path / "config.yaml").write_text(
            "providers:\n  gateway:\n    kind: key\n    openai:\n"
            "      base_url: https://gateway.example.com/v1\n"
            "      api_key_ref: env:MY_GATEWAY_TOKEN\n"
        )
        monkeypatch.delenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", " MY_GATEWAY_TOKEN, ,MISSING ")
        if source == "malformed-config":
            (tmp_path / "config.yaml").write_text("providers: [")

    daemon_env = _build_host_daemon_env(server_url=server_url)
    runner_env = _build_runner_env(
        daemon_env,
        server_url=server_url or "http://127.0.0.1:6767",
        runner_id="runner-test",
        binding_token="binding-test",
        workspace=str(tmp_path),
        parent_pid=1,
    )

    assert daemon_env["MY_GATEWAY_TOKEN"] == "synthetic-provider-key"
    assert runner_env["MY_GATEWAY_TOKEN"] == "synthetic-provider-key"
    assert "UNRELATED_SHELL_SECRET" not in daemon_env
    assert "UNRELATED_SHELL_SECRET" not in runner_env
    assert "MISSING" not in daemon_env


def test_host_daemon_does_not_forward_session_profile_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A transient session profile must not change a reusable host's credentials."""
    from omnigent.inference_config import inference_config_scope

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", raising=False)
    monkeypatch.setenv("SESSION_TOKEN", "session-only-credential")
    profile = {
        "providers": {
            "session": {
                "kind": "key",
                "openai": {
                    "base_url": "https://gateway.example.com/v1",
                    "api_key_ref": "env:SESSION_TOKEN",
                },
            }
        }
    }
    with inference_config_scope(profile):
        env = _build_host_daemon_env(server_url="https://server.example.com")

    assert env.get("SESSION_TOKEN") is None


def test_ensure_host_daemon_reuses_same_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live daemon for the same target is reused — no respawn."""
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    (tmp_path / "host.pid").write_text("4242\nlocal\n")
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)

    _ensure_host_daemon(None)

    # No spawn happened — the existing local daemon was reused.
    assert "args" not in captured


def test_ensure_host_daemon_keeps_other_target_daemons(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Starting target B through the CLI does not terminate target A.

    Regression target: the legacy single ``host.pid`` model killed any live
    daemon whose target differed. Multi-server daemon management requires one
    registry entry per target and no cross-target eviction.
    """
    captured: dict[str, object] = {}
    killed: list[int] = []
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))

    _ensure_host_daemon("https://server-a.example.com")
    _ensure_host_daemon("https://server-b.example.com")

    calls = captured["calls"]
    assert isinstance(calls, list)
    # Two spawn calls prove both server targets got their own daemon; a
    # single-host pidfile regression would terminate/reuse target A.
    assert len(calls) == 2
    assert killed == []


def test_ensure_host_daemon_local_daemon_serves_requested_url_is_noop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live local daemon already serving the requested loopback URL is reused.

    This is the idempotency path that lets claude-native's own
    ``_ensure_host_daemon(base_url)`` (after ``_ensure_backend`` resolved
    local mode) be a no-op instead of tearing the local daemon down to
    respawn an equivalent remote-mode one.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    (tmp_path / "host.pid").write_text("4242\nlocal\n")
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123")

    _ensure_host_daemon("http://127.0.0.1:8123")

    assert "args" not in captured  # reused, not respawned


def test_ensure_host_daemon_reuses_healthy_background_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live background daemon with matching config + online host is reused.

    The healthy fast path: PID alive, config signature matches this
    invocation, and the host reports online — no teardown, no respawn.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    sig = cli.server_config_signature()
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        config_sig=sig,
        resolved_server_url="http://127.0.0.1:8123",
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    # Old enough to be eligible for the tunnel-health check, and online.
    monkeypatch.setattr(cli.time, "time", lambda: 1_000_100.0)
    monkeypatch.setattr(cli, "_daemon_host_online", lambda record, **_kw: True)
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(None)

    assert "args" not in captured  # reused, not respawned
    assert torn_down == []  # healthy daemon not torn down


def test_ensure_host_daemon_respawns_on_host_identity_change(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A background daemon with a stale host id is torn down + respawned.

    The native terminal path waits for the current config's host id to come
    online. If daemon reuse keeps a process connected as an older host id, that
    wait can only time out.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        host_id="host_old",
        config_sig=cli.server_config_signature(),
        resolved_server_url="http://127.0.0.1:8123",
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: "host_new")
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(None)

    assert len(torn_down) == 1 and "identity" in torn_down[0]
    assert "args" in captured


@pytest.mark.parametrize(
    "configured_host_id",
    [
        "host_329c39d03aad39ccf2f8597d596676bd",
        "329c39d0-3aad-39cc-f2f8-597d596676bd",
    ],
)
def test_ensure_host_daemon_reuses_equivalent_host_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    configured_host_id: str,
) -> None:
    """Legacy and dashed forms do not replace a daemon using the bare UUID."""
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    target = "https://server.example.com"
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target=target,
        mode="server",
        server_url=target,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        host_id="329c39d03aad39ccf2f8597d596676bd",
        config_sig=cli.server_config_signature(),
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: configured_host_id)
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(target)

    assert "args" not in captured
    assert torn_down == []


def test_ensure_host_daemon_respawns_on_config_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A background daemon spawned under a different config is torn down + respawned.

    The auth-drift fix at the daemon layer: when the running daemon's
    stamped config signature differs from this invocation's (e.g. the user
    flipped ``OMNIGENT_AUTH_ENABLED``), the unit is torn down and a
    fresh daemon spawned so the new auth mode takes effect.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        config_sig="stale-signature-0000",
        resolved_server_url="http://127.0.0.1:8123",
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(None)

    assert len(torn_down) == 1 and "config" in torn_down[0]
    assert "args" in captured  # fresh daemon spawned


def test_ensure_host_daemon_heals_offline_tunnel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live-but-offline background daemon (zombie) is torn down + respawned.

    The flaky-runs fix: PID alive and config matches, but the host tunnel
    is down (server restart / ungraceful death). Rather than reuse a zombie
    and let the caller poll until timeout, tear the unit down and respawn.
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        config_sig=cli.server_config_signature(),
        resolved_server_url="http://127.0.0.1:8123",
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    # Old enough to be past the min-age grace; tunnel does not recover.
    monkeypatch.setattr(cli.time, "time", lambda: 1_000_100.0)
    monkeypatch.setattr(cli, "_daemon_tunnel_recovers", lambda record, **_kw: False)
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(None)

    assert len(torn_down) == 1 and "offline" in torn_down[0]
    assert "args" in captured  # fresh daemon spawned


def test_ensure_host_daemon_young_offline_daemon_not_torn_down(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A freshly-spawned daemon still connecting is reused, not torn down.

    Guards against racing a concurrent invocation's just-spawned daemon:
    below the min-age threshold an offline host is assumed to be mid-connect
    and reused (the caller's host-online wait covers the rest).
    """
    captured: dict[str, object] = {}
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path=str(tmp_path / "daemon.log"),
        started_at=1_000_000,
        config_sig=cli.server_config_signature(),
        resolved_server_url="http://127.0.0.1:8123",
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    # Younger than _DAEMON_REUSE_MIN_AGE_S → skip the tunnel-health teardown.
    monkeypatch.setattr(cli.time, "time", lambda: 1_000_002.0)

    def _must_not_probe(record: object, **_kw: object) -> bool:
        raise AssertionError("young daemon must not be probed/torn down")

    monkeypatch.setattr(cli, "_daemon_tunnel_recovers", _must_not_probe)
    torn_down: list[str] = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda record, *, reason: torn_down.append(reason)
    )

    _ensure_host_daemon(None)

    assert torn_down == []
    assert "args" not in captured  # reused despite being offline (still connecting)


def test_concurrent_ensure_host_daemon_elects_one_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Concurrent launchers may spawn, but only one daemon claims the target."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_build_host_daemon_env", lambda **_kw: {})
    monkeypatch.setattr(cli, "server_config_signature", lambda **_kw: "sig")
    live_pids: set[int] = set()
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid in live_pids)
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))

    both_spawned = threading.Barrier(2)
    spawn_count = 0
    count_lock = threading.Lock()

    def _spawn(**_kw: object) -> cli._SpawnedDaemonProcess:
        nonlocal spawn_count
        with count_lock:
            spawn_count += 1
            count = spawn_count
        pid = 4241 + count
        both_spawned.wait(timeout=5)
        if count == 1:
            live_pids.add(pid)
            target = "https://server.example.com"
            cli._write_daemon_record(
                cli._HostDaemonRecord(
                    pid=pid,
                    target=target,
                    mode="server",
                    server_url=target,
                    log_path=str(tmp_path / "host.log"),
                    started_at=int(cli.time.time()),
                    host_id="host_abc",
                    config_sig="sig",
                )
            )
        return cli._SpawnedDaemonProcess(pid=pid, log_path=str(tmp_path / "host.log"))

    monkeypatch.setattr(cli, "_spawn_host_daemon_process", _spawn)
    errors: list[Exception] = []

    def _ensure() -> None:
        try:
            _ensure_host_daemon("https://server.example.com")
        except Exception as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    first = threading.Thread(target=_ensure)
    second = threading.Thread(target=_ensure)
    first.start()
    second.start()
    first.join(timeout=5)
    second.join(timeout=5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert spawn_count == 2
    record = cli._find_daemon_record("https://server.example.com")
    assert record is not None
    assert record.pid == 4242


def test_ensure_host_daemon_stops_spawned_daemon_that_never_claims(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A spawned daemon that never claims its record is stopped and surfaced."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_build_host_daemon_env", lambda **_kw: {})
    monkeypatch.setattr(cli, "server_config_signature", lambda **_kw: "sig")
    log_path = tmp_path / "host.log"
    monkeypatch.setattr(
        cli,
        "_spawn_host_daemon_process",
        lambda **_kw: cli._SpawnedDaemonProcess(pid=4242, log_path=str(log_path)),
    )
    # The daemon crashes before claiming: no record ever appears.
    monkeypatch.setattr(cli, "_wait_for_daemon_claim", lambda *_a, **_kw: None)
    stopped: list[int] = []
    monkeypatch.setattr(
        cli,
        "_stop_spawned_host_daemon_process",
        lambda spawned: stopped.append(spawned.pid),
    )

    with pytest.raises(click.ClickException) as excinfo:
        _ensure_host_daemon("https://server.example.com")

    assert "did not claim its registry record" in str(excinfo.value)
    assert str(log_path) in str(excinfo.value)
    assert stopped == [4242]


def test_ensure_host_daemon_stops_spawned_daemon_on_identity_mismatch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A daemon claiming a different host identity fails before tunnel polling."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_build_host_daemon_env", lambda **_kw: {})
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: "host_expected")
    spawned = cli._SpawnedDaemonProcess(pid=4242, log_path=str(tmp_path / "host.log"))
    monkeypatch.setattr(cli, "_spawn_host_daemon_process", lambda **_kw: spawned)
    claimed = cli._HostDaemonRecord(
        pid=spawned.pid,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=spawned.log_path,
        started_at=1_000_000,
        host_id="host_actual",
    )
    cli._write_daemon_record(claimed)
    monkeypatch.setattr(cli, "_wait_for_daemon_claim", lambda *_a, **_kw: claimed)
    stopped: list[int] = []
    monkeypatch.setattr(
        cli,
        "_stop_spawned_host_daemon_process",
        lambda child: stopped.append(child.pid),
    )

    with pytest.raises(click.ClickException) as excinfo:
        _ensure_host_daemon("https://server.example.com")

    assert "registered as 'host_actual'" in str(excinfo.value)
    assert "requested 'host_expected'" in str(excinfo.value)
    assert stopped == [spawned.pid]
    assert cli._find_daemon_record("https://server.example.com") is None


def _online_record() -> cli._HostDaemonRecord:
    """Build a local daemon record suitable for host-online probing.

    :returns: A record with a host id and a resolved local server URL.
    """
    return cli._HostDaemonRecord(
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path="/tmp/daemon.log",
        started_at=1_000_000,
        host_id="host_abc",
        resolved_server_url="http://127.0.0.1:8123",
    )


def test_daemon_host_online_true_when_server_reports_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The probe returns ``True`` only on a 200 with ``status == "online"``."""
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **_kw: cli._HostHttpResult(status_code=200, body={"status": "online"}),
    )
    assert cli._daemon_host_online(_online_record()) is True


def test_daemon_host_online_false_when_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host the server reports as offline is not online."""
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **_kw: cli._HostHttpResult(status_code=200, body={"status": "offline"}),
    )
    assert cli._daemon_host_online(_online_record()) is False


def test_daemon_host_online_false_when_server_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed request (status 0) means the host is not reachable/online."""
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **_kw: cli._HostHttpResult(status_code=0, body="ConnectError: refused"),
    )
    assert cli._daemon_host_online(_online_record()) is False


def test_daemon_host_online_false_when_no_host_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a known host id there is nothing to probe."""
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: None)

    def _must_not_call(**_kw: object) -> object:
        raise AssertionError("must not issue an HTTP probe without a host id")

    monkeypatch.setattr(cli, "_host_http_json", _must_not_call)
    record = cli._HostDaemonRecord(
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        log_path="/tmp/daemon.log",
        started_at=1_000_000,
        host_id=None,
        resolved_server_url="http://127.0.0.1:8123",
    )
    assert cli._daemon_host_online(record) is False


def _server_record(target: str = "http://127.0.0.1:59999") -> cli._HostDaemonRecord:
    """Build a server-mode daemon record pointing at *target*.

    :param target: Configured server URL the daemon must register with.
    :returns: A record with a host id, suitable for the registration wait.
    """
    return cli._HostDaemonRecord(
        pid=4242,
        target=target,
        mode="server",
        server_url=target,
        log_path=None,
        started_at=1_000_000,
        host_id="host_abc",
    )


def _patch_registration_wait(
    monkeypatch: pytest.MonkeyPatch, probe_result: cli._HostHttpResult | None
) -> None:
    """Pin the registration wait to one probe outcome with zero grace.

    :param monkeypatch: Fixture used to scope the patches.
    :param probe_result: Result every status probe returns.
    """
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_BACKGROUND_HOST_REGISTRATION_GRACE_S", 0.0)
    monkeypatch.setattr(cli, "_daemon_host_status_probe", lambda record, **_kw: probe_result)


def test_registration_wait_names_server_while_waiting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A daemon that is not instantly online prompts a line naming the server.

    Without it, `start` against a slow or unreachable server sits silent
    for the whole registration grace and the user cannot tell what it is
    waiting for.
    """
    _patch_registration_wait(
        monkeypatch, cli._HostHttpResult(status_code=200, body={"status": "offline"})
    )

    with pytest.raises(click.ClickException):
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    captured = capsys.readouterr()
    assert "Waiting for the host daemon to register with http://127.0.0.1:59999" in captured.err
    # Progress goes to stderr so scripts capturing the command's stdout
    # result never receive the waiting line.
    assert captured.out == ""


def test_registration_wait_prints_nothing_when_immediately_online(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The happy path stays quiet — no waiting line on instant registration."""
    _patch_registration_wait(
        monkeypatch, cli._HostHttpResult(status_code=200, body={"status": "online"})
    )

    cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_registration_timeout_names_unreachable_server_and_skips_stale_host_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server nothing answered at is named, with the transport failure.

    The stale-host recovery hint targets HTTP 401 tunnel rejections; a
    connection-refused failure cannot be one, so the hint is suppressed.
    """
    from omnigent.cli_diagnostics import suppresses_recovery_hint

    _patch_registration_wait(
        monkeypatch,
        cli._HostHttpResult(
            status_code=0,
            body="ConnectError: [Errno 111] Connection refused",
            unreachable=True,
        ),
    )

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    message = str(excinfo.value)
    assert "127.0.0.1:59999" in message
    assert "Connection refused" in message
    assert suppresses_recovery_hint(excinfo.value) is True


@pytest.mark.parametrize(
    "probe_result",
    [
        cli._HostHttpResult(
            status_code=0,
            body="ConnectError: [Errno 111] Connection refused",
            unreachable=True,
        ),
        cli._HostHttpResult(status_code=200, body={"status": "offline"}),
    ],
    ids=["server-unreachable", "server-answers"],
)
def test_registration_diagnostics_never_expose_url_credentials(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    probe_result: cli._HostHttpResult,
) -> None:
    """A configured server URL carrying userinfo is redacted in diagnostics.

    Server configuration and daemon URL normalization both preserve URL
    userinfo (``http://user:token@host``), so the waiting line, the timeout
    error, and the stop command it names would otherwise echo credentials
    into the terminal and persistent CLI diagnostics.
    """
    _patch_registration_wait(monkeypatch, probe_result)
    server = "http://synthetic-user:synthetic-secret@127.0.0.1:59999"
    record = _server_record(server)

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(
            record, stop_command=f"omnigent host stop --server {server}"
        )

    message = str(excinfo.value)
    captured = capsys.readouterr()
    for text in (message, captured.out, captured.err):
        assert "synthetic-secret" not in text
        assert "synthetic-user" not in text
    # The server is still identified, just without its userinfo.
    assert "http://127.0.0.1:59999" in message
    assert "Waiting for the host daemon to register with http://127.0.0.1:59999" in captured.err
    if not probe_result.unreachable:
        assert "host stop --server http://[REDACTED]@127.0.0.1:59999" in message
        assert "Replace [REDACTED] with your configured server credentials" in message


def test_registration_target_display_preserves_ipv6_brackets() -> None:
    """Userinfo redaction keeps an IPv6 literal's brackets intact.

    Rebuilding the URL from ``hostname``/``port`` would render ``[::1]``
    as ``::1`` and produce a malformed diagnostic URL; only the userinfo
    may be dropped from the authority.
    """
    record = _server_record("http://synthetic-user:synthetic-secret@[::1]:59999")

    assert cli._registration_target_display(record) == "http://[::1]:59999"


def test_registration_timeout_keeps_hint_when_server_answered_then_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that answered once and then became unreachable keeps the hint.

    ``server_responded`` must stick across later transport failures: a
    server that ever answered can genuinely have a stale host process, so
    the generic registration timeout — with its recovery hint — applies,
    not the unreachable-server wording.
    """
    from omnigent.cli_diagnostics import suppresses_recovery_hint

    responses = iter([cli._HostHttpResult(status_code=200, body={"status": "offline"})])
    refused = cli._HostHttpResult(
        status_code=0,
        body="ConnectError: [Errno 111] Connection refused",
        unreachable=True,
    )
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_BACKGROUND_HOST_REGISTRATION_GRACE_S", 0.5)
    monkeypatch.setattr(
        cli, "_daemon_host_status_probe", lambda record, **_kw: next(responses, refused)
    )

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    message = str(excinfo.value)
    assert "did not register with the server at http://127.0.0.1:59999" in message
    assert suppresses_recovery_hint(excinfo.value) is False
    assert isinstance(excinfo.value, cli._HostRegistrationPending)


def test_registration_timeout_keeps_stale_host_hint_when_server_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reachable server that never reports the host online keeps the hint.

    Here a stale host process really can be the cause (e.g. a rejected
    tunnel), so the generic timeout still names the server but the
    recovery hint stays.
    """
    from omnigent.cli_diagnostics import suppresses_recovery_hint

    _patch_registration_wait(
        monkeypatch, cli._HostHttpResult(status_code=200, body={"status": "offline"})
    )

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    message = str(excinfo.value)
    assert "did not register with the server at http://127.0.0.1:59999" in message
    assert suppresses_recovery_hint(excinfo.value) is False
    assert isinstance(excinfo.value, cli._HostRegistrationPending)
    assert "still running (pid 4242)" in message
    assert "`omnigent stop`" in message
    assert "host status`" in message
    assert "Replace [REDACTED]" not in message


def test_registration_timeout_reports_daemon_that_exits_before_deadline_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A daemon that dies as the wait expires is reported as exited, not as still running."""
    alive = iter([True])
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: next(alive, False))
    monkeypatch.setattr(cli, "_BACKGROUND_HOST_REGISTRATION_GRACE_S", 0.0)
    monkeypatch.setattr(
        cli,
        "_daemon_host_status_probe",
        lambda record, **_kw: cli._HostHttpResult(status_code=200, body={"status": "offline"}),
    )

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    assert not isinstance(excinfo.value, cli._HostRegistrationPending)
    assert "exited before registering" in str(excinfo.value)


def test_registration_timeout_without_any_probe_is_not_reported_as_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A wait that never could probe the server does not claim the daemon may still register."""
    _patch_registration_wait(monkeypatch, None)

    with pytest.raises(click.ClickException) as excinfo:
        cli._confirm_background_host_registered(_server_record(), stop_command="omnigent stop")

    assert not isinstance(excinfo.value, cli._HostRegistrationPending)
    assert "did not register with the server at http://127.0.0.1:59999" in str(excinfo.value)


# Every proxy variable httpx consults, so the cases below see exactly the
# ambient proxy configuration they set up (a developer's own ``NO_PROXY``
# would otherwise exempt loopback and skip the proxy transport entirely).
_PROXY_ENV_VARS = (
    "ALL_PROXY",
    "all_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _socks_proxy_without_extra(monkeypatch: pytest.MonkeyPatch, base_url: str) -> None:
    """Point the ambient environment at a SOCKS proxy httpx cannot build.

    Reproduces a shell exporting ``ALL_PROXY=socks5://…`` on an install
    without the ``httpx[socks]`` extra: httpx raises ``ImportError`` while
    constructing the client. Blanking ``socksio`` in :data:`sys.modules`
    makes the extra look absent whether or not it is really installed.

    :param monkeypatch: Fixture used to scope the environment changes.
    :param base_url: Server URL to pre-seed headers for, so the probe does
        not resolve real credentials.
    """
    for name in _PROXY_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:1080")
    monkeypatch.setitem(sys.modules, "socksio", None)
    monkeypatch.setitem(cli._host_http_headers_cache, base_url, {})


def test_host_http_json_reports_failure_when_socks_extra_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A proxy httpx cannot build is a transport failure, not a crash.

    Uses a remote server because that is where a proxy still applies:
    loopback targets bypass proxies outright (see the companion test), so
    there is no proxy transport left to fail to build.
    """
    base_url = "https://server.example.com"
    _socks_proxy_without_extra(monkeypatch, base_url)

    result = cli._host_http_json(
        base_url=base_url,
        method="GET",
        path="/v1/hosts/host_abc",
        timeout_s=2.0,
    )

    assert result.status_code == 0
    assert "socksio" in str(result.body)


def test_host_http_json_ignores_proxy_for_loopback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local server is reached directly, never through a proxy.

    A proxy resolves ``127.0.0.1`` against itself, so honoring one here
    means a developer who exports ``ALL_PROXY`` cannot reach their own
    server at all — every call fails before it leaves the machine.
    """
    base_url = "http://127.0.0.1:8123"
    _socks_proxy_without_extra(monkeypatch, base_url)

    result = cli._host_http_json(
        base_url=base_url,
        method="GET",
        path="/v1/hosts/host_abc",
        timeout_s=2.0,
    )

    assert result.status_code == 0
    # The SOCKS transport was never built, so this is an ordinary refused
    # connection rather than the missing-extra ImportError.
    assert "socksio" not in str(result.body)


@pytest.fixture
def _host_http_answers(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[float]]:
    """Answer ``_host_http_json`` from a list of responses; return the waits it slept."""
    import httpx

    def answer(*responses: httpx.Response) -> list[float]:
        replies = iter(responses)
        sleeps: list[float] = []

        def send(self: httpx.Client, request: httpx.Request, **kwargs: object) -> httpx.Response:
            response = next(replies)
            response.request = request
            return response

        monkeypatch.setattr(httpx.Client, "send", send)
        monkeypatch.setattr("omnigent.server_rejection.time.sleep", sleeps.append)
        monkeypatch.setitem(cli._host_http_headers_cache, ("http://127.0.0.1:9", None), {})
        return sleeps

    return answer


@pytest.mark.parametrize("wait", [False, True])
def test_host_http_json_waits_out_a_rate_limit_only_when_asked(
    _host_http_answers: Callable[..., list[float]], wait: bool
) -> None:
    import httpx

    sleeps = _host_http_answers(
        httpx.Response(429, headers={"retry-after": "1"}), httpx.Response(200, json={"id": "c"})
    )

    result = cli._host_http_json(
        base_url="http://127.0.0.1:9",
        method="GET",
        path="/v1/sessions/c",
        wait_out_rate_limits=wait,
    )

    assert result.status_code == (200 if wait else 429)
    assert (result.rejection is None) is wait
    assert len(sleeps) == int(wait) and all(delay >= 1 for delay in sleeps), sleeps


@pytest.mark.parametrize(
    ("answer", "exit_code"),
    [
        ({"status_code": 429, "headers": {"retry-after": "3600"}, "json": {}}, 75),
        ({"status_code": 403, "json": {"detail": BAN_DETAIL}}, 77),
    ],
    ids=["limit-outlasts-budget", "banned"],
)
def test_attach_preflight_reports_a_rejection_not_a_missing_session(
    _host_http_answers: Callable[..., list[float]], answer: dict[str, Any], exit_code: int
) -> None:
    """A rate limit or ban is not "no live session", whose advice adds load."""
    import httpx

    sleeps = _host_http_answers(httpx.Response(**answer))

    with pytest.raises(click.ClickException) as excinfo:
        cli._require_live_conversation(base_url="http://127.0.0.1:9", conversation_id="c")

    rejection = rejection_of(excinfo.value)
    assert rejection is not None and rejection.exit_code == exit_code
    assert "No live session" not in str(excinfo.value)
    assert sleeps == []


def test_daemon_host_online_false_when_socks_extra_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reuse probe degrades to "offline" instead of failing the command.

    ``_daemon_host_online`` runs on the way into every command that ensures
    the backend, so an unbuildable proxy must not escape as an exception.
    """
    _socks_proxy_without_extra(monkeypatch, "http://127.0.0.1:8123")

    assert cli._daemon_host_online(_online_record()) is False


def test_daemon_tunnel_recovers_returns_true_on_immediate_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the host is already online, recovery returns without polling."""
    monkeypatch.setattr(cli, "_daemon_host_online", lambda record, **_kw: True)

    def _must_not_sleep(_s: float) -> None:
        raise AssertionError("must not sleep when already online")

    monkeypatch.setattr(cli.time, "sleep", _must_not_sleep)
    assert cli._daemon_tunnel_recovers(_online_record()) is True


def test_daemon_tunnel_recovers_false_when_never_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A persistently-offline host fails recovery within the grace window."""
    monkeypatch.setattr(cli, "_daemon_host_online", lambda record, **_kw: False)
    monkeypatch.setattr(cli.time, "sleep", lambda _s: None)
    assert cli._daemon_tunnel_recovers(_online_record(), grace_s=0.0) is False


def test_ensure_backend_exits_clean_on_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config-drift respawn stops with a clean re-run prompt, not a continue.

    When ``_ensure_host_daemon`` reports the daemon was restarted because its
    auth/profile config changed, ``_ensure_backend`` must not return into the
    in-flight command (the server was just restarted into a new auth mode);
    it exits 0 so the user re-runs against the fresh server.
    """
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: True)
    monkeypatch.setattr(cli, "_discover_local_server_url", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(cli, "_update_daemon_resolved_server_url", lambda target, url: None)
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **_kw: cli._HostHttpResult(
            status_code=200, body={"accounts_enabled": True, "needs_setup": True}
        ),
    )

    with pytest.raises(SystemExit) as exc:
        _ensure_backend(None)
    assert exc.value.code == 0


def test_ensure_backend_continues_when_no_config_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plain reuse / heal does NOT exit — the command continues normally."""
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: False)
    monkeypatch.setattr(cli, "_discover_local_server_url", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(cli, "_update_daemon_resolved_server_url", lambda target, url: None)

    def _must_not_probe(**_kw: object) -> object:
        raise AssertionError("must not probe /v1/info when config did not change")

    monkeypatch.setattr(cli, "_host_http_json", _must_not_probe)

    assert _ensure_backend(None) == "http://127.0.0.1:8000"


def test_foreground_connect_registers_status_record(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Foreground ``host`` is visible to status while it runs."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", lambda server, **kw: None)
    observed: list[cli._HostDaemonRecord] = []

    def _fake_run_host_process(server_url: str, **_kw: object) -> None:
        """Capture the foreground registry record during connect execution."""
        observed.extend(cli._list_daemon_records(include_legacy=False))
        assert server_url == "https://server.example.com"

    monkeypatch.setattr("omnigent.host.connect.run_host_process", _fake_run_host_process)

    result = CliRunner().invoke(
        cli_group,
        ["host", "--server", "https://server.example.com"],
    )

    assert result.exit_code == 0, result.output
    assert len(observed) == 1
    assert observed[0].target == "https://server.example.com"
    assert observed[0].pid == cli.os.getpid()
    assert observed[0].host_id == "host_abc"
    assert cli._list_daemon_records(include_legacy=False) == []


def test_foreground_connect_refuses_duplicate_live_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Foreground ``host`` refuses a second live daemon for one server."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid == 4242)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )

    def _unexpected_run_host_process(server_url: str, **_kw: object) -> None:
        """Fail if duplicate detection lets the foreground daemon start."""
        raise AssertionError(f"unexpected foreground connect: {server_url}")

    monkeypatch.setattr(
        "omnigent.host.connect.run_host_process",
        _unexpected_run_host_process,
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "--server", "https://server.example.com/"],
    )

    assert result.exit_code != 0
    assert "already running for this server" in result.output
    assert "pid=4242" in result.output


def _patch_foreground_host_local(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    run_host_process: Any,
    spawned: bool = True,
) -> None:
    """Stub the local-mode foreground ``host`` dependencies.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temp dir for the host pidfile.
    :param run_host_process: Stub for ``run_host_process`` controlling how
        the daemon "exits" (clean return, ``KeyboardInterrupt``, or
        ``SystemExit``).
    :param spawned: Whether ``ensure_local_omnigent_server`` reports it spawned a
        new server (``True``) or reused an existing one (``False``). The
        Ctrl-C stop-server prompt only fires when ``True``.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(
        cli,
        "ensure_local_omnigent_server",
        lambda: LocalServerStartup(url="http://127.0.0.1:8000", spawned=spawned),
    )
    monkeypatch.setattr("omnigent.host.connect.run_host_process", run_host_process)


def test_foreground_connect_local_prompts_and_stops_server_on_yes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Answering yes at the exit prompt stops the detached local server."""
    _patch_foreground_host_local(
        monkeypatch, tmp_path, run_host_process=lambda server_url, **_kw: None
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000")
    stopped: list[bool] = []
    monkeypatch.setattr(cli, "stop_local_omnigent_server", lambda: stopped.append(True))

    result = CliRunner().invoke(cli_group, ["host", ""], input="y\n")

    assert result.exit_code == 0, result.output
    assert stopped == [True]
    assert "Stop it too?" in result.output
    assert "Stopped the local server (http://127.0.0.1:8000)." in result.output


def test_foreground_connect_local_prompt_declined_leaves_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Answering no at the exit prompt leaves the server running."""
    _patch_foreground_host_local(
        monkeypatch, tmp_path, run_host_process=lambda server_url, **_kw: None
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(
        cli,
        "stop_local_omnigent_server",
        lambda: pytest.fail("declining must not stop the server"),
    )

    result = CliRunner().invoke(cli_group, ["host", ""], input="n\n")

    assert result.exit_code == 0, result.output
    assert "Left the local server running at http://127.0.0.1:8000." in result.output


def test_foreground_connect_local_prompt_aborted_leaves_server(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Aborting the prompt (EOF / second Ctrl-C) leaves the server running.

    ``click.confirm`` raises ``click.Abort`` on EOF (non-interactive stdin)
    or a second Ctrl-C. The prompt must treat that as "no" — never stop the
    server and still exit 0 rather than dying with an ``Aborted!`` trace.
    """
    _patch_foreground_host_local(
        monkeypatch, tmp_path, run_host_process=lambda server_url, **_kw: None
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(
        cli,
        "stop_local_omnigent_server",
        lambda: pytest.fail("an aborted prompt must not stop the server"),
    )

    def _raise_abort(*_args: object, **_kwargs: object) -> bool:
        """Stand in for ``click.confirm`` hitting EOF / a second Ctrl-C."""
        raise click.Abort

    # Simulate the abort at the confirm boundary deterministically — empty
    # CliRunner stdin yields the default (False), which is the same path as
    # the ``n`` test, not the Abort branch this test targets.
    monkeypatch.setattr(cli.click, "confirm", _raise_abort)

    result = CliRunner().invoke(cli_group, ["host", ""])

    # Exit 0 (Abort swallowed, no traceback) and the server is left running.
    assert result.exit_code == 0, result.output
    assert "Left the local server running at http://127.0.0.1:8000." in result.output


def test_host_reset_id_mints_fresh_id_when_no_daemon_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`host reset-id --yes` replaces the persisted host id.

    The recovery path for the 409 "already registered to a different
    account" refusal: the machine must be able to mint a fresh id and
    re-register under the signed-in identity without an administrator.
    """
    import yaml

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "my-laptop"}}))
    monkeypatch.setattr("omnigent.host.identity.CONFIG_PATH", config_path)
    monkeypatch.setattr(cli, "_list_daemon_records", lambda **_kw: [])

    result = CliRunner().invoke(cli_group, ["host", "reset-id", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Host id reset:" in result.output
    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] != "a" * 32
    assert cfg["host"]["name"] == "my-laptop"


def test_host_reset_id_honors_config_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`host reset-id` changes the identity the isolated daemon will load."""
    import yaml

    fallback_path = tmp_path / "fallback" / "config.yaml"
    fallback_path.parent.mkdir(parents=True)
    fallback_path.write_text(
        yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "fallback-host"}})
    )
    config_home = tmp_path / "isolated"
    config_home.mkdir()
    isolated_path = config_home / "config.yaml"
    isolated_path.write_text(
        yaml.safe_dump({"host": {"host_id": "b" * 32, "name": "isolated-host"}})
    )
    monkeypatch.setattr("omnigent.host.identity.CONFIG_PATH", fallback_path)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.setattr(cli, "_list_daemon_records", lambda **_kw: [])

    result = CliRunner().invoke(cli_group, ["host", "reset-id", "--yes"])

    assert result.exit_code == 0, result.output
    assert yaml.safe_load(isolated_path.read_text())["host"]["host_id"] != "b" * 32
    assert yaml.safe_load(fallback_path.read_text())["host"]["host_id"] == "a" * 32


def test_host_reset_id_refuses_while_a_daemon_is_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live daemon still holds the old id — the reset must ask for a stop first.

    Resetting under a running daemon would desync the persisted identity
    from the registered tunnel; failing loud with the stop command is the
    actionable path.
    """
    import yaml

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "my-laptop"}}))
    monkeypatch.setattr("omnigent.host.identity.CONFIG_PATH", config_path)
    monkeypatch.setattr(cli, "_list_daemon_records", lambda **_kw: [_online_record()])
    monkeypatch.setattr(cli, "_pid_alive", lambda _pid: True)

    result = CliRunner().invoke(cli_group, ["host", "reset-id", "--yes"])

    assert result.exit_code != 0
    assert "host stop" in result.output
    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] == "a" * 32, "a refused reset must not touch the id"


def test_host_reset_id_declined_prompt_leaves_id_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Answering no at the confirmation keeps the persisted id."""
    import yaml

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "my-laptop"}}))
    monkeypatch.setattr("omnigent.host.identity.CONFIG_PATH", config_path)
    monkeypatch.setattr(cli, "_list_daemon_records", lambda **_kw: [])

    result = CliRunner().invoke(cli_group, ["host", "reset-id"], input="n\n")

    assert result.exit_code != 0  # click.Abort
    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] == "a" * 32


def test_host_reset_id_refuses_when_env_override_pins_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """With OMNIGENT_HOST_ID set, reset-id refuses instead of a silent no-op.

    An env override makes the host read its identity from the environment,
    ignoring config.yaml — so writing a fresh id to the file would be
    ignored by the next `omnigent host`. The command must fail loud (naming
    the env vars to unset) rather than print a reset that has no effect.
    """
    import yaml

    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"host_id": "a" * 32, "name": "my-laptop"}}))
    monkeypatch.setattr("omnigent.host.identity.CONFIG_PATH", config_path)
    monkeypatch.setattr(cli, "_list_daemon_records", lambda **_kw: [])
    monkeypatch.setenv("OMNIGENT_HOST_ID", "b" * 32)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-host")

    result = CliRunner().invoke(cli_group, ["host", "reset-id", "--yes"])

    assert result.exit_code != 0
    assert "OMNIGENT_HOST_ID" in result.output
    # The persisted id is untouched — no misleading "reset" happened.
    cfg = yaml.safe_load(config_path.read_text())
    assert cfg["host"]["host_id"] == "a" * 32


def test_foreground_connect_local_prompts_after_keyboard_interrupt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A Ctrl-C stop (KeyboardInterrupt) still reaches the exit prompt."""

    def _interrupt(server_url: str, **_kw: object) -> None:
        """Simulate Ctrl-C stopping the foreground daemon."""
        raise KeyboardInterrupt

    _patch_foreground_host_local(monkeypatch, tmp_path, run_host_process=_interrupt)
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000")
    monkeypatch.setattr(
        cli,
        "stop_local_omnigent_server",
        lambda: pytest.fail("declining must not stop the server"),
    )

    result = CliRunner().invoke(cli_group, ["host", ""], input="n\n")

    assert result.exit_code == 0, result.output
    assert "Stop it too?" in result.output


def test_foreground_connect_local_no_prompt_when_server_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No prompt fires when no healthy local server is found at exit."""
    _patch_foreground_host_local(
        monkeypatch, tmp_path, run_host_process=lambda server_url, **_kw: None
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(
        cli,
        "stop_local_omnigent_server",
        lambda: pytest.fail("nothing to stop when no server is running"),
    )

    result = CliRunner().invoke(cli_group, ["host", ""], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Stop it too?" not in result.output


def test_foreground_connect_reused_server_omits_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reusing a server we didn't spawn (e.g. ``omnigent server``) skips the prompt.

    Local mode connecting to a server that was already running must NOT offer
    to stop it on Ctrl-C — the user started it independently, so killing it
    would be surprising.
    """
    _patch_foreground_host_local(
        monkeypatch,
        tmp_path,
        run_host_process=lambda server_url, **_kw: None,
        spawned=False,
    )
    # A healthy server exists, but since we reused it the prompt must not even
    # probe / fire — fail loudly if it tries to stop someone else's server.
    monkeypatch.setattr(
        cli,
        "local_server_url_if_healthy",
        lambda: pytest.fail("reused-server connect must not probe the stop prompt"),
    )
    monkeypatch.setattr(
        cli,
        "stop_local_omnigent_server",
        lambda: pytest.fail("must never stop a server we did not spawn"),
    )

    result = CliRunner().invoke(cli_group, ["host", ""], input="y\n")

    assert result.exit_code == 0, result.output
    assert "Stop it too?" not in result.output


def test_foreground_connect_connection_failure_skips_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A connection failure (SystemExit) does not prompt over the error."""

    def _fail(server_url: str, **_kw: object) -> None:
        """Simulate a permanent connection failure exiting non-zero."""
        raise SystemExit(1)

    _patch_foreground_host_local(monkeypatch, tmp_path, run_host_process=_fail)
    monkeypatch.setattr(
        cli,
        "local_server_url_if_healthy",
        lambda: pytest.fail("a failed connect must not probe / prompt"),
    )

    result = CliRunner().invoke(cli_group, ["host", ""])

    assert result.exit_code == 1


def test_foreground_connect_remote_omits_local_server_prompt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Remote-mode ``host`` never probes for or prompts about a local server."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", lambda server, **kw: None)
    monkeypatch.setattr(
        cli,
        "local_server_url_if_healthy",
        lambda: pytest.fail("remote mode must not probe the local server"),
    )
    monkeypatch.setattr(
        "omnigent.host.connect.run_host_process",
        lambda server_url, **_kw: None,
    )

    result = CliRunner().invoke(cli_group, ["host", "--server", "https://server.example.com"])

    assert result.exit_code == 0, result.output
    assert "Stop it too?" not in result.output


# GET /v1/me for an ordinary user, whose host lookups may list only their own sessions.
_NON_ADMIN_ME = cli._HostHttpResult(
    status_code=200, body={"user_id": "alice@example.com", "is_admin": False}
)


def test_host_status_json_reports_daemon_host_and_sessions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``host status --json`` includes daemon, host, runner, and sessions."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path="/tmp/daemon.log",
    )

    runner_status_calls: list[str] = []
    session_list_scopes: list[object] = []

    def _fake_http_json(**kwargs: object) -> cli._HostHttpResult:
        """Return host/session fixtures keyed by request path."""
        path = kwargs["path"]
        if path == "/v1/info":
            return cli._HostHttpResult(
                status_code=200, body={"session_list_scoped_archives": True}
            )
        if path == "/v1/me":
            return _NON_ADMIN_ME
        if path == "/v1/hosts/host_abc":
            return cli._HostHttpResult(status_code=200, body={"status": "online"})
        if path == "/v1/sessions":
            params = kwargs["params"]
            assert isinstance(params, dict)
            session_list_scopes.append(params["visibility"])
            return cli._HostHttpResult(
                status_code=200,
                body={
                    "data": [
                        {
                            "id": "conv_owned",
                            "host_id": "host_abc",
                            "status": "running",
                            "runner_id": "runner_abc",
                            "title": "owned",
                        },
                        {
                            "id": "conv_other",
                            "host_id": "host_other",
                            "status": "idle",
                        },
                    ]
                },
            )
        if path == "/v1/runners/runner_abc/status":
            runner_status_calls.append("runner_abc")
            return cli._HostHttpResult(
                status_code=200,
                body={"runner_id": "runner_abc", "online": True},
            )
        raise AssertionError(f"unexpected path: {path}")

    monkeypatch.setattr(cli, "_host_http_json", _fake_http_json)

    result = CliRunner().invoke(cli_group, ["host", "status", "--json", "--sessions"])

    assert result.exit_code == 0, result.output
    assert '"target": "https://server.example.com"' in result.output
    assert '"host_status": "online"' in result.output
    assert '"id": "conv_owned"' in result.output
    assert '"runner_online": true' in result.output
    assert '"id": "conv_other"' not in result.output
    assert runner_status_calls == ["runner_abc"]
    assert session_list_scopes == ["mine"]


def test_host_status_reports_unreachable_daemon_without_traceback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``host status`` renders per-daemon connection failures."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://bad.example.invalid",
        mode="server",
        server_url="https://bad.example.invalid",
    )

    def _fake_http_json(**kwargs: object) -> cli._HostHttpResult:
        """Return the local-failure shape produced by ``_host_http_json``."""
        assert kwargs["path"] in {"/v1/hosts/host_abc", "/v1/sessions"}
        return cli._HostHttpResult(
            status_code=0,
            body="ConnectError: nodename nor servname provided, or not known",
        )

    monkeypatch.setattr(cli, "_host_http_json", _fake_http_json)

    result = CliRunner().invoke(cli_group, ["host", "status"])

    assert result.exit_code == 0, result.output
    assert "host status failed: ConnectError" in result.output
    assert "mode=server" in result.output
    assert "pid=4242" in result.output
    assert "Traceback" not in result.output


def test_host_status_wide_terminal_shows_full_session_and_runner_ids() -> None:
    """Wide ``host status`` tables preserve full session and runner ids."""
    session_id = "conv_1234567890abcdef1234567890abcdef12345678"
    runner_id = "runner_token_1234567890abcdef1234567890abcdef12345678"
    # Rich only honours an explicit width when height is set too; otherwise
    # it falls back to detecting the real terminal size.
    console = Console(width=180, height=40, record=True, color_system=None)

    cli._add_host_payload_sessions_table(
        console,
        {
            "sessions": [
                {
                    "id": session_id,
                    "status": "idle",
                    "runner_id": runner_id,
                    "runner_online": True,
                    "title": "wide terminal",
                }
            ]
        },
    )

    rendered = console.export_text()
    assert session_id in rendered
    assert runner_id in rendered


_LONG_SERVER_URL = "https://omnigent-000000000000000.workspace.example.databricksapps.com"
_LONG_LOG_PATH = "/Users/example/.omnigent/logs/host/host-20260801-095205-263883.log"

_ANSI_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;]*[A-Za-z]")
_OSC8_OPEN_RE = re.compile(r"\x1b\]8;[^;]*;([^\x1b\x07]+)(?:\x07|\x1b\\)")
_OSC8_CLOSE_RE = re.compile(r"\x1b\]8;[^;]*;(?:\x07|\x1b\\)")


def _render_host_status(*, width: int, payload: dict[str, Any]) -> str:
    """Render one host-status payload through a fixed-width terminal console.

    :param width: Terminal width in cells, e.g. ``60``.
    :param payload: Daemon payload as built by ``_daemon_status_payload``.
    :returns: Rendered output including ANSI and OSC escape sequences.
    """
    buffer = io.StringIO()
    console = Console(
        file=buffer,
        width=width,
        height=40,
        force_terminal=True,
        color_system="truecolor",
        highlight=False,
    )
    with patch.object(cli, "_host_console", lambda: console):
        cli._echo_daemon_payloads([payload])
    return buffer.getvalue()


def _daemon_payload(**overrides: Any) -> dict[str, Any]:
    """Build a daemon status payload for host-status rendering tests.

    :param overrides: Payload fields to replace, e.g. ``server_url``.
    :returns: Payload accepted by ``_echo_daemon_payloads``.
    """
    payload: dict[str, Any] = {
        "target": _LONG_SERVER_URL,
        "mode": "server",
        "server_url": _LONG_SERVER_URL,
        "pid": 45867,
        "process": "online",
        "log_path": _LONG_LOG_PATH,
        "host_id": "host_77599b2c44934910b00cfdfda3ba21fc",
        "host_status": "online",
        "sessions": [],
        "error": None,
    }
    payload.update(overrides)
    return payload


def test_host_status_links_the_full_server_url_when_display_is_shortened() -> None:
    """A narrow ``host status`` still links the untruncated server URL.

    Middle-truncating the URL into the visible text is fine, but the click
    target must stay openable rather than pointing at ``https://omni…com``.
    """
    rendered = _render_host_status(width=60, payload=_daemon_payload())

    targets = _OSC8_OPEN_RE.findall(rendered)
    assert _LONG_SERVER_URL in targets, f"full server URL is not a link target: {targets!r}"
    assert "…" in _ANSI_RE.sub("", rendered), "expected the narrow display text to be shortened"
    assert not any("…" in target for target in targets), (
        f"a truncated URL was used as a click target: {targets!r}"
    )


def test_host_status_hyperlinks_never_span_a_line_break() -> None:
    """Every hyperlink opened by ``host status`` closes on the same line.

    An unterminated OSC 8 run makes the terminal treat the rest of the
    status block as part of the link, so clicking opens a URL with the
    following lines glued on.
    """
    rendered = _render_host_status(width=60, payload=_daemon_payload(error="host not found"))

    for line in rendered.split("\n"):
        opens = len(_OSC8_OPEN_RE.findall(line))
        closes = len(_OSC8_CLOSE_RE.findall(line))
        assert opens == closes, f"unbalanced hyperlink escapes on line: {line!r}"


def test_host_status_lines_fit_the_terminal_width() -> None:
    """``host status`` lines stay inside the terminal width.

    A line that fills or exceeds the width is soft-wrapped, and terminals
    join soft-wrapped rows into one logical line when detecting links —
    which is how the log path and the URL end up merged into one target.
    """
    width = 60
    rendered = _render_host_status(width=width, payload=_daemon_payload())

    for line in rendered.split("\n"):
        visible = _ANSI_RE.sub("", line)
        assert len(visible) < width, f"line fills or overflows the terminal: {visible!r}"


def test_host_status_links_the_daemon_log_path() -> None:
    """The daemon log path is emitted as a clickable ``file://`` link."""
    rendered = _render_host_status(width=60, payload=_daemon_payload())

    targets = _OSC8_OPEN_RE.findall(rendered)
    assert f"file://{_LONG_LOG_PATH}" in targets, f"log path is not linked: {targets!r}"


def test_host_status_plain_output_has_no_escape_sequences() -> None:
    """Piped ``host status`` output stays free of hyperlink escapes.

    Link markup must degrade to plain text so redirected output and
    ``grep`` keep working.
    """
    buffer = io.StringIO()
    console = Console(file=buffer, width=100, height=40, force_terminal=False, highlight=False)
    with patch.object(cli, "_host_console", lambda: console):
        cli._echo_daemon_payloads([_daemon_payload()])

    rendered = buffer.getvalue()
    assert "\x1b" not in rendered, f"unexpected escape sequences in piped output: {rendered!r}"
    assert _LONG_SERVER_URL in rendered


def test_host_sessions_subcommand_is_removed() -> None:
    """``host sessions`` is not a separate inspection surface."""
    result = CliRunner().invoke(cli_group, ["host", "sessions"])

    assert result.exit_code != 0
    assert "No such command 'sessions'" in result.output


def test_host_stop_stops_sessions_before_daemon(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``connect stop`` posts stop_session before terminating the daemon."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    events: list[tuple[str, str]] = []

    def _fake_http_json(**kwargs: object) -> cli._HostHttpResult:
        """Record lifecycle requests and return minimal Omnigent responses."""
        method = str(kwargs["method"])
        path = str(kwargs["path"])
        events.append((method, path))
        if method == "GET" and path == "/v1/info":
            return cli._HostHttpResult(
                status_code=200, body={"session_list_scoped_archives": True}
            )
        if method == "GET" and path == "/v1/me":
            return _NON_ADMIN_ME
        if method == "GET" and path == "/v1/sessions":
            params = kwargs["params"]
            assert isinstance(params, dict)
            if params.get("kind") == "sub_agent":
                return cli._HostHttpResult(status_code=200, body={"data": []})
            assert params == {
                "limit": 1000,
                "include_archived": "true",
                "visibility": "mine",
            }
            return cli._HostHttpResult(
                status_code=200,
                body={
                    "data": [
                        {
                            "id": "conv_owned",
                            "host_id": "host_abc",
                            "status": "running",
                            "runner_id": "runner_abc",
                        },
                        {
                            "id": "conv_idle",
                            "host_id": "host_abc",
                            "status": "idle",
                            "runner_id": "runner_idle",
                        },
                        {
                            "id": "conv_failed",
                            "host_id": "host_abc",
                            "status": "failed",
                            "runner_id": "runner_failed",
                        },
                    ]
                },
            )
        # Stop resolves the session's host (any-replica metadata read) before
        # keying the stop event by it.
        if method == "GET" and path == "/v1/sessions/conv_owned":
            return cli._HostHttpResult(status_code=200, body={"host_id": "host_abc"})
        if method == "POST" and path == "/v1/sessions/conv_owned/events":
            return cli._HostHttpResult(status_code=200, body={"queued": False})
        raise AssertionError(f"unexpected request: {method} {path}")

    monkeypatch.setattr(cli, "_host_http_json", _fake_http_json)

    def _fake_terminate(record: cli._HostDaemonRecord, *, force: bool) -> None:
        """Record daemon termination without signaling a real process."""
        del force
        events.append(("TERM", record.target))

    monkeypatch.setattr(cli, "_terminate_daemon", _fake_terminate)

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com"],
    )

    assert result.exit_code == 0, result.output
    assert events == [
        ("GET", "/v1/info"),
        ("GET", "/v1/me"),
        ("GET", "/v1/sessions"),
        ("GET", "/v1/sessions"),
        ("GET", "/v1/sessions/conv_owned"),
        ("POST", "/v1/sessions/conv_owned/events"),
        ("TERM", "https://server.example.com"),
    ]
    assert "Stopping 1 active session(s)..." in result.output
    assert "Stopped session conv_owned (1/1)." in result.output
    assert "sessions_stopped=1" in result.output


def test_host_stop_bounds_parallel_session_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    """Graceful shutdown overlaps session stops without unbounded fan-out."""
    sessions = [{"id": f"conv_{index}", "status": "running"} for index in range(12)]

    def _fake_sessions(
        record: cli._HostDaemonRecord,
        *,
        connected_only: bool = False,
        include_sub_agents: bool = False,
    ) -> cli._DaemonSessionsResult:
        del record
        assert connected_only is False
        assert include_sub_agents is True
        return cli._DaemonSessionsResult(
            base_url="https://server.example.com",
            sessions=sessions,
            error=None,
        )

    monkeypatch.setattr(cli, "_sessions_for_daemon", _fake_sessions)
    active = 0
    peak = 0
    lock = threading.Lock()
    workers_started = threading.Event()
    release_workers = threading.Event()

    def _fake_stop(*, base_url: str, session_id: str) -> None:
        nonlocal active, peak
        assert base_url == "https://server.example.com"
        assert session_id.startswith("conv_")
        with lock:
            active += 1
            peak = max(peak, active)
            if active == cli._HOST_SESSION_STOP_MAX_WORKERS:
                workers_started.set()
        assert release_workers.wait(timeout=2)
        with lock:
            active -= 1

    monkeypatch.setattr(cli, "_stop_session_on_server", _fake_stop)
    record = cli._HostDaemonRecord(
        pid=42,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=None,
        started_at=1,
    )
    outcome: list[int] = []
    worker = threading.Thread(target=lambda: outcome.append(cli._stop_daemon_sessions(record)))
    worker.start()
    assert workers_started.wait(timeout=2)
    release_workers.set()
    worker.join(timeout=2)

    assert not worker.is_alive()
    assert outcome == [12]
    assert peak == cli._HOST_SESSION_STOP_MAX_WORKERS


def test_host_stop_failure_leaves_daemon_running(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed graceful session stop prevents daemon termination."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        cli,
        "_sessions_for_daemon",
        lambda record, *, connected_only=False, include_sub_agents=False: (
            cli._DaemonSessionsResult(
                base_url="https://server.example.com",
                sessions=[
                    {"id": "conv_ok", "status": "waiting"},
                    {"id": "conv_failed", "status": "running"},
                ],
                error=None,
            )
        ),
    )

    def _fake_stop(*, base_url: str, session_id: str) -> None:
        del base_url
        if session_id == "conv_failed":
            raise click.ClickException("runner unavailable")

    monkeypatch.setattr(cli, "_stop_session_on_server", _fake_stop)
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: pytest.fail("daemon terminated after a failed session stop"),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com"],
    )

    assert result.exit_code != 0
    assert "Failed session conv_failed" in result.output
    assert "Failed to stop 1 of 2 active session(s); daemon left running" in result.output


def test_host_stop_daemon_only_skips_session_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``connect stop --daemon-only`` terminates without HTTP session calls."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    terminated: list[str] = []
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: pytest.fail(f"unexpected HTTP call: {kwargs}"),
    )
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: terminated.append(record.target),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com", "--daemon-only"],
    )

    assert result.exit_code == 0, result.output
    assert terminated == ["https://server.example.com"]


def test_host_stop_session_list_timeout_points_at_force(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A session-list timeout names the flags that stop the daemon anyway.

    ``GET /v1/sessions`` is one of the slowest managed APIs, so the
    pre-check times out on healthy hosts. The failure has to name the
    escape hatch or the daemon looks unstoppable.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: cli._HostHttpResult(
            status_code=0,
            body="ReadTimeout: The read operation timed out",
        ),
    )
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: pytest.fail("daemon terminated despite the failure"),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com"],
    )

    assert result.exit_code != 0
    assert "ReadTimeout" in result.output
    assert "--force" in result.output
    assert "--daemon-only" in result.output


def test_host_stop_force_skips_session_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--force`` terminates immediately without making session API calls."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: pytest.fail(f"unexpected HTTP call: {kwargs}"),
    )
    terminated: list[str] = []
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: terminated.append(record.target),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert terminated == ["https://server.example.com"]
    assert "sessions_stopped=0" in result.output


def test_host_stop_unreachable_server_degrades_to_daemon_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dead server must not block a plain ``host stop``.

    When the session-list preflight hits connection refused, the server is
    gone and holds no sessions to stop; the stop should degrade to
    terminating the daemon instead of failing and stranding it until the
    user discovers ``--force``.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    # Identity normalization: the workspace-URL expansion probes the
    # network and has dedicated tests.
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: cli._HostHttpResult(
            status_code=0,
            body="ConnectError: [Errno 111] Connection refused",
            unreachable=True,
        ),
    )
    terminated: list[str] = []
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: terminated.append(record.target),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com"],
    )

    assert result.exit_code == 0, result.output
    assert terminated == ["https://server.example.com"]
    assert "sessions_stopped=0" in result.output
    assert "skipping session stop" in result.output


def test_host_stop_undiscoverable_local_server_degrades_to_daemon_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local daemon whose server vanished still stops without ``--force``.

    A local-mode record with no healthy server to discover and a
    confirmed-dead server process means the detached server is gone; a
    plain ``host stop`` should still terminate the daemon rather than
    error out.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(cli, "_local_server_confirmed_dead", lambda: True)
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: pytest.fail(f"unexpected HTTP call: {kwargs}"),
    )
    terminated: list[str] = []
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: terminated.append(record.target),
    )

    result = CliRunner().invoke(cli_group, ["host", "stop", "--server", ""])

    assert result.exit_code == 0, result.output
    assert terminated == ["local"]
    assert "sessions_stopped=0" in result.output


def test_host_stop_local_daemon_points_at_full_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Stopping the local daemon reminds the user the server stays up.

    ``host stop`` stops hosting only; the detached local server (web UI /
    history) keeps running, so a wedged server can look like it survived a
    restart. The command points at the full ``stop`` to clear that up.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(cli, "_local_server_confirmed_dead", lambda: True)
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: pytest.fail(f"unexpected HTTP call: {kwargs}"),
    )
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: cli._STOP_TERMINATED,
    )

    result = CliRunner().invoke(cli_group, ["host", "stop", "--server", ""])

    assert result.exit_code == 0, result.output
    assert "the local Omnigent server (web UI / history)" in result.output
    assert f"{cli.cli_invocation()} stop" in result.output


def test_host_stop_remote_daemon_omits_local_server_hint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A remote ``--server`` stop says nothing about a local server."""
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        cli,
        "_host_http_json",
        lambda **kwargs: pytest.fail(f"unexpected HTTP call: {kwargs}"),
    )
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: cli._STOP_TERMINATED,
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "the local Omnigent server" not in result.output
    assert f"{cli.cli_invocation()} stop" not in result.output


def test_host_stop_server_url_matches_local_daemon_serving_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``host stop --server <url>`` finds a local daemon serving that url.

    ``host --server <url>`` refuses to start when a local-mode daemon already
    serves ``<url>``, so ``host stop --server <url>`` must act on that same
    daemon. Without this it printed "No matching host daemon found" for the
    very daemon the start error called "already running", leaving the operator
    with no working recovery for the command the error pointed them at.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    # The local daemon must read as live for it to count as a conflict/target.
    monkeypatch.setattr(cli, "_daemon_owner_is_live", lambda record: True)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
        resolved_server_url="http://127.0.0.1:8123",
    )
    terminated: list[str] = []
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: terminated.append(record.target) or cli._STOP_TERMINATED,
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "http://127.0.0.1:8123", "--daemon-only", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "No matching host daemon found" not in result.output
    assert terminated == ["local"], result.output


def test_host_stop_foreign_daemon_reports_cleared_not_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A foreign-owned daemon is reported as cleared, never falsely "Stopped".

    ``host stop`` can only drop the shared registry record for a daemon owned
    by another user — it cannot signal the process (EPERM). It must say so
    rather than print the contradictory "Stopped ... daemon" summary next to
    the "owned by another user" warning.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: True)

    def _eperm_kill(pid: int, sig: int) -> None:
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(cli.os, "kill", _eperm_kill)

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com", "--daemon-only", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "owned by another user" in result.output
    assert "Cleared the registry record" in result.output
    assert "Stopped https://server.example.com daemon" not in result.output


def test_foreground_connect_foreign_daemon_gives_ownership_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A conflict with another user's daemon points at remedies that work.

    ``host stop`` cannot signal another user's process, so the "already
    running" error must say the daemon is owned by another user and name real
    recovery (ask them, or a private ``OMNIGENT_DATA_DIR``) instead of only
    telling the operator to run a stop that cannot help.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid == 4242)
    monkeypatch.setattr(cli, "_pid_is_foreign", lambda pid: True)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(
        "omnigent.host.connect.run_host_process",
        lambda server_url, **_kw: pytest.fail(f"unexpected foreground connect: {server_url}"),
    )

    result = CliRunner().invoke(
        cli_group,
        ["host", "--server", "https://server.example.com/"],
    )

    assert result.exit_code != 0
    assert "already running for this server" in result.output
    assert "pid=4242" in result.output
    assert "owned by another user" in result.output
    assert "OMNIGENT_DATA_DIR" in result.output


def test_host_stop_recycled_pid_reports_cleared_stale(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A recycled/dead pid record is reported as cleared, not "Stopped".

    The recorded pid is not the daemon that wrote the record, so there is no
    live daemon to stop; ``host stop`` drops the stale record and must say so.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
    )
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: False)

    def _forbidden_kill(pid: int, sig: int) -> None:
        raise AssertionError(f"os.kill({pid}, {sig}) reached for a recycled pid")

    monkeypatch.setattr(cli.os, "kill", _forbidden_kill)

    result = CliRunner().invoke(
        cli_group,
        ["host", "stop", "--server", "https://server.example.com", "--daemon-only", "--force"],
    )

    assert result.exit_code == 0, result.output
    assert "Cleared a stale registry record" in result.output
    assert "Stopped https://server.example.com daemon" not in result.output


def test_pid_is_foreign_classifies_kill_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``_pid_is_foreign`` maps kill(2) results: EPERM->foreign, else not."""

    def _kill(result: BaseException | None):
        def _inner(pid: int, sig: int) -> None:
            if result is not None:
                raise result

        return _inner

    monkeypatch.setattr(cli.os, "kill", _kill(PermissionError(1, "Operation not permitted")))
    assert cli._pid_is_foreign(4242) is True

    monkeypatch.setattr(cli.os, "kill", _kill(ProcessLookupError(3, "No such process")))
    assert cli._pid_is_foreign(4242) is False

    monkeypatch.setattr(cli.os, "kill", _kill(None))
    assert cli._pid_is_foreign(4242) is False


def test_host_http_json_marks_connection_refused_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loopback connect failure is classified unreachable.

    Binds and releases a loopback port so nothing is listening, then
    requests it: the ``ConnectError`` must surface as ``status_code=0``
    with ``unreachable=True`` (a timeout or HTTP error must not).
    """
    import socket

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(cli, "_host_http_headers_cache", {})
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    result = cli._host_http_json(
        base_url=f"http://127.0.0.1:{port}",
        method="GET",
        path="/v1/sessions",
        timeout_s=2.0,
    )

    assert result.status_code == 0
    assert result.unreachable is True
    assert "ConnectError" in str(result.body)


def test_host_stop_slow_local_server_with_live_pid_keeps_force_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A live-but-slow local server must not trigger the daemon-only degrade.

    ``local_server_url_if_healthy`` returns ``None`` on any ``/health``
    timeout or non-200 even while the server process is alive; that is a
    slow server, not a gone one, so the stop must fail loudly with the
    ``--force`` guidance instead of silently reaping the daemon and its
    record.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target="local",
        mode="local",
        server_url=None,
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(cli, "_local_server_confirmed_dead", lambda: False)
    monkeypatch.setattr(
        cli,
        "_terminate_daemon",
        lambda record, *, force: pytest.fail("daemon terminated despite a live server process"),
    )

    result = CliRunner().invoke(cli_group, ["host", "stop", "--server", ""])

    assert result.exit_code != 0
    assert "--force" in result.output


def test_local_server_confirmed_dead_requires_dead_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only a missing pidfile or a dead recorded PID counts as confirmed dead."""
    pid_path = tmp_path / "local_server.pid"
    monkeypatch.setattr("omnigent.host.local_server._LOCAL_SERVER_PID_PATH", pid_path)

    # Missing pidfile: no recorded server that could still be alive.
    assert cli._local_server_confirmed_dead() is True

    # Corrupt pidfile: the server's state is unknown, not provably dead.
    pid_path.write_text("not-a-pid\n")
    assert cli._local_server_confirmed_dead() is False

    # Valid pidfile: liveness of the recorded PID decides.
    pid_path.write_text("4242\n6767\n")
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    assert cli._local_server_confirmed_dead() is False

    monkeypatch.setattr(cli, "_pid_alive", lambda pid: False)
    assert cli._local_server_confirmed_dead() is True


def test_host_http_json_loopback_timeout_is_not_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loopback timeout stays ``unreachable=False`` — slow is not gone."""
    import httpx

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(cli, "_host_http_headers_cache", {})

    class _TimingOutClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _TimingOutClient:
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def request(self, *args: Any, **kwargs: Any) -> None:
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr(httpx, "Client", _TimingOutClient)

    result = cli._host_http_json(
        base_url="http://127.0.0.1:6767",
        method="GET",
        path="/v1/sessions",
        timeout_s=2.0,
    )

    assert result.status_code == 0
    assert result.unreachable is False
    assert "ReadTimeout" in str(result.body)


def test_host_http_json_loopback_http_error_is_not_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A loopback HTTP 500 stays ``unreachable=False`` — erroring is not gone."""
    import httpx

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(cli, "_host_http_headers_cache", {})

    class _Response:
        status_code = 500

        @staticmethod
        def json() -> dict[str, str]:
            return {"detail": "internal error"}

    class _ErroringClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _ErroringClient:
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def request(self, *args: Any, **kwargs: Any) -> _Response:
            return _Response()

    monkeypatch.setattr(httpx, "Client", _ErroringClient)

    result = cli._host_http_json(
        base_url="http://127.0.0.1:6767",
        method="GET",
        path="/v1/sessions",
        timeout_s=2.0,
    )

    assert result.status_code == 500
    assert result.unreachable is False


def test_host_http_json_remote_connect_failure_is_not_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connect failure against a remote host keeps ``unreachable=False``.

    DNS hiccups, network blips, or TLS faults can be transient against a
    live remote server, so the auto-degrade must stay restricted to
    loopback targets; remote failures keep the loud ``--force`` guidance.
    """
    import httpx

    monkeypatch.setenv("OMNIGENT_REMOTE_AUTH_TOKEN", "test-token")
    monkeypatch.setattr(cli, "_host_http_headers_cache", {})

    class _RefusingClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        def __enter__(self) -> _RefusingClient:
            return self

        def __exit__(self, *exc_info: object) -> None:
            return None

        def request(self, *args: Any, **kwargs: Any) -> None:
            raise httpx.ConnectError("[Errno -2] Name or service not known")

    monkeypatch.setattr(httpx, "Client", _RefusingClient)

    result = cli._host_http_json(
        base_url="https://server.example.com",
        method="GET",
        path="/v1/sessions",
        timeout_s=2.0,
    )

    assert result.status_code == 0
    assert result.unreachable is False
    assert "ConnectError" in str(result.body)


def test_fetch_session_pages_mid_pagination_failure_is_not_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mid-pagination connect failure is never classified unreachable.

    A server that already served page one is provably alive, so a failure
    on a later page must surface as a plain error (keeping the ``--force``
    guidance) rather than triggering the daemon-only degrade and silently
    skipping the already-listed live sessions.
    """
    calls: list[str | None] = []

    def _fake_host_http_json(**kwargs: Any) -> cli._HostHttpResult:
        after = kwargs["params"].get("after")
        calls.append(after)
        if after is None:
            return cli._HostHttpResult(
                status_code=200,
                body={
                    "data": [{"id": "conv_abc123", "status": "running"}],
                    "last_id": "conv_abc123",
                    "has_more": True,
                },
            )
        return cli._HostHttpResult(
            status_code=0,
            body="ConnectError: [Errno 111] Connection refused",
            unreachable=True,
        )

    monkeypatch.setattr(cli, "_host_http_json", _fake_host_http_json)

    result = cli._fetch_session_pages(
        base_url="http://127.0.0.1:6767",
        connected_only=False,
    )

    assert calls == [None, "conv_abc123"]
    assert result.error is not None
    assert result.unreachable is False


def test_host_stop_session_stops_only_named_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``connect stop-session`` posts stop events only for requested ids."""
    stopped: list[str] = []
    monkeypatch.setattr(cli, "_load_effective_config", dict)

    def _fake_stop_session(*, base_url: str, session_id: str) -> None:
        """Record requested session stops without making HTTP calls."""
        assert base_url == "https://server.example.com"
        stopped.append(session_id)

    monkeypatch.setattr(cli, "_stop_session_on_server", _fake_stop_session)

    result = CliRunner().invoke(
        cli_group,
        [
            "host",
            "--server",
            "https://server.example.com",
            "stop-session",
            "conv_a",
            "conv_b",
        ],
    )

    assert result.exit_code == 0, result.output
    assert stopped == ["conv_a", "conv_b"]


def test_stop_session_keys_event_by_resolved_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``stop-session`` resolves the session's host and keys the stop event by it.

    A standalone ``omni host stop-session`` process has an empty session→host
    map, so it reads the host from the session record first; the stop_session
    event is a server→runner forward that must reach the replica holding the
    runner's tunnel. A metadata GET (any replica) precedes it, and the POST
    carries ``host_id`` from that record.
    """
    calls: list[dict[str, object]] = []

    def _fake_http_json(**kwargs: object) -> cli._HostHttpResult:
        calls.append(kwargs)
        if kwargs["method"] == "GET":
            return cli._HostHttpResult(status_code=200, body={"host_id": "host_bea4"})
        return cli._HostHttpResult(status_code=202, body={})

    monkeypatch.setattr(cli, "_host_http_json", _fake_http_json)

    cli._stop_session_on_server(base_url="https://ws/api/2.0/omnigent", session_id="conv_1")

    get_call = next(c for c in calls if c["method"] == "GET")
    post_call = next(c for c in calls if c["method"] == "POST")
    # Host resolved from the session record, then the stop event is keyed by it.
    assert get_call["path"] == "/v1/sessions/conv_1"
    assert post_call["path"] == "/v1/sessions/conv_1/events"
    assert post_call["host_id"] == "host_bea4"


def test_ensure_backend_remote_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    """A remote URL ensures a daemon for it and returns the normalized URL."""
    calls: list[str | None] = []
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda s: calls.append(s))
    # Identity normalization: the workspace-URL expansion probes the
    # network and has dedicated tests.
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", lambda server: None)

    result = _ensure_backend("https://example.databricksapps.com/")

    assert result == "https://example.databricksapps.com"
    # The daemon receives the normalized (slash-stripped) URL so its
    # pidfile target matches what later commands compute.
    assert calls == ["https://example.databricksapps.com"]


def test_ensure_backend_local_discovers_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """No URL ensures a ``--local`` daemon and returns the discovered URL.

    The CLI does not start the server itself — it discovers the URL the
    daemon's server published. ``_ensure_host_daemon`` must be called with
    ``None`` (local mode).
    """
    calls: list[str | None] = []
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda s: calls.append(s))
    monkeypatch.setattr(cli, "_discover_local_server_url", lambda: "http://127.0.0.1:8123")

    assert _ensure_backend(None) == "http://127.0.0.1:8123"
    assert _ensure_backend("") == "http://127.0.0.1:8123"
    assert calls == [None, None]


def test_ensure_backend_defaults_scheme_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """A schemeless ``--server`` URL is defaulted to https before expansion.

    Covers run / claude / codex / chat, which all resolve ``--server``
    through ``_ensure_backend``; the guide hands out schemeless URLs.
    """
    seen: list[str] = []
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda s: False)
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))
    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", lambda server: None)

    result = _ensure_backend("dbc-x.cloud.databricks.com/omnigent")

    # Scheme defaulted to https before the workspace expansion ran.
    assert seen == ["https://dbc-x.cloud.databricks.com/omnigent"]
    assert result == _expand_marker("https://dbc-x.cloud.databricks.com/omnigent")


def test_discover_local_server_url_returns_when_healthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery returns as soon as the local server answers health."""
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123")
    assert _discover_local_server_url(timeout=1.0) == "http://127.0.0.1:8123"


def test_discover_local_server_url_raises_when_daemon_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the daemon exits before its server is ready, fail loud (not hang)."""
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(cli, "_host_daemon_alive", lambda: False)
    with pytest.raises(click.ClickException, match="exited before"):
        _discover_local_server_url(timeout=5.0)


def _fake_run_claude_native_capture(captured: dict[str, object]) -> Any:
    """Build a ``run_claude_native`` stub that records its kwargs.

    :param captured: Dict the stub writes recorded kwargs into.
    :returns: Stub callable that accepts arbitrary kwargs.
    """

    def _stub(**kwargs: object) -> None:
        captured.update(kwargs)

    return _stub


def test_claude_command_routes_server_through_ensure_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``omnigent claude --server ""`` resolves via ``_ensure_backend``.

    The empty/local value must be turned into the concrete daemon-backed URL
    and passed to ``run_claude_native`` — never forwarded raw.
    """
    monkeypatch.setattr("omnigent.cli._load_effective_config", dict)
    monkeypatch.setattr(
        "omnigent.cli._ensure_backend",
        lambda server: "http://127.0.0.1:8123",
    )
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.main.run_claude_native",
        _fake_run_claude_native_capture(captured),
    )

    result = CliRunner().invoke(cli_group, ["claude", "--server", ""])

    assert result.exit_code == 0, result.output
    assert captured["server"] == "http://127.0.0.1:8123"


def _capture_run_chat(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    """Patch ``run_chat`` to record kwargs and return the capture dict.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: Dict populated with ``run_chat`` kwargs on invocation.
    """
    captured: dict[str, object] = {}

    def _stub(**kwargs: object) -> None:
        captured.update(kwargs)

    monkeypatch.setattr("omnigent.chat.run_chat", _stub)
    return captured


def test_run_reads_server_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run`` uses ``server`` from config when ``--server`` is omitted.

    Regression: ``run`` previously read only ``auto_open_conversation``
    from config and dropped ``server`` / ``model``, so a configured
    default server was silently ignored (unlike ``run``). The value must
    reach ``run_chat`` as ``server_url``.
    """
    monkeypatch.setattr(
        "omnigent.cli._load_effective_config",
        lambda: {
            "server": "https://config-default.example.com",
            "model": "databricks-claude-sonnet-4-6",
        },
    )
    captured = _capture_run_chat(monkeypatch)

    result = CliRunner().invoke(cli_group, ["run", "tests/resources/examples/hello_world.yaml"])

    assert result.exit_code == 0, result.output
    assert captured["server_url"] == "https://config-default.example.com"
    assert captured["model"] == "databricks-claude-sonnet-4-6"


def test_run_explicit_server_overrides_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """An explicit ``--server`` wins over the configured default."""
    monkeypatch.setattr(
        "omnigent.cli._load_effective_config",
        lambda: {"server": "https://config-default.example.com"},
    )
    captured = _capture_run_chat(monkeypatch)

    result = CliRunner().invoke(
        cli_group,
        [
            "run",
            "tests/resources/examples/hello_world.yaml",
            "--server",
            "https://explicit.example.com",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["server_url"] == "https://explicit.example.com"


# ── Databricks-fronted server auth pre-flight ───────────────────────


def _databricks_probe_response(status_code: int) -> object:
    """Build a real httpx.Response shaped like the Apps edge answer.

    :param status_code: ``200`` for an authenticated probe, ``302`` for
        the edge's OAuth redirect.
    :returns: A real :class:`httpx.Response` so the production header
        and redirect parsing run for real.
    """
    import httpx

    headers = (
        {"location": ("https://example.databricks.com/oidc/oauth2/v2.0/authorize?client_id=x")}
        if status_code == 302
        else {}
    )
    return httpx.Response(
        status_code,
        headers=headers,
        request=httpx.Request("GET", "https://myapp-1234.aws.databricksapps.com/v1/me"),
    )


def _patch_auth_preflight(
    monkeypatch: pytest.MonkeyPatch,
    *,
    probe_status: int,
    tty: bool,
) -> list[str]:
    """Wire the pre-flight's collaborators for one scripted run.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param probe_status: Status the ``/v1/me`` probe answers with.
    :param tty: What ``sys.stdin.isatty()`` reports.
    :returns: Capture list of ``_databricks_login`` invocations
        (``"<server> <workspace>"`` strings).
    """
    import httpx

    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {},
    )
    monkeypatch.setattr(httpx, "get", lambda url, **kw: _databricks_probe_response(probe_status))
    # Scripted unauthenticated probes must not discover real SDK/CLI credentials.
    monkeypatch.setattr(
        cli, "_databricks_workspace_auth_info", lambda workspace, org_id=None: None
    )
    monkeypatch.setattr(cli, "_workspace_api_server_url", lambda server: server.rstrip("/"))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: tty)
    login_calls: list[str] = []

    def _capture_login(server: str, workspace_host: str, org_id: str | None = None) -> None:
        login_calls.append(f"{server} {workspace_host}")

    monkeypatch.setattr(cli, "_databricks_login", _capture_login)
    return login_calls


def test_ensure_backend_databricks_preflight_runs_login_on_tty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unauthenticated Databricks-fronted server triggers the login flow.

    Without this, the run continues and dies much later in session-create
    with an opaque "non-JSON response (status=302)" traceback.
    """
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=302, tty=True)
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: False)

    result = _ensure_backend("https://myapp-1234.aws.databricksapps.com/")

    # The login flow ran for the probed server + parsed workspace, then
    # the run continued normally with the normalized URL.
    assert login_calls == [
        "https://myapp-1234.aws.databricksapps.com https://example.databricks.com"
    ]
    assert result == "https://myapp-1234.aws.databricksapps.com"


def test_ensure_backend_databricks_preflight_hints_headless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Headless invocations get the exact login command, not a browser."""
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=302, tty=False)
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: False)

    with pytest.raises(click.ClickException) as exc:
        _ensure_backend("https://myapp-1234.aws.databricksapps.com")

    assert "omnigent login https://myapp-1234.aws.databricksapps.com" in str(exc.value)
    # No browser flow attempted off-TTY.
    assert login_calls == []


def test_ensure_backend_databricks_preflight_skips_when_authenticated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 probe (valid creds / header mode) never invokes login."""
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=200, tty=True)
    daemon_calls: list[str | None] = []
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: daemon_calls.append(server))

    result = _ensure_backend("https://myapp-1234.aws.databricksapps.com")

    assert login_calls == []
    assert result == "https://myapp-1234.aws.databricksapps.com"
    assert daemon_calls == [result]


_SIGN_IN_APP_SERVER = "https://app.example.com"
_HOST_OFFLINE = cli._HostHttpResult(status_code=200, body={"status": "offline"})
_TEARDOWN_REASON = "it started before sign-in renewed the credential"


def _patch_daemon_lifecycle_during_sign_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    captured: dict[str, object],
    *,
    daemon_exits_during_sign_in: bool = False,
    host_status: cli._HostHttpResult = _HOST_OFFLINE,
    concurrent_daemon_pid: int | None = None,
    successor_during_grace_pid: int | None = None,
    teardown_stops_daemon: bool = True,
) -> list[str]:
    """Script a Databricks Apps launch whose sign-in renews the refused credential.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temp dir for the daemon registry.
    :param captured: Dict the daemon spawn stub records into.
    :param daemon_exits_during_sign_in: Whether the daemon this launch spawned
        exits while the user signs in, as a fresh daemon does after a few
        refused dials.
    :param host_status: What the server answers for the daemon's host row.
    :param concurrent_daemon_pid: Pid of another invocation's daemon that claims
        the record first, or ``None`` when this launch's daemon claims it.
    :param successor_during_grace_pid: Pid of another invocation's daemon that
        claims the record after this launch's daemon exits during the
        reconnect grace, or ``None``.
    :param teardown_stops_daemon: Whether ``_terminate_host_unit`` stops it.
    :returns: Reasons passed to ``_terminate_host_unit``.
    """
    _patch_auth_preflight(monkeypatch, probe_status=302, tty=True)
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    monkeypatch.setattr(cli, "_host_daemon_pids_spawned_here", set())
    spawn_stub = cli.subprocess.Popen
    daemon_spawned = threading.Event()

    def _spawn_with_distinct_pid(args: list[str], **kwargs: Any) -> _Proc:
        proc = spawn_stub(args, **kwargs)
        calls = captured["calls"]
        assert isinstance(calls, list)
        proc.pid = 7000 + len(calls)
        daemon_spawned.set()
        return proc

    monkeypatch.setattr(cli.subprocess, "Popen", _spawn_with_distinct_pid)
    if concurrent_daemon_pid is not None:
        claim_stub = cli._wait_for_daemon_claim

        def _claim_by_concurrent_daemon(
            target: str, spawned: cli._SpawnedDaemonProcess, **kwargs: object
        ) -> cli._HostDaemonRecord | None:
            winner = cli._SpawnedDaemonProcess(
                pid=concurrent_daemon_pid, log_path=spawned.log_path
            )
            return claim_stub(target, winner, **kwargs)

        monkeypatch.setattr(cli, "_wait_for_daemon_claim", _claim_by_concurrent_daemon)
    exited: set[int] = set()
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: pid not in exited)

    def _probe(record: cli._HostDaemonRecord, **_kw: object) -> cli._HostHttpResult:
        if successor_during_grace_pid is not None and record.pid not in exited:
            exited.add(record.pid)
            _write_daemon_registry_record(
                tmp_path,
                pid=successor_during_grace_pid,
                target=_SIGN_IN_APP_SERVER,
                mode="server",
                server_url=_SIGN_IN_APP_SERVER,
                log_path=str(tmp_path / "successor.log"),
                config_sig=cli.server_config_signature(include_features=False),
            )
        return host_status

    monkeypatch.setattr(cli, "_daemon_host_status_probe", _probe)
    monkeypatch.setattr(cli, "_DAEMON_RECONNECT_GRACE_S", 0.0)
    torn_down: list[str] = []

    def _terminate(record: cli._HostDaemonRecord, *, reason: str) -> None:
        torn_down.append(reason)
        if teardown_stops_daemon:
            exited.add(record.pid)

    monkeypatch.setattr(cli, "_terminate_host_unit", _terminate)

    def _sign_in(server: str, workspace_host: str, org_id: str | None = None) -> None:
        if daemon_exits_during_sign_in and daemon_spawned.wait(timeout=10):
            exited.add(7001)

    monkeypatch.setattr(cli, "_databricks_login", _sign_in)
    return torn_down


def _spawned_pids(captured: dict[str, object]) -> list[int]:
    calls = captured.get("calls", [])
    assert isinstance(calls, list)
    return [proc.pid for proc in calls]


@pytest.mark.parametrize(
    ("daemon_exits_during_sign_in", "expected_teardowns"),
    [
        pytest.param(True, [], id="daemon-exited"),
        pytest.param(False, [_TEARDOWN_REASON], id="daemon-offline"),
    ],
)
def test_ensure_backend_replaces_daemon_started_before_sign_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    daemon_exits_during_sign_in: bool,
    expected_teardowns: list[str],
) -> None:
    """A daemon that dialed with the refused credential is replaced after sign-in.

    Otherwise the launch waits for a host that never connects, even though
    sign-in succeeded, and only a rerun recovers.
    """
    captured: dict[str, object] = {}
    torn_down = _patch_daemon_lifecycle_during_sign_in(
        monkeypatch,
        tmp_path,
        captured,
        daemon_exits_during_sign_in=daemon_exits_during_sign_in,
    )

    _ensure_backend(_SIGN_IN_APP_SERVER)

    assert _spawned_pids(captured) == [7001, 7002]
    assert torn_down == expected_teardowns
    record = cli._find_daemon_record(_SIGN_IN_APP_SERVER)
    assert record is not None and record.pid == 7002


@pytest.mark.parametrize(
    "host_status",
    [
        pytest.param(cli._HostHttpResult(status_code=200, body={"status": "online"}), id="online"),
        pytest.param(
            cli._HostHttpResult(status_code=401, body={"detail": "unauthorized"}), id="rejected"
        ),
        pytest.param(cli._HostHttpResult(status_code=0, body="timed out"), id="unreachable"),
    ],
)
def test_ensure_backend_keeps_own_daemon_unless_server_reports_it_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host_status: cli._HostHttpResult
) -> None:
    """Only the server's offline answer replaces this launch's daemon after sign-in."""
    captured: dict[str, object] = {}
    torn_down = _patch_daemon_lifecycle_during_sign_in(
        monkeypatch, tmp_path, captured, host_status=host_status
    )

    _ensure_backend(_SIGN_IN_APP_SERVER)

    assert _spawned_pids(captured) == [7001]
    assert torn_down == []


@pytest.mark.parametrize(
    ("started_at", "log_path"),
    [
        pytest.param(100, "daemon.log", id="earlier-launch"),
        pytest.param(None, "daemon.log", id="same-second"),
        pytest.param(None, None, id="foreground"),
    ],
)
def test_ensure_backend_reuses_older_daemon_after_sign_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    started_at: int | None,
    log_path: str | None,
) -> None:
    """A daemon this launch did not spawn keeps its sessions when sign-in renews the credential.

    An established daemon retries refused dials and picks up the new credential.
    """
    captured: dict[str, object] = {}
    torn_down = _patch_daemon_lifecycle_during_sign_in(monkeypatch, tmp_path, captured)
    _write_daemon_registry_record(
        tmp_path,
        pid=4242,
        target=_SIGN_IN_APP_SERVER,
        mode="server",
        server_url=_SIGN_IN_APP_SERVER,
        log_path=None if log_path is None else str(tmp_path / log_path),
        started_at=int(cli.time.time()) if started_at is None else started_at,
        config_sig=cli.server_config_signature(include_features=False),
    )

    _ensure_backend(_SIGN_IN_APP_SERVER)

    assert _spawned_pids(captured) == []
    assert torn_down == []


@pytest.mark.parametrize(
    "successor",
    [
        pytest.param({"concurrent_daemon_pid": 4343}, id="claimed-at-start"),
        pytest.param({"successor_during_grace_pid": 4343}, id="claimed-during-grace"),
    ],
)
def test_ensure_backend_reuses_concurrent_daemon_after_sign_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, successor: dict[str, int]
) -> None:
    """Another invocation's daemon that claimed the record during sign-in is kept."""
    captured: dict[str, object] = {}
    torn_down = _patch_daemon_lifecycle_during_sign_in(
        monkeypatch, tmp_path, captured, **successor
    )

    _ensure_backend(_SIGN_IN_APP_SERVER)

    assert _spawned_pids(captured) == [7001]
    assert torn_down == []
    record = cli._find_daemon_record(_SIGN_IN_APP_SERVER)
    assert record is not None and record.pid == 4343


def test_ensure_backend_reports_offline_daemon_that_does_not_stop(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A replacement is not started alongside an offline daemon that survives teardown."""
    captured: dict[str, object] = {}
    torn_down = _patch_daemon_lifecycle_during_sign_in(
        monkeypatch, tmp_path, captured, teardown_stops_daemon=False
    )

    with pytest.raises(click.ClickException, match="did not stop") as raised:
        _ensure_backend(_SIGN_IN_APP_SERVER)

    assert "host stop --server https://app.example.com --force" in raised.value.message
    assert _spawned_pids(captured) == [7001]
    assert torn_down == [_TEARDOWN_REASON]


@pytest.mark.parametrize(
    ("later_status", "stays_offline", "judged_at_s"),
    [
        pytest.param(_HOST_OFFLINE, True, 5.0, id="offline"),
        pytest.param(
            cli._HostHttpResult(status_code=200, body={"status": "online"}),
            False,
            1.0,
            id="online",
        ),
        pytest.param(
            cli._HostHttpResult(status_code=401, body={"detail": "unauthorized"}),
            False,
            1.0,
            id="rejected",
        ),
        pytest.param(
            cli._HostHttpResult(status_code=0, body="timed out"), False, 1.0, id="unreachable"
        ),
    ],
)
def test_daemon_host_stays_offline_through_grace(
    monkeypatch: pytest.MonkeyPatch,
    later_status: cli._HostHttpResult,
    stays_offline: bool,
    judged_at_s: float,
) -> None:
    """Only a host reported offline for the whole grace counts as offline."""
    clock = [0.0]

    def _advance(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=_advance))
    monkeypatch.setattr(cli, "_DAEMON_RECONNECT_GRACE_S", 5.0)
    replies = [_HOST_OFFLINE, _HOST_OFFLINE]
    monkeypatch.setattr(
        cli,
        "_daemon_host_status_probe",
        lambda record, **_kw: replies.pop(0) if replies else later_status,
    )

    assert cli._daemon_host_stays_offline(_online_record()) is stays_offline
    assert clock[0] == judged_at_s


@pytest.mark.parametrize("refresh_credentials", [False, True])
@pytest.mark.parametrize("use_pin", [False, True])
def test_databricks_preflight_rejects_workspace_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, refresh_credentials: bool, use_pin: bool
) -> None:
    """A successful cached or refreshed bearer cannot validate the wrong workspace."""
    import httpx

    from omnigent.cli_auth import pin_databricks_org_id, store_databricks_auth

    server = "https://example.databricks.com/api/2.0/omnigent"
    auth_file = tmp_path / "auth_tokens.json"
    monkeypatch.setattr("omnigent.cli_auth._token_file_path", lambda: auth_file)
    store_databricks_auth(
        server, "https://example.databricks.com", org_id="123456" if use_pin else "123"
    )
    original_auth = auth_file.read_bytes()
    if use_pin:
        pin_databricks_org_id(server, "123")
    responses = []
    if refresh_credentials:
        responses.append(
            httpx.Response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'})
        )
    responses.append(httpx.Response(200, headers={"x-databricks-org-id": "123456"}))
    monkeypatch.setattr(httpx, "get", lambda url, **kwargs: responses.pop(0))
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda **kwargs: {"Authorization": "Bearer cached", "X-Databricks-Org-Id": "123"},
    )
    monkeypatch.setattr(
        cli,
        "_databricks_workspace_auth_info",
        lambda workspace, org_id=None: cli._DatabricksWorkspaceAuthInfo(
            token="fresh", profile_name=None
        ),
    )
    monkeypatch.setattr(cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("login"))

    with pytest.raises(
        click.ClickException, match=r"Requested workspace 123,.*reports workspace 123456\."
    ):
        cli._ensure_databricks_server_auth(server, non_interactive=True)

    assert not responses
    assert auth_file.read_bytes() == original_auth


@pytest.mark.parametrize("selected_org_id", [None, "123"])
def test_databricks_preflight_remembers_verified_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, selected_org_id: str | None
) -> None:
    """An authenticated probe remembers a matching or newly discovered workspace."""
    import httpx

    from omnigent.cli_auth import pin_databricks_org_id, store_token

    server = "https://example.databricks.com/api/2.0/omnigent"
    auth_file = tmp_path / "auth_tokens.json"
    monkeypatch.setattr("omnigent.cli_auth._token_file_path", lambda: auth_file)
    store_token(server, "saved-token", user_id="alice@example.com", expires_at=0)
    if selected_org_id:
        pin_databricks_org_id(server, selected_org_id)
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **kwargs: httpx.Response(200, headers={"x-databricks-org-id": "123"}),
    )
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **kwargs: {})

    cli._ensure_databricks_server_auth(server, non_interactive=True)

    saved = json.loads(auth_file.read_text())[server]
    assert saved["org_id"] == "123"
    assert saved["token"] == "saved-token"


_TWO_PROFILE_WORKSPACE = "https://example.databricks.com"
_TWO_PROFILE_SERVER = f"{_TWO_PROFILE_WORKSPACE}/api/2.0/omnigent"


def _two_profile_databricks_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    profiles: list[str],
    signed_in: set[str],
    accepted: str,
) -> list[str]:
    """Run the real pre-flight against two CLI profiles for one workspace.

    :param profiles: Profile names, in ``~/.databrickscfg`` order.
    :param signed_in: Profiles whose CLI login is live; the browser login adds ``profiles[0]``.
    :param accepted: The profile whose token the server accepts.
    :returns: The profiles ``databricks auth token`` was called for, in order.
    """
    import httpx

    from omnigent import chat
    from omnigent.cli_auth import pin_databricks_org_id, store_databricks_auth
    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "".join(
            f"[{name}]\nhost = {_TWO_PROFILE_WORKSPACE}\nauth_type = databricks-cli\n"
            for name in profiles
        )
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.delenv(chat._REMOTE_AUTH_TOKEN_ENV, raising=False)
    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path", lambda: tmp_path / "auth_tokens.json"
    )
    store_databricks_auth(_TWO_PROFILE_SERVER, _TWO_PROFILE_WORKSPACE, org_id="123")
    pin_databricks_org_id(_TWO_PROFILE_SERVER, "123")
    minted: list[str] = []

    def _cli(args: list[str], **kwargs: object) -> SimpleNamespace:
        profile = args[args.index("--profile") + 1]
        minted.append(profile)
        if profile not in signed_in:
            return SimpleNamespace(returncode=1, stdout="", stderr="refresh token is invalid")
        token = json.dumps({"access_token": f"{profile}-token"})
        return SimpleNamespace(returncode=0, stdout=token, stderr="")

    def _get(url: str, **kwargs: object) -> httpx.Response:
        headers = kwargs.get("headers")
        if (
            isinstance(headers, dict)
            and headers.get("Authorization") == f"Bearer {accepted}-token"
        ):
            return httpx.Response(200, headers={"x-databricks-org-id": "123"}, json={})
        return httpx.Response(401, headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'})

    def _no_sdk(**kwargs: str) -> object:
        raise ValueError("default auth: cannot configure default credentials")

    monkeypatch.setattr(databricks_executor, "_sdk_config", _no_sdk)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _cli)
    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(
        cli, "_run_databricks_browser_login", lambda host, org_id=None: signed_in.add(profiles[0])
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    return minted


def test_databricks_preflight_remembers_the_profile_the_server_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next launch goes straight to the profile the server accepted, skipping the stale one."""
    from omnigent import chat
    from omnigent.inner.databricks_executor import _remembered_profiles

    minted = _two_profile_databricks_login(
        tmp_path, monkeypatch, profiles=["stale", "live"], signed_in={"live"}, accepted="live"
    )

    cli._ensure_databricks_server_auth(_TWO_PROFILE_SERVER, non_interactive=True)
    assert minted == ["stale", "live"]
    assert _remembered_profiles() == {"example.databricks.com": "live"}

    chat._databricks_auth_cache.clear()  # the next launch is a new process
    minted.clear()
    cli._ensure_databricks_server_auth(_TWO_PROFILE_SERVER, non_interactive=True)
    assert minted == ["live"]


def test_databricks_login_recovery_ignores_a_remembered_profile_the_server_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a refusal, the browser login's fresh profile is verified, remembered and reused."""
    from omnigent import chat
    from omnigent.inner.databricks_executor import _remember_profile, _remembered_profiles

    minted = _two_profile_databricks_login(
        tmp_path, monkeypatch, profiles=["acme", "other"], signed_in={"other"}, accepted="acme"
    )
    _remember_profile(_TWO_PROFILE_WORKSPACE, "other")  # accepted before, refused now
    refused = chat._shared_token_source(_TWO_PROFILE_SERVER)

    cli._ensure_databricks_server_auth(_TWO_PROFILE_SERVER)

    assert _remembered_profiles() == {"example.databricks.com": "acme"}
    shared = chat._shared_token_source(_TWO_PROFILE_SERVER)
    assert shared is not refused
    minted.clear()
    assert shared.current_token() == "acme-token"
    assert minted == [], "the next client minted again instead of reusing the verified login"


def test_databricks_preflight_keeps_explicit_selector_for_inline_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inline browser login must use the workspace selected before URL normalization."""
    _patch_auth_preflight(monkeypatch, probe_status=302, tty=True)
    selectors: list[str | None] = []
    monkeypatch.setattr(
        cli,
        "_databricks_login",
        lambda server, workspace, org_id=None: selectors.append(org_id),
    )
    resolved = cli._resolve_server_url("https://example.databricks.com/api/2.0/omnigent?o=123")

    cli._ensure_databricks_server_auth(resolved.api_base)

    assert selectors == ["123"]


def test_databricks_preflight_silent_sdk_refresh_skips_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh SDK token recovers an expired Databricks Apps session silently."""
    import httpx

    responses = iter([_databricks_probe_response(302), _databricks_probe_response(200)])
    requests: list[dict[str, object]] = []
    stored: list[tuple[str, str, str | None]] = []
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {"Authorization": "Bearer expired"},
    )

    def _get(url: str, **kwargs: object) -> object:
        requests.append(kwargs)
        return next(responses)

    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(
        cli,
        "_databricks_workspace_auth_info",
        lambda workspace, org_id=None: cli._DatabricksWorkspaceAuthInfo(
            token="fresh-token", profile_name=None
        ),
    )
    monkeypatch.setattr(cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("login"))
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda server: "123")

    def _store(
        server: str,
        workspace: str,
        user_id: str | None = None,
        org_id: str | None = None,
    ) -> None:
        stored.append((server, workspace, org_id))

    monkeypatch.setattr("omnigent.cli_auth.store_databricks_auth", _store)

    assert cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert requests[1]["headers"] == {
        "Authorization": "Bearer fresh-token",
        "User-Agent": client_user_agent(),
    }
    assert requests[1]["params"] == {"o": "123"}
    assert stored == [(_HOST_DATABRICKS_SERVER, "https://example.databricks.com", "123")]


def test_databricks_preflight_uses_cli_workspace_id_for_workspace_mount(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``omni host`` routes workspace-hosted auth with the CLI profile workspace id."""
    import httpx

    server = "https://example.databricks.com/api/2.0/omnigent"
    requests: list[dict[str, object]] = []
    stored: list[tuple[str, str, str | None]] = []
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[expired]\n"
        "host = https://example.databricks.com\n"
        "workspace_id = 111\n"
        "auth_type = databricks-cli\n"
        "[fresh]\n"
        "host = https://example.databricks.com\n"
        "workspace_id = 4242424242424242\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))

    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {},
    )
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda server: None)
    monkeypatch.setattr(
        cli,
        "_databricks_workspace_auth_info",
        lambda workspace, org_id=None: cli._DatabricksWorkspaceAuthInfo(
            token="fresh-token", profile_name="fresh"
        ),
    )
    monkeypatch.setattr(cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("login"))

    def _get(url: str, **kwargs: object) -> httpx.Response:
        requests.append(kwargs)
        if len(requests) == 1:
            return httpx.Response(
                401,
                headers={"www-authenticate": 'Bearer realm="DatabricksRealm"'},
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200,
            content=json.dumps({"user_id": "alice@example.com"}).encode(),
            request=httpx.Request("GET", url),
        )

    def _store(
        server: str,
        workspace: str,
        user_id: str | None = None,
        org_id: str | None = None,
    ) -> None:
        stored.append((server, workspace, org_id))

    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr("omnigent.cli_auth.store_databricks_auth", _store)

    cli._ensure_databricks_server_auth(server, non_interactive=True)

    assert requests[1]["headers"] == {
        "Authorization": "Bearer fresh-token",
        "User-Agent": client_user_agent(),
    }
    assert requests[1]["params"] == {"o": "4242424242424242"}
    assert stored == [(server, "https://example.databricks.com", "4242424242424242")]


def test_databricks_preflight_refresh_handles_duplicate_workspace_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``omnigent host`` preflight avoids ambiguous host-keyed token lookup.

    When two ``~/.databrickscfg`` profiles point at the same workspace, the
    Databricks SDK's ``Config(profile=...)`` path can still shell out to
    ``databricks auth token --host ...``. The preflight refresh must recover by
    pinning the CLI token call to ``--profile``.
    """
    import httpx

    from omnigent.inner import databricks_executor

    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(
        "[expired]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
        "[fresh]\n"
        "host = https://example.databricks.com\n"
        "auth_type = databricks-cli\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {"Authorization": "Bearer expired-token"},
    )
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda server: None)

    attempts: list[tuple[str, object]] = []

    def _ambiguous_sdk_config(**kwargs: str) -> object:
        attempts.append(("sdk", kwargs))
        raise ValueError(
            "databricks-cli: expired and fresh match "
            "https://example.databricks.com. Use --profile to specify which profile to use"
        )

    def _run_databricks(args: list[str], **kwargs: object) -> object:
        attempts.append(("cli", args))
        assert "--host" not in args
        profile = args[args.index("--profile") + 1]
        if profile == "expired":
            return type("_Result", (), {"returncode": 1, "stdout": "", "stderr": "expired"})()
        if profile == "fresh":
            return type(
                "_Result",
                (),
                {
                    "returncode": 0,
                    "stdout": json.dumps({"access_token": "fresh-token"}),
                    "stderr": "",
                },
            )()
        raise AssertionError(f"unexpected Databricks profile lookup: {args!r}")

    def _get(url: str, **kwargs: object) -> httpx.Response:
        headers = kwargs.get("headers")
        auth_header = headers.get("Authorization") if isinstance(headers, dict) else None
        if auth_header == "Bearer fresh-token":
            return _databricks_probe_response(200)
        return _databricks_probe_response(302)

    stored: list[tuple[str, str, str | None]] = []

    def _store(
        server: str,
        workspace: str,
        user_id: str | None = None,
        org_id: str | None = None,
    ) -> None:
        stored.append((server, workspace, org_id))

    monkeypatch.setattr(databricks_executor, "_sdk_config", _ambiguous_sdk_config)
    monkeypatch.setattr(databricks_executor.shutil, "which", lambda name: "/usr/bin/databricks")
    monkeypatch.setattr(databricks_executor.subprocess, "run", _run_databricks)
    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("login"))
    monkeypatch.setattr("omnigent.cli_auth.store_databricks_auth", _store)

    cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert attempts == [
        (
            "cli",
            [
                "/usr/bin/databricks",
                "auth",
                "token",
                "--profile",
                "expired",
                "--output",
                "json",
            ],
        ),
        ("sdk", {"profile": "expired"}),
        (
            "cli",
            [
                "/usr/bin/databricks",
                "auth",
                "token",
                "--profile",
                "fresh",
                "--output",
                "json",
            ],
        ),
    ]
    assert stored == [
        (_HOST_DATABRICKS_SERVER, "https://example.databricks.com", None),
    ]


# ── Foreground ``host`` auth pre-flight ─────────────────────────────
#
# ``host`` runs the same Databricks sign-in pre-flight ``run`` does before
# connecting to a remote server, but exposes ``--non-interactive`` so a
# scripted invocation keeps the old fail-loud behavior instead of launching
# the browser login. ``CliRunner`` swaps ``sys.stdin`` for a non-TTY stream,
# so the auto-login-on-TTY branch is covered by the direct pre-flight test
# below; the ``host`` wiring is asserted with a capturing pre-flight stub.

_HOST_DATABRICKS_SERVER = "https://myapp-1234.aws.databricksapps.com"


def test_databricks_preflight_non_interactive_overrides_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``non_interactive=True`` fails with the login hint even on a TTY.

    Without the override an un-authed Databricks server would launch the
    browser login on a TTY (covered by
    ``test_ensure_backend_databricks_preflight_runs_login_on_tty``); the
    flag is what lets ``host`` stay scripted.
    """
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=302, tty=True)

    with pytest.raises(click.ClickException) as exc:
        cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert f"omnigent login {_HOST_DATABRICKS_SERVER}" in str(exc.value)
    # The browser login never ran despite the TTY.
    assert login_calls == []


def _patch_rejected_credential_preflight(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pointer_workspace: str | None,
    unauthed_status: int,
    unauthed_realm: bool,
) -> list[str]:
    """Wire the pre-flight for a stale-bearer run the edge rejects with 403.

    The credential chain mints a (stale) bearer, the authed ``/v1/me``
    probe answers a bare 403 (no edge signature — the shape an expired
    Databricks OAuth token gets), and the SDK can mint no fresh token.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param pointer_workspace: Workspace host the stored ``omnigent login``
        pointer record names, or ``None`` when no record exists.
    :param unauthed_status: Status the credential-less re-probe answers.
    :param unauthed_realm: Whether that re-probe carries the
        DatabricksRealm challenge.
    :returns: Capture list of the URLs each probe was sent to with
        ``"authed"``/``"unauthed"`` markers.
    """
    import httpx

    probes: list[str] = []

    def _get(url: str, **kwargs: object) -> httpx.Response:
        headers = kwargs.get("headers")
        authed = isinstance(headers, dict) and "Authorization" in headers
        probes.append("authed" if authed else "unauthed")
        if authed:
            return httpx.Response(
                403,
                json={"error_code": 403, "message": "Invalid access token. [ReqId: x]"},
                request=httpx.Request("GET", url),
            )
        realm_headers = (
            {"www-authenticate": 'Bearer realm="DatabricksRealm"'} if unauthed_realm else {}
        )
        return httpx.Response(
            unauthed_status, headers=realm_headers, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {"Authorization": "Bearer stale"},
    )
    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(
        "omnigent.cli_auth.load_databricks_workspace_host", lambda server: pointer_workspace
    )
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda server: None)
    monkeypatch.setattr(
        cli, "_databricks_workspace_auth_info", lambda workspace, org_id=None: None
    )
    monkeypatch.setattr(
        cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("browser login ran")
    )
    return probes


def test_databricks_preflight_expired_credential_routes_to_reauth_via_pointer_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403-rejected stale bearer surfaces the re-login hint, not the raw 403.

    The edge rejects an expired bearer with a bare 403 (no OAuth redirect,
    no DatabricksRealm challenge), so the shape classifier alone can't see
    Databricks — the stored ``omnigent login`` pointer record names the
    fronting workspace and must route the run to reauth instead of letting
    it die at session-create with the raw ``Invalid access token`` error.
    """
    probes = _patch_rejected_credential_preflight(
        monkeypatch,
        pointer_workspace="https://example.databricks.com",
        unauthed_status=403,
        unauthed_realm=False,
    )

    with pytest.raises(click.ClickException) as exc:
        cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert "expired or was revoked" in str(exc.value)
    assert f"omnigent login {_HOST_DATABRICKS_SERVER}" in str(exc.value)
    # The pointer record answered; no credential-less re-probe was needed.
    assert probes == ["authed"]


def test_databricks_preflight_expired_credential_routes_to_reauth_via_reprobe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a pointer record, a credential-less re-probe classifies the edge.

    Ambient workspace-CLI profile credentials (no ``omnigent login`` record)
    can also go stale; the bare re-probe surfaces the DatabricksRealm
    challenge the stale bearer masked, so the run still routes to reauth.
    """
    probes = _patch_rejected_credential_preflight(
        monkeypatch,
        pointer_workspace=None,
        unauthed_status=401,
        unauthed_realm=True,
    )

    with pytest.raises(click.ClickException) as exc:
        cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert "expired or was revoked" in str(exc.value)
    assert f"omnigent login {_HOST_DATABRICKS_SERVER}" in str(exc.value)
    assert probes == ["authed", "unauthed"]


def test_databricks_preflight_leaves_non_databricks_403_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 403 from a non-Databricks server is not misread as an expired login.

    No pointer record and no edge signature on the credential-less
    re-probe means the rejection is the server's own (e.g. a permission
    refusal) — suggesting a re-login could not help, so the pre-flight
    steps aside and lets the connect path report the real error.
    """
    probes = _patch_rejected_credential_preflight(
        monkeypatch,
        pointer_workspace=None,
        unauthed_status=403,
        unauthed_realm=False,
    )

    cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert probes == ["authed", "unauthed"]


def test_databricks_preflight_rejected_credential_recovers_via_sdk_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected stale bearer still recovers silently when the SDK can refresh."""
    import httpx

    stored: list[tuple[str, str]] = []

    def _get(url: str, **kwargs: object) -> httpx.Response:
        headers = kwargs.get("headers")
        auth = headers.get("Authorization") if isinstance(headers, dict) else None
        if auth == "Bearer fresh-token":
            return httpx.Response(200, request=httpx.Request("GET", url))
        return httpx.Response(
            403,
            json={"error_code": 403, "message": "Invalid access token. [ReqId: x]"},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(
        "omnigent.chat._remote_headers",
        lambda server_url=None, *, host_id=None: {"Authorization": "Bearer stale"},
    )
    monkeypatch.setattr(httpx, "get", _get)
    monkeypatch.setattr(
        "omnigent.cli_auth.load_databricks_workspace_host",
        lambda server: "https://workspace.example.test",
    )
    monkeypatch.setattr("omnigent.cli_auth.load_databricks_org_id", lambda server: None)
    from omnigent.inner.databricks_executor import _databrickscfg_fingerprint

    # Resolved from the config file as it is now, like _resolve_databricks_auth stamps it.
    fresh_auth = SimpleNamespace(
        current_token=lambda: "fresh-token",
        profile_name=None,
        resolved_config_file=_databrickscfg_fingerprint(),
        resolved_workspace_host="https://workspace.example.test",
    )
    monkeypatch.setattr(
        cli,
        "_databricks_workspace_auth_info",
        lambda workspace, org_id=None: cli._DatabricksWorkspaceAuthInfo(
            token="fresh-token", profile_name=None, auth=fresh_auth
        ),
    )
    monkeypatch.setattr(
        cli, "_databricks_login", lambda *args, **kwargs: pytest.fail("browser login ran")
    )
    monkeypatch.setattr(
        "omnigent.cli_auth.store_databricks_auth",
        lambda server, workspace, user_id=None, org_id=None: stored.append((server, workspace)),
    )
    from omnigent import chat

    refused = chat._shared_token_source(_HOST_DATABRICKS_SERVER)

    cli._ensure_databricks_server_auth(_HOST_DATABRICKS_SERVER, non_interactive=True)

    assert stored == [(_HOST_DATABRICKS_SERVER, "https://workspace.example.test")]
    shared = chat._shared_token_source(_HOST_DATABRICKS_SERVER)
    assert shared is not refused, (
        "clients built after the refused probe would reuse the refused credential"
    )
    monkeypatch.setattr(
        "omnigent.inner.databricks_executor._resolve_databricks_auth",
        lambda *args, **kwargs: pytest.fail("the next client resolved credentials again"),
    )
    assert shared.current_token() == "fresh-token"


def _patch_foreground_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> list[str]:
    """Stub the foreground-host plumbing and capture connect targets.

    Covers both local and remote ``host`` invocations: the local server
    bring-up is stubbed so ``host ""`` reaches ``run_host_process`` too.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Temp dir for the host pidfile.
    :returns: Capture list of ``run_host_process`` server URLs.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(
        cli,
        "ensure_local_omnigent_server",
        lambda: LocalServerStartup(url="http://127.0.0.1:8000", spawned=True),
    )
    # No healthy local server after exit → the Ctrl-C stop prompt stays quiet.
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: None)
    connected: list[str] = []
    monkeypatch.setattr(
        "omnigent.host.connect.run_host_process",
        lambda server_url, **_kw: connected.append(server_url),
    )
    return connected


def _capture_preflight(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Replace the auth pre-flight with a capturing no-op.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: Capture list of ``(server, non_interactive)`` pre-flight calls.
    """
    calls: list[tuple[str, bool]] = []

    def _capture(server: str, *, non_interactive: bool = False) -> None:
        calls.append((server, non_interactive))

    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", _capture)
    return calls


def test_host_remote_runs_auth_preflight_before_connect(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Remote ``host`` runs the sign-in pre-flight, then connects."""
    preflight = _capture_preflight(monkeypatch)
    connected = _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli_group, ["host", "--server", _HOST_DATABRICKS_SERVER])

    assert result.exit_code == 0, result.output
    assert preflight == [(_HOST_DATABRICKS_SERVER, False)]
    assert connected == [_HOST_DATABRICKS_SERVER]


def test_host_non_interactive_flag_forwarded_to_preflight(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--non-interactive`` reaches the pre-flight as ``non_interactive=True``."""
    preflight = _capture_preflight(monkeypatch)
    _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(
        cli_group, ["host", "--server", _HOST_DATABRICKS_SERVER, "--non-interactive"]
    )

    assert result.exit_code == 0, result.output
    assert preflight == [(_HOST_DATABRICKS_SERVER, True)]


def test_host_non_interactive_flag_positional_shorthand(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``omnigent host <url> --non-interactive`` parses the flag with the shorthand."""
    preflight = _capture_preflight(monkeypatch)
    _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli_group, ["host", _HOST_DATABRICKS_SERVER, "--non-interactive"])

    assert result.exit_code == 0, result.output
    assert preflight == [(_HOST_DATABRICKS_SERVER, True)]


def test_host_local_skips_auth_preflight(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Local-mode ``host ""`` never runs the remote sign-in pre-flight."""
    preflight = _capture_preflight(monkeypatch)
    connected = _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli_group, ["host", ""])

    assert result.exit_code == 0, result.output
    assert preflight == []
    assert connected == ["http://127.0.0.1:8000"]


def test_host_remote_preflight_hints_headless(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Un-authed Databricks ``host`` (no TTY) fails with the login hint, never connecting."""
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=302, tty=False)
    connected = _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli_group, ["host", "--server", _HOST_DATABRICKS_SERVER])

    assert result.exit_code != 0
    assert f"omnigent login {_HOST_DATABRICKS_SERVER}" in result.output
    # Pre-flight bailed: no browser login and no connect.
    assert login_calls == []
    assert connected == []


def test_host_remote_preflight_skips_when_authenticated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A 200 probe (valid creds / header mode) connects without a login flow."""
    login_calls = _patch_auth_preflight(monkeypatch, probe_status=200, tty=False)
    connected = _patch_foreground_host(monkeypatch, tmp_path)

    result = CliRunner().invoke(cli_group, ["host", "--server", _HOST_DATABRICKS_SERVER])

    assert result.exit_code == 0, result.output
    assert login_calls == []
    assert connected == [_HOST_DATABRICKS_SERVER]


# ── Workspace-URL expansion for attach / resume / host ──────────────
#
# ``run`` / ``claude`` / ``codex`` expand a bare Databricks workspace URL to
# its ``/api/2.0/omnigent`` mount via ``_ensure_backend`` (covered above);
# ``attach``, ``resume``, and the ``host`` subcommands resolve ``--server``
# on their own paths and must route through the same expansion. The
# expansion itself probes the network and is tested in
# ``test_login_databricks.py`` — here we stub it to a recognizable
# transform and assert each resolver actually calls it.


def _expand_marker(server: str) -> str:
    """Stand in for ``_workspace_api_server_url`` with a visible transform.

    :param server: The URL the resolver hands to the expansion.
    :returns: ``server`` with the API mount appended, so a test can tell
        an expanded result apart from a passed-through one.
    """
    return f"{server.rstrip('/')}/api/2.0/omnigent"


def _recording_expander(seen: list[str]) -> Callable[[str], str]:
    """Build a ``_workspace_api_server_url`` stub that records its input.

    :param seen: List the stub appends each received URL to, so a test
        can assert the resolver expanded the bare URL (not a pre-pathed one).
    :returns: Callable that records ``server`` then returns its expansion.
    """

    def _expand(server: str) -> str:
        seen.append(server)
        return _expand_marker(server)

    return _expand


def test_resolve_attach_server_expands_explicit_workspace_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``--server`` workspace URL is expanded to its API mount.

    Regression: ``attach`` returned the bare URL, so ``/v1/sessions/{id}``
    hit the workspace web app and 404'd instead of the omnigent API.
    """
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))

    result = _resolve_attach_server("https://ws.example.net/", configured_server=None)

    assert result == "https://ws.example.net/api/2.0/omnigent"
    assert seen == ["https://ws.example.net"]


def test_resolve_attach_server_expands_configured_workspace_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configured ``server`` default is expanded just like ``--server``."""
    monkeypatch.setattr(cli, "_workspace_api_server_url", _expand_marker)

    result = _resolve_attach_server(None, configured_server="https://ws.example.net")

    assert result == "https://ws.example.net/api/2.0/omnigent"


def test_resolve_attach_server_local_fallback_not_expanded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The local-server fallback returns a concrete URL without expansion.

    The background server already publishes a loopback URL; routing it
    through the network probe would be pointless work.
    """
    monkeypatch.setattr(
        cli,
        "_workspace_api_server_url",
        lambda s: pytest.fail("local fallback must not be expanded"),
    )
    monkeypatch.setattr(cli, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123/")

    assert _resolve_attach_server(None, configured_server=None) == "http://127.0.0.1:8123"


def test_resolve_attach_server_defaults_scheme_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """``attach --server <ws>/omnigent`` (no scheme) is defaulted to https."""
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))

    result = _resolve_attach_server("dbc-x.cloud.databricks.com/omnigent", configured_server=None)

    assert seen == ["https://dbc-x.cloud.databricks.com/omnigent"]
    assert result == _expand_marker("https://dbc-x.cloud.databricks.com/omnigent")


@pytest.mark.parametrize(
    ("workspace_id", "shard"),
    [
        # Real workspace/host pairs observed in public repositories, so this
        # asserts a fact about Azure rather than restating the implementation's
        # own arithmetic. Sources: databricks-industry-solutions/energy-sandbox
        # (4173618801742158), posit-dev/chatlas VCR cassette (138962681435081);
        # 6480446341130099 and 984752964297111 came from URLs that carried both
        # the canonical host and ?o=<id>, so the id is self-confirming.
        ("4173618801742158", "18"),
        ("6480446341130099", "19"),
        ("984752964297111", "11"),  # 15-digit id
        ("8079947826164900", "0"),  # bare shard-0 rendering
        ("138962681435081", "1"),
    ],
)
def test_canonical_azure_databricks_url_matches_real_workspaces(
    workspace_id: str, shard: str
) -> None:
    """The synthesized host matches the real canonical host for known workspaces."""
    result = cli._canonical_azure_databricks_url(
        f"https://mydomain.azuredatabricks.net/?o={workspace_id}"
    )

    assert result == (f"https://adb-{workspace_id}.{shard}.azuredatabricks.net/?o={workspace_id}")


def test_canonical_azure_databricks_url_declines_other_urls() -> None:
    """Canonical, non-Azure, and selector-less URLs yield no candidate."""
    # Already canonical
    assert (
        cli._canonical_azure_databricks_url("https://adb-123.3.azuredatabricks.net/?o=123") is None
    )
    # AWS host (not azuredatabricks.net)
    assert cli._canonical_azure_databricks_url("https://acme.cloud.databricks.com/?o=123") is None
    # Azure vanity but no ?o= to derive the workspace id
    assert cli._canonical_azure_databricks_url("https://mydomain.azuredatabricks.net") is None
    # Non-numeric selector is ignored
    assert (
        cli._canonical_azure_databricks_url("https://mydomain.azuredatabricks.net/?o=notanid")
        is None
    )
    # A non-ASCII "digit" that int() would reject is declined, not crashed
    assert cli._canonical_azure_databricks_url("https://mydomain.azuredatabricks.net/?o=²") is None
    # Arabic-Indic digits satisfy isdecimal() and int(), so the ASCII guard is
    # what stops a nonsensical host being synthesized here.
    assert cli._canonical_azure_databricks_url("https://mydomain.azuredatabricks.net/?o=٣") is None
    # A malformed port must not crash the shared resolver
    assert (
        cli._canonical_azure_databricks_url("https://mydomain.azuredatabricks.net:notaport/?o=123")
        is None
    )


def test_resolve_host_server_expands_explicit_workspace_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``host`` subcommands expand a bare ``--server`` workspace URL.

    The daemon is registered under the expanded ``/api/2.0/omnigent`` URL,
    so the registry lookup must expand too or it never matches a daemon
    that ``run`` / ``host`` started.
    """
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))

    result = _resolve_host_server("https://ws.example.net/")

    assert result == "https://ws.example.net/api/2.0/omnigent"
    assert seen == ["https://ws.example.net"]


def test_resolve_host_server_reads_config_and_expands(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no ``--server``, the configured default is read and expanded."""
    monkeypatch.setattr(
        cli, "_load_effective_config", lambda: {"server": "https://ws.example.net"}
    )
    monkeypatch.setattr(cli, "_workspace_api_server_url", _expand_marker)

    assert _resolve_host_server(None) == "https://ws.example.net/api/2.0/omnigent"


def test_resolve_host_server_none_stays_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """No CLI value and no configured default stays local (``None``)."""
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(
        cli, "_workspace_api_server_url", lambda s: pytest.fail("nothing to expand")
    )

    assert _resolve_host_server(None) is None


def test_resolve_host_server_defaults_scheme_and_accepts_omnigent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``host`` subcommands accept a schemeless ``/omnigent`` workspace URL.

    The user guide's web URL omits the scheme and ends in
    ``/omnigent``; host must default it to https before expansion, just
    like ``omnigent login``.
    """
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))

    result = _resolve_host_server("dbc-x.cloud.databricks.com/omnigent")

    # Scheme defaulted to https before the expansion saw the URL.
    assert seen == ["https://dbc-x.cloud.databricks.com/omnigent"]
    assert result == _expand_marker("https://dbc-x.cloud.databricks.com/omnigent")


def test_host_command_defaults_scheme_and_accepts_omnigent_web_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``omnigent host --server <ws>/omnigent`` (no scheme) normalizes before connect.

    Pasting the guide's web URL (schemeless, ``/omnigent`` suffix) must
    default to https and expand to the API mount, not connect to the raw
    input.
    """
    monkeypatch.setattr(cli, "_HOST_PID_PATH", tmp_path / "host.pid")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_load_or_create_host_id", lambda: "host_abc")
    monkeypatch.setattr(cli, "_ensure_databricks_server_auth", lambda server, **kw: None)
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))
    observed: list[str] = []
    monkeypatch.setattr(
        "omnigent.host.connect.run_host_process",
        lambda server_url, **_kw: observed.append(server_url),
    )

    result = CliRunner().invoke(
        cli_group, ["host", "--server", "dbc-x.cloud.databricks.com/omnigent"]
    )

    assert result.exit_code == 0, result.output
    # Scheme defaulted to https before the workspace expansion ran.
    assert seen == ["https://dbc-x.cloud.databricks.com/omnigent"]
    # The foreground connect targeted the expanded API-mount URL.
    assert observed == [_expand_marker("https://dbc-x.cloud.databricks.com/omnigent")]


def test_resume_command_expands_server_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """``omnigent resume <id> --server <workspace>`` expands before dispatch.

    Regression: ``resume`` forwarded the bare URL, so its remote picker
    and wrapper-label lookups 404'd against the workspace web app.
    """
    monkeypatch.setattr(cli, "_workspace_api_server_url", _expand_marker)
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "omnigent.resume_dispatch.run_resume",
        lambda **kwargs: captured.update(kwargs),
    )

    result = CliRunner().invoke(
        cli_group, ["resume", "conv_abc123", "--server", "https://ws.example.net"]
    )

    assert result.exit_code == 0, result.output
    assert captured == {
        "target": "conv_abc123",
        "server": "https://ws.example.net/api/2.0/omnigent",
    }


def test_resume_command_without_server_skips_expansion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``--server``, resume forwards ``None`` and never probes."""
    monkeypatch.setattr(
        cli, "_workspace_api_server_url", lambda s: pytest.fail("nothing to expand")
    )
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "omnigent.resume_dispatch.run_resume",
        lambda **kwargs: captured.update(kwargs),
    )

    result = CliRunner().invoke(cli_group, ["resume", "conv_abc123"])

    assert result.exit_code == 0, result.output
    assert captured == {"target": "conv_abc123", "server": None}


def test_resume_command_defaults_scheme_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """``omnigent resume --server <ws>/omnigent`` (no scheme) is defaulted to https."""
    seen: list[str] = []
    monkeypatch.setattr(cli, "_workspace_api_server_url", _recording_expander(seen))
    captured: dict[str, object] = {}
    monkeypatch.setattr(
        "omnigent.resume_dispatch.run_resume",
        lambda **kwargs: captured.update(kwargs),
    )

    result = CliRunner().invoke(
        cli_group,
        ["resume", "conv_abc123", "--server", "dbc-x.cloud.databricks.com/omnigent"],
    )

    assert result.exit_code == 0, result.output
    assert seen == ["https://dbc-x.cloud.databricks.com/omnigent"]
    assert captured["server"] == _expand_marker("https://dbc-x.cloud.databricks.com/omnigent")


_ACCOUNT_SERVER = "https://acct.example.com/api/2.0/omnigent"


def _select_workspace(monkeypatch: pytest.MonkeyPatch, org_id: str) -> None:
    """Pin the CLI to *org_id* the way ``?o=`` resolution does."""
    from omnigent.cli_auth import PINNED_DATABRICKS_ORG_ENV_VAR

    monkeypatch.setenv(PINNED_DATABRICKS_ORG_ENV_VAR, f"{_ACCOUNT_SERVER}?o={org_id}")


def test_ensure_host_daemon_spawns_one_pinned_daemon_per_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two workspaces behind one account host get two daemons, each pinned to its own."""
    from omnigent.cli_auth import PINNED_DATABRICKS_ORG_ENV_VAR

    captured: dict[str, object] = {}
    killed: list[int] = []
    _patch_daemon_spawn(monkeypatch, tmp_path, captured)
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda record: cli._pid_alive(record.pid))
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(cli.os, "kill", lambda pid, sig: killed.append(pid))

    _select_workspace(monkeypatch, "111")
    _ensure_host_daemon(_ACCOUNT_SERVER)
    _select_workspace(monkeypatch, "222")
    _ensure_host_daemon(_ACCOUNT_SERVER)

    calls = captured["calls"]
    assert isinstance(calls, list)
    assert [proc.env[PINNED_DATABRICKS_ORG_ENV_VAR] for proc in calls] == [
        f"{_ACCOUNT_SERVER}?o=111",
        f"{_ACCOUNT_SERVER}?o=222",
    ]
    assert cli._find_daemon_record(f"{_ACCOUNT_SERVER}?o=111") is not None
    assert cli._find_daemon_record(f"{_ACCOUNT_SERVER}?o=222") is not None
    assert killed == []


def test_foreground_records_use_the_bare_server_url() -> None:
    """Records keyed by workspace still send requests to the bare server URL."""
    target = f"{_ACCOUNT_SERVER}?o=111"
    foreground = cli._foreground_daemon_record(
        target=target, server_url=_ACCOUNT_SERVER, host_id="host_abc"
    )
    assert foreground.server_url == _ACCOUNT_SERVER
    assert cli._daemon_base_url(foreground) == _ACCOUNT_SERVER

    assert cli._record_probed_through(foreground, target).server_url == _ACCOUNT_SERVER


def test_resolving_a_workspace_server_pins_the_cli(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``?o=`` pins the CLI once, at resolution."""
    from omnigent.cli_auth import pinned_databricks_org_id, store_databricks_org_id

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path", lambda: tmp_path / "auth_tokens.json"
    )
    store_databricks_org_id(_ACCOUNT_SERVER, "222")

    cli._resolve_server_url(f"{_ACCOUNT_SERVER}?o=111")

    assert pinned_databricks_org_id(_ACCOUNT_SERVER) == "111"
    # A concurrent launch rewriting the shared record no longer moves this command.
    store_databricks_org_id(_ACCOUNT_SERVER, "333")
    assert cli._selected_org_id(_ACCOUNT_SERVER) == "111"


def test_apps_url_with_a_stored_org_keeps_its_url_only_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only the workspace API mount fronts several workspaces; an app keeps its old key."""
    from omnigent.cli_auth import store_databricks_auth

    monkeypatch.setattr(
        "omnigent.cli_auth._token_file_path", lambda: tmp_path / "auth_tokens.json"
    )
    app = "https://myapp-1.aws.databricksapps.com"
    store_databricks_auth(app, "https://dbc-1.cloud.databricks.com", org_id="123")

    assert cli._normalize_daemon_target(app) == app
    assert cli._selected_org_id(app) is None


def test_mixed_case_server_gets_the_same_workspace_key_and_pin() -> None:
    """The CLI's expected key and the spawned daemon's pin must name one workspace."""
    from omnigent.cli_auth import PINNED_DATABRICKS_ORG_ENV_VAR, pin_databricks_org_id

    server = "https://ACCT.example.com/api/2.0/omnigent"
    pin_databricks_org_id(server, "111")

    assert cli._normalize_daemon_target(server).endswith("?o=111")
    assert cli._build_host_daemon_env(server_url=server)[PINNED_DATABRICKS_ORG_ENV_VAR].endswith(
        "?o=111"
    )


@pytest.mark.parametrize("bound_org", [None, "111", "222", "legacy"])
@pytest.mark.parametrize("background", [False, True])
def test_reuse_checks_the_recorded_workspace_binding(monkeypatch, bound_org, background):
    from omnigent.cli_auth import databricks_org_pin

    _select_workspace(monkeypatch, "111")
    record = cli._HostDaemonRecord(
        pid=12345,
        target=_ACCOUNT_SERVER,
        mode="server",
        server_url=_ACCOUNT_SERVER,
        log_path="/tmp/synthetic-host.log" if background else None,
        started_at=1,
        org_pin=None if bound_org == "legacy" else databricks_org_pin(_ACCOUNT_SERVER, bound_org),
    )
    monkeypatch.setattr(cli, "_find_daemon_record", lambda target: record)
    monkeypatch.setattr(cli, "_daemon_owner_is_live", lambda existing: True)
    monkeypatch.setattr(cli, "_daemon_host_identity_changed", lambda existing: False)
    stopped = []
    monkeypatch.setattr(
        cli, "_terminate_host_unit", lambda existing, **kwargs: stopped.append(existing)
    )
    if bound_org not in {"111", "legacy"}:
        with pytest.raises(click.ClickException, match="left running"):
            cli._reuse_existing_daemon_record(_ACCOUNT_SERVER)
    else:
        decision = cli._reuse_existing_daemon_record(_ACCOUNT_SERVER)
        assert decision.reuse
    assert stopped == []


@pytest.mark.parametrize("workspace_id", [None, "111", "222"])
def test_legacy_binding_uses_recorded_workspace_without_stopping_host(monkeypatch, workspace_id):
    _select_workspace(monkeypatch, "111")
    record = cli._HostDaemonRecord(
        pid=12345,
        target=_ACCOUNT_SERVER,
        mode="server",
        server_url=_ACCOUNT_SERVER,
        log_path="/tmp/synthetic-host.log",
        started_at=1,
        workspace_id=workspace_id,
    )
    monkeypatch.setattr(cli, "_terminate_host_unit", lambda *args, **kwargs: pytest.fail("stop"))
    if workspace_id == "222":
        with pytest.raises(click.ClickException, match="left running"):
            cli._require_compatible_daemon(record, _ACCOUNT_SERVER)
    else:
        cli._require_compatible_daemon(record, _ACCOUNT_SERVER)


@pytest.mark.parametrize("bound_org", [None, "111", "222"])
@pytest.mark.parametrize("identity_changed", [False, True])
def test_warm_reuse_does_not_restart_a_running_host(monkeypatch, bound_org, identity_changed):
    from omnigent.cli_auth import databricks_org_pin

    _select_workspace(monkeypatch, "111")
    record = cli._HostDaemonRecord(
        pid=12345,
        target=_ACCOUNT_SERVER,
        mode="server",
        server_url=_ACCOUNT_SERVER,
        log_path="/tmp/synthetic-host.log",
        started_at=1,
        org_pin=databricks_org_pin(_ACCOUNT_SERVER, bound_org),
    )
    monkeypatch.setattr(cli, "_find_daemon_record", lambda target: record)
    monkeypatch.setattr(cli, "_daemon_owner_is_live", lambda existing: True)
    monkeypatch.setattr(cli, "_daemon_host_identity_changed", lambda existing: identity_changed)
    monkeypatch.setattr(cli, "_terminate_host_unit", lambda *args, **kwargs: pytest.fail("stop"))
    monkeypatch.setattr(cli, "_spawn_host_daemon_process", lambda **kwargs: pytest.fail("spawn"))
    assert cli._reuse_host_daemon_if_compatible(_ACCOUNT_SERVER) == (
        bound_org == "111" and not identity_changed
    )


def test_warm_reuse_never_starts_a_missing_host(monkeypatch):
    _select_workspace(monkeypatch, "111")
    monkeypatch.setattr(cli, "_find_daemon_record", lambda target: None)
    monkeypatch.setattr(cli, "_same_workspace_daemon", lambda server: None)
    monkeypatch.setattr(cli, "_spawn_host_daemon_process", lambda **kwargs: pytest.fail("spawn"))
    assert not cli._reuse_host_daemon_if_compatible(_ACCOUNT_SERVER)


def test_unknown_workspace_probe_failure_prevents_host_start(monkeypatch, tmp_path):
    import httpx

    from omnigent import chat, cli_auth, debug_logging

    monkeypatch.setattr(cli_auth, "_token_file_path", lambda: tmp_path / "auth_tokens.json")
    monkeypatch.setattr(debug_logging, "publish_origin_identity", lambda server: None)
    monkeypatch.setattr(chat, "_remote_headers", lambda **kwargs: {})

    def unavailable(*args, **kwargs):
        raise httpx.ConnectError("synthetic unavailable workspace")

    monkeypatch.setattr(httpx, "get", unavailable)
    monkeypatch.setattr(cli, "_ensure_host_daemon", lambda server: pytest.fail("spawn"))
    with pytest.raises(click.ClickException, match="Could not verify the workspace"):
        cli._ensure_backend(_ACCOUNT_SERVER)


@pytest.mark.parametrize("selector_source", ["discovered", "headerless", "stored", "explicit"])
def test_workspace_startup_orders_discovery_and_preserves_host_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selector_source: str
) -> None:
    import httpx

    from omnigent import chat, cli_auth, debug_logging

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv(cli_auth.PINNED_DATABRICKS_ORG_ENV_VAR, raising=False)
    monkeypatch.setattr(cli_auth, "_token_file_path", lambda: tmp_path / "auth_tokens.json")
    monkeypatch.setattr(debug_logging, "publish_origin_identity", lambda server: None)
    monkeypatch.setattr(chat, "_remote_headers", lambda **kwargs: {})
    cli_auth.store_databricks_auth(
        _ACCOUNT_SERVER,
        "https://acct.example.com",
        org_id="111" if selector_source == "stored" else None,
    )
    server = f"{_ACCOUNT_SERVER}?o=111" if selector_source == "explicit" else _ACCOUNT_SERVER
    probe_started = threading.Event()
    release_probe = threading.Event()
    host_started = threading.Event()
    host_env: dict[str, str] = {}

    def probe(url: str, **kwargs: object) -> httpx.Response:
        assert url == f"{_ACCOUNT_SERVER}/v1/me"
        probe_started.set()
        assert release_probe.wait(10)
        headers = {} if selector_source == "headerless" else {"x-databricks-org-id": "111"}
        return httpx.Response(200, headers=headers)

    def start_host(server_url: str) -> bool:
        if selector_source in {"stored", "explicit"}:
            assert probe_started.wait(10)
        # Another CLI writes after discovery (or during parallel authentication),
        # before this launch snapshots the host's environment.
        cli_auth.store_databricks_org_id(_ACCOUNT_SERVER, "222")
        host_env.update(cli._build_host_daemon_env(server_url=server_url))
        host_started.set()
        return False

    monkeypatch.setattr(httpx, "get", probe)
    monkeypatch.setattr(cli, "_ensure_host_daemon", start_host)
    with ThreadPoolExecutor(max_workers=1) as pool:
        launch = pool.submit(cli._ensure_backend, server)
        try:
            assert probe_started.wait(10)
            if selector_source in {"stored", "explicit"}:
                assert host_started.wait(10), (
                    "known workspace startup should overlap authentication"
                )
            else:
                assert not host_started.wait(0.2), "host started before workspace discovery"
        finally:
            release_probe.set()
        assert launch.result(timeout=10) == _ACCOUNT_SERVER

    selected_org = None if selector_source == "headerless" else "111"
    pin = host_env[cli_auth.PINNED_DATABRICKS_ORG_ENV_VAR]
    assert pin == cli_auth.databricks_org_pin(_ACCOUNT_SERVER, selected_org)
    cli_auth.store_databricks_org_id(_ACCOUNT_SERVER, "222")
    assert cli_auth.load_databricks_org_id(_ACCOUNT_SERVER) == selected_org
    monkeypatch.setenv(cli_auth.PINNED_DATABRICKS_ORG_ENV_VAR, pin)
    assert cli_auth.load_databricks_org_id(_ACCOUNT_SERVER) == selected_org


@pytest.mark.parametrize("auth_path", ["cached", "refresh", "browser"])
@pytest.mark.parametrize("verified_org", [None, "111"])
def test_discovery_pins_verified_result_despite_concurrent_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, auth_path: str, verified_org: str | None
) -> None:
    import httpx

    from omnigent import cli_auth

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(cli_auth, "_token_file_path", lambda: tmp_path / "auth_tokens.json")
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **kwargs: {})
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    response = httpx.Response(
        200, headers={"x-databricks-org-id": verified_org} if verified_org else {}, json={}
    )
    monkeypatch.setattr(
        httpx,
        "get",
        lambda *args, **kwargs: response if auth_path == "cached" else httpx.Response(401),
    )
    monkeypatch.setattr(
        cli, "_databricks_workspace_login_target", lambda *args: "https://acct.example.com"
    )
    auth = cli._DatabricksWorkspaceAuthInfo(token="synthetic-token", profile_name=None)
    monkeypatch.setattr(
        cli,
        "_databricks_workspace_auth_info",
        lambda *args: auth if auth_path == "refresh" else None,
    )
    monkeypatch.setattr(cli, "_login_and_mint_workspace_auth_info", lambda *args: auth)
    monkeypatch.setattr(cli, "_workspace_hosted_profile_org_id", lambda *args: None)
    monkeypatch.setattr(cli, "_databricks_default_workspace_id", lambda *args: None)
    monkeypatch.setattr(cli, "_databricks_host_needs_org_selector", lambda *args: False)
    monkeypatch.setattr(cli, "_verify_databricks_server_token", lambda *args: response)

    persist = cli._persist_databricks_org_id
    store = cli_auth.store_databricks_auth

    def persist_then_other_login(*args, **kwargs):
        persist(*args, **kwargs)
        cli_auth.store_databricks_org_id(_ACCOUNT_SERVER, "222")

    def store_then_other_login(*args, **kwargs):
        store(*args, **kwargs)
        cli_auth.store_databricks_org_id(_ACCOUNT_SERVER, "222")

    monkeypatch.setattr(cli, "_persist_databricks_org_id", persist_then_other_login)
    monkeypatch.setattr(cli_auth, "store_databricks_auth", store_then_other_login)
    host_env: dict[str, str] = {}

    def start_host(server_url):
        cli_auth.store_databricks_org_id(_ACCOUNT_SERVER, "222")
        host_env.update(cli._build_host_daemon_env(server_url=server_url))
        return False

    monkeypatch.setattr(cli, "_ensure_host_daemon", start_host)
    assert cli._ensure_backend(_ACCOUNT_SERVER) == _ACCOUNT_SERVER
    assert (
        json.loads((tmp_path / "auth_tokens.json").read_text())[_ACCOUNT_SERVER]["org_id"] == "222"
    )
    expected = cli_auth.databricks_org_pin(_ACCOUNT_SERVER, verified_org)
    assert os.environ[cli_auth.PINNED_DATABRICKS_ORG_ENV_VAR] == expected
    assert host_env[cli_auth.PINNED_DATABRICKS_ORG_ENV_VAR] == expected
    assert cli_auth.load_databricks_org_id(_ACCOUNT_SERVER) == verified_org
    headers = cli_auth.databricks_request_headers(_ACCOUNT_SERVER, bearer_token="synthetic-token")
    assert headers.get(cli_auth.DATABRICKS_ORG_ID_HEADER) == verified_org


def test_daemon_owned_sessions_adds_sub_agents_of_owned_sessions() -> None:
    """A sub-agent has no host id, so it is owned only through its parent chain."""
    sessions: list[cli._HostSessionRow] = [
        {"id": "conv_top", "host_id": "host_a"},
        {
            "id": "conv_child",
            "host_id": None,
            "parent_session_id": "conv_top",
        },
        {
            "id": "conv_grandchild",
            "host_id": None,
            "parent_session_id": "conv_child",
        },
        {
            "id": "conv_other_child",
            "host_id": None,
            "parent_session_id": "conv_elsewhere",
        },
        {"id": "conv_other_host", "host_id": "host_b"},
    ]

    with_children = cli._daemon_owned_sessions(
        [sessions[0], sessions[-1]], host_id="host_a", sub_agents=sessions[1:-1]
    )
    top_only = cli._daemon_owned_sessions(
        [sessions[0], sessions[-1]], host_id="host_a", sub_agents=[]
    )

    assert [s["id"] for s in with_children] == ["conv_top", "conv_child", "conv_grandchild"]
    assert [s["id"] for s in top_only] == ["conv_top"]


def test_daemon_session_request_params_lists_sub_agents_only_when_asked() -> None:
    """The drain fetches roots and sub-agents separately using the server kind filter."""
    default = cli._daemon_session_request_params(connected_only=False, after=None)
    drain = cli._daemon_session_request_params(connected_only=False, after=None, kind="sub_agent")

    assert "kind" not in default
    assert drain["kind"] == "sub_agent"


@pytest.mark.parametrize("sub_agents_error", [False, True])
def test_host_stop_drains_sub_agent_sessions_before_signalling(
    monkeypatch: pytest.MonkeyPatch, sub_agents_error: bool
) -> None:
    """API rows omit kind; only the sub-agent query identifies child sessions."""
    roots: list[cli._HostSessionRow] = [
        {"id": "conv_top", "host_id": "host_a", "status": "running"},
        {
            "id": "conv_fork",
            "host_id": "host_b",
            "parent_session_id": "conv_top",
            "status": "running",
        },
    ]
    children: list[cli._HostSessionRow] = [
        {
            "id": "conv_grandchild",
            "host_id": None,
            "parent_session_id": "conv_child",
            "status": "running",
        },
        {
            "id": "conv_child",
            "host_id": None,
            "parent_session_id": "conv_top",
            "status": "running",
        },
        {
            "id": "conv_unrelated_child",
            "host_id": None,
            "parent_session_id": "conv_fork",
            "status": "running",
        },
    ]
    requests: list[dict[str, str | int]] = []

    def _fake_http(**kwargs: Any) -> cli._HostHttpResult:
        if kwargs["path"] == "/v1/info":
            return cli._HostHttpResult(
                status_code=200, body={"session_list_scoped_archives": True}
            )
        if kwargs["path"] == "/v1/me":
            return _NON_ADMIN_ME
        params = kwargs["params"]
        requests.append(params)
        kind = params.get("kind", "default")
        if kind == "sub_agent":
            if sub_agents_error:
                return cli._HostHttpResult(
                    status_code=0, body="Connection refused", unreachable=True
                )
            after = params.get("after")
            rows = children[:1] if after is None else children[1:]
            has_more = after is None
        else:
            rows = roots + children if kind == "any" else roots
            has_more = False
        return cli._HostHttpResult(
            status_code=200,
            body={"data": rows, "last_id": rows[-1]["id"], "has_more": has_more},
        )

    stopped: list[str] = []
    monkeypatch.setattr(cli, "_host_http_json", _fake_http)
    monkeypatch.setattr(cli, "_daemon_base_url", lambda record: "https://server.example.com")
    monkeypatch.setattr(
        cli,
        "_stop_session_on_server",
        lambda *, base_url, session_id: stopped.append(session_id),
    )
    record = cli._HostDaemonRecord(
        pid=42,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=None,
        started_at=1,
        host_id="host_a",
    )

    if sub_agents_error:
        with pytest.raises(click.ClickException, match="retry with --force"):
            cli._stop_daemon_sessions(record)
        assert stopped == []
        return

    assert cli._stop_daemon_sessions(record) == 3
    assert sorted(stopped) == ["conv_child", "conv_grandchild", "conv_top"]
    assert [(params.get("kind"), params.get("after")) for params in requests] == [
        (None, None),
        ("sub_agent", None),
        ("sub_agent", "conv_grandchild"),
    ]
    assert {params["visibility"] for params in requests} == {"mine"}


_SCOPED_ARCHIVES_INFO = cli._HostHttpResult(
    status_code=200, body={"session_list_scoped_archives": True}
)
_ADMIN_ME = cli._HostHttpResult(
    status_code=200, body={"user_id": "admin@example.com", "is_admin": True}
)
_UNREACHABLE = cli._HostHttpResult(status_code=0, body="Connection refused", unreachable=True)


def _host_a_daemon_record(monkeypatch: pytest.MonkeyPatch) -> cli._HostDaemonRecord:
    """Return a server-mode record for ``host_a`` whose server answers at a fixed URL."""
    monkeypatch.setattr(cli, "_daemon_base_url", lambda record: "https://server.example.com")
    return cli._HostDaemonRecord(
        pid=42,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=None,
        started_at=1,
        host_id="host_a",
    )


@pytest.mark.parametrize(
    ("info", "me", "scope"),
    [
        (_SCOPED_ARCHIVES_INFO, _NON_ADMIN_ME, "mine"),
        (_SCOPED_ARCHIVES_INFO, _ADMIN_ME, "all"),
        (
            _SCOPED_ARCHIVES_INFO,
            cli._HostHttpResult(status_code=200, body={"user_id": "alice@example.com"}),
            "all",
        ),
        (_SCOPED_ARCHIVES_INFO, cli._HostHttpResult(status_code=401, body={}), "all"),
        (_SCOPED_ARCHIVES_INFO, _UNREACHABLE, "all"),
        (cli._HostHttpResult(status_code=200, body={"version": "0.20.0"}), _NON_ADMIN_ME, "all"),
        (cli._HostHttpResult(status_code=404, body={"detail": "Not Found"}), _NON_ADMIN_ME, "all"),
        (_UNREACHABLE, _NON_ADMIN_ME, "all"),
    ],
    ids=[
        "non-admin",
        "admin",
        "no-admin-flag",
        "identity-rejected",
        "identity-unreachable",
        "older-server",
        "no-info-route",
        "info-unreachable",
    ],
)
def test_host_session_lookup_lists_only_own_sessions_for_a_confirmed_non_admin(
    monkeypatch: pytest.MonkeyPatch,
    info: cli._HostHttpResult,
    me: cli._HostHttpResult,
    scope: str,
) -> None:
    """
    A daemon's lookup lists only the caller's sessions when that can't miss one on the host.

    Only a session's owner can launch it on an ordinary user's host, so that
    user's own list holds every host session. An administrator, a caller whose
    identity can't be confirmed, and a server that drops archived rows from
    owner-scoped lists all keep ``all``.
    """
    scopes: list[object] = []

    def _fake_http(**kwargs: Any) -> cli._HostHttpResult:
        if kwargs["path"] == "/v1/info":
            return info
        if kwargs["path"] == "/v1/me":
            return me
        scopes.append(kwargs["params"]["visibility"])
        return cli._HostHttpResult(
            status_code=200,
            body={
                "data": [{"id": "conv_mine", "host_id": "host_a", "status": "running"}],
                "has_more": False,
            },
        )

    monkeypatch.setattr(cli, "_host_http_json", _fake_http)

    result = cli._sessions_for_daemon(_host_a_daemon_record(monkeypatch), include_sub_agents=True)

    assert result.error is None
    assert [session["id"] for session in result.sessions] == ["conv_mine"]
    assert scopes == [scope, scope]


def test_admin_host_lookup_finds_a_session_it_runs_but_does_not_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An administrator's daemon reports another user's session launched on its host.

    The owner-access check lets administrators launch sessions they don't own,
    and such a session is in their ``all`` list but not in ``mine``.
    """
    listed = {
        "mine": [{"id": "conv_mine", "host_id": "host_a", "status": "running"}],
        "all": [
            {"id": "conv_mine", "host_id": "host_a", "status": "running"},
            {"id": "conv_shared_run_here", "host_id": "host_a", "status": "running"},
            {"id": "conv_shared_elsewhere", "host_id": "host_b", "status": "running"},
        ],
    }

    def _fake_http(**kwargs: Any) -> cli._HostHttpResult:
        if kwargs["path"] == "/v1/info":
            return _SCOPED_ARCHIVES_INFO
        if kwargs["path"] == "/v1/me":
            return _ADMIN_ME
        return cli._HostHttpResult(
            status_code=200,
            body={"data": listed[kwargs["params"]["visibility"]], "has_more": False},
        )

    monkeypatch.setattr(cli, "_host_http_json", _fake_http)

    result = cli._sessions_for_daemon(_host_a_daemon_record(monkeypatch))

    assert result.error is None
    assert [session["id"] for session in result.sessions] == [
        "conv_mine",
        "conv_shared_run_here",
    ]


def test_stop_request_row_skips_a_stale_daemon_record(monkeypatch, caplog) -> None:
    """A dead or recycled record has no daemon to stop, so no stop request is logged."""
    record = cli._HostDaemonRecord(
        pid=42,
        target="https://server.example.com",
        mode="server",
        server_url="https://server.example.com",
        log_path=None,
        started_at=1,
    )
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda _record: False)

    with caplog.at_level("INFO", logger="omnigent.host.daemon_stop"):
        cli._record_daemon_stop_requested(record, reason="host_stop", force=False)

    assert [r for r in caplog.records if r.name == "omnigent.host.daemon_stop"] == []


def test_stop_request_row_carries_reason_and_uptime(monkeypatch, caplog) -> None:
    """The stop-request row names the reason and the daemon's uptime."""
    monkeypatch.setattr(cli, "_pid_is_recorded_daemon", lambda _record: True)
    record = cli._HostDaemonRecord(
        pid=42,
        target="https://server.example.com/omnigent",
        mode="server",
        server_url="https://server.example.com/omnigent",
        log_path=None,
        started_at=0,
    )

    with caplog.at_level("INFO", logger="omnigent.host.daemon_stop"):
        cli._record_daemon_stop_requested(record, reason="host_stop", force=True)

    (row,) = [r for r in caplog.records if r.name == "omnigent.host.daemon_stop"]
    assert row.event_name == "host_daemon_stop_requested"
    assert row.attributes["reason"] == "host_stop"
    assert row.attributes["force"] is True
    assert row.attributes["daemon_pid"] == 42
    assert float(row.attributes["daemon_uptime_s"]) > 0
