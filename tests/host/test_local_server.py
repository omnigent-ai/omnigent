"""Tests for the persistent background local Omnigent server helpers.

Covers ``omnigent.host.local_server``: reuse-vs-respawn detection
(:func:`local_server_url_if_healthy`) and the spawn wiring
(:func:`ensure_local_omnigent_server`). The connect daemon owns this server in
``--local`` mode; the CLI discovers it via the pidfile these helpers write.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import click
import httpx
import psutil
import pytest

import omnigent
from omnigent.host import local_server


def test_local_server_url_if_healthy_returns_url_when_alive_and_healthy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A live PID plus a 200 ``/health`` yields the reusable URL.

    Both conditions must hold: the recorded process is alive and the
    server answers health. This is the fast-reuse path that avoids
    spawning a second server per invocation.
    """
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n8123\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: pid == 4242)
    # No real listener backs the faked /health; the owner check is covered by
    # tests/host/test_local_server_reuse_owner.py.
    monkeypatch.setattr(
        local_server,
        "_reused_server_listener_is_ours",
        lambda port, pid: (port, pid) == (8123, 4242),
    )

    health_targets: list[tuple[str, bool]] = []

    class _Resp:
        status_code = 200

    def _fake_get(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _Resp:
        health_targets.append((url, trust_env))
        return _Resp()

    monkeypatch.setattr("httpx.get", _fake_get)

    assert local_server.local_server_url_if_healthy() == "http://127.0.0.1:8123"
    # The probe must hit the recorded port's /health, proving the port from
    # the pidfile (not a hardcoded default) was used.
    assert health_targets == [("http://127.0.0.1:8123/health", False)]


def test_wait_for_local_server_bypasses_environment_proxies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The readiness poll must connect to loopback without system proxies."""

    class _Proc:
        @staticmethod
        def poll() -> None:
            return None

    class _Resp:
        status_code = 200

    health_targets: list[tuple[str, bool]] = []

    def _fake_get(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _Resp:
        health_targets.append((url, trust_env))
        return _Resp()

    monkeypatch.setattr("httpx.get", _fake_get)

    local_server._wait_for_local_omnigent_server(
        "http://127.0.0.1:8123", _Proc(), tmp_path / "server.log"
    )

    assert health_targets == [("http://127.0.0.1:8123/health", False)]


def test_local_server_url_if_healthy_none_when_pid_dead(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A dead recorded PID returns ``None`` without probing health.

    A stale pidfile (process gone) must not be reused. Health is never
    probed because the liveness check short-circuits first; the
    unconditional-raise stub below would fail the test if it were.
    """
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n8123\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: False)

    def _must_not_probe(url: str, *, timeout: float) -> Any:
        raise AssertionError("health probed despite dead PID")

    monkeypatch.setattr("httpx.get", _must_not_probe)

    assert local_server.local_server_url_if_healthy() is None


@pytest.mark.parametrize(
    ("pidfile", "alive", "url", "expected"),
    [
        ("4242\n6767\n", True, "http://127.0.0.1:6767", True),
        # Our server exited and another data dir's server now answers on :6767.
        ("4242\n6767\n", False, "http://127.0.0.1:6767", False),
        # Our server was respawned elsewhere; the old port belongs to someone else.
        ("4242\n41234\n", True, "http://127.0.0.1:6767", False),
        (None, True, "http://127.0.0.1:6767", False),
    ],
)
def test_local_server_still_serves_trusts_only_this_data_dirs_record(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    pidfile: str | None,
    alive: bool,
    url: str,
    expected: bool,
) -> None:
    """Ownership comes from the pidfile alone, never from whoever answers the port."""
    pid_file = tmp_path / "local_server.pid"
    if pidfile is not None:
        pid_file.write_text(pidfile)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: alive and pid == 4242)
    # The listener owner check has its own tests; this one covers the pidfile record.
    monkeypatch.setattr(local_server, "_reused_server_listener_is_ours", lambda port, pid: True)

    def _must_not_probe(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("a foreign server's /health would look identical")

    monkeypatch.setattr("httpx.get", _must_not_probe)

    assert local_server.local_server_still_serves(url) is expected


def test_local_server_url_if_healthy_none_when_no_pidfile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """No pidfile at all returns ``None`` (nothing to reuse)."""
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "absent.pid")
    assert local_server.local_server_url_if_healthy() is None


@pytest.mark.parametrize(
    "context",
    [
        "single",
        "pair-daemon",
        "pair-runner",
        "pair-missing-record",
        "single-local-optout",
        "pair-local-optout",
        "pair-runtime-drift",
    ],
)
def test_ensure_local_omnigent_server_reuses_without_spawning(monkeypatch, tmp_path, context):
    # Real launch context must preserve adoption without stopping or replacing the pair.
    from omnigent.cli import _build_host_daemon_env
    from omnigent.host.daemon_lifecycle import DAEMON_CONFIG_SIG_ENV_VAR
    from omnigent.planes.supervisor import _identity

    pair = not context.startswith("single")
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "user"))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "1")
    monkeypatch.setenv("OMNIGENT_CONFIG", str(tmp_path / "config.yaml"))
    (tmp_path / "config.yaml").write_text("{}\n")
    for name in ("OMNIGENT_HOST_DAEMON_CONFIG_SIG", "OMNIGENT_PLANE", "OMNIGENT_RUNNER_ID"):
        monkeypatch.delenv(name, raising=False)
    for attr, name in (
        ("_LOCAL_SERVER_PID_PATH", "local_server.pid"),
        ("_LOCAL_SERVER_SIG_PATH", "local_server.sig"),
        ("_LOCAL_SERVER_BASE_PATH_PATH", "local_server.base_path"),
        ("_LOCAL_SERVER_LOG_REF_PATH", "local_server.logpath"),
    ):
        monkeypatch.setattr(local_server, attr, tmp_path / name)
    (tmp_path / "local_server.pid").write_text(f"{os.getpid()}\n8123\n")
    runtime = (
        local_server.server_config_signature(two_process=True)
        if pair
        else local_server.server_config_signature()
    )
    (tmp_path / "local_server.sig").write_text(runtime + "\n")
    if pair and context != "pair-missing-record":
        identity = _identity(os.getpid())
        (tmp_path / "plane-pair.json").write_text(
            json.dumps(
                {
                    "parent": identity,
                    "children": [identity, identity],
                    "ready": True,
                    "url": "http://127.0.0.1:8123",
                    "runtime_signature": runtime,
                    "local_signature": runtime,
                }
            )
        )
    exists = Path.exists

    def checked_exists(path):
        if not pair:
            assert path.name not in {"plane-pair.json", "plane-signature.key"}, (
                "single-process reuse touched pair state"
            )
        return exists(path)

    monkeypatch.setattr(Path, "exists", checked_exists)

    def must_not_spawn(*args, **kwargs):
        raise AssertionError("spawned despite healthy matching server record")

    original_kill = os.kill

    def must_not_stop(pid, signum):
        if signum == 0:
            return original_kill(pid, signum)
        raise AssertionError("stopped despite healthy matching server record")

    monkeypatch.setattr(subprocess, "Popen", must_not_spawn)
    monkeypatch.setattr(os, "kill", must_not_stop)
    # No real listener backs the faked server.
    monkeypatch.setattr(
        local_server,
        "_reused_server_listener_is_ours",
        lambda port, pid: (port, pid) == (8123, os.getpid()),
    )
    # HTTP and signals are outside boundaries; configuration and adoption remain real.
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"status": "ok"}))
    with httpx.Client(transport=transport) as client:

        def health(url, **kwargs):
            kwargs.pop("trust_env", None)
            return client.get(url, **kwargs)

        monkeypatch.setattr(httpx, "get", health)
        monkeypatch.setattr(
            httpx,
            "HTTPTransport",
            lambda **kwargs: httpx.MockTransport(lambda request: httpx.Response(401)),
        )
        if context == "pair-daemon":
            daemon_env = _build_host_daemon_env(server_url=None)
            daemon_env[DAEMON_CONFIG_SIG_ENV_VAR] = local_server.server_config_signature(
                include_features=True
            )
            with monkeypatch.context() as launch:
                for name in list(os.environ):
                    launch.delenv(name)
                for name, value in daemon_env.items():
                    launch.setenv(name, value)
                result = local_server.ensure_local_omnigent_server()
        elif context == "pair-runner":
            monkeypatch.setenv("OMNIGENT_PLANE", "session")
            monkeypatch.setenv("OMNIGENT_RUNNER_ID", "caller-runner")
            result = local_server.ensure_local_omnigent_server()
        elif context in {"single-local-optout", "pair-local-optout", "pair-runtime-drift"}:
            if context == "pair-runtime-drift":
                from omnigent.server.feature_flags import resolve_feature_flags

                current = "usage_page" in resolve_feature_flags().enabled_names()
                monkeypatch.setenv("OMNIGENT_FEATURES", "-usage_page" if current else "usage_page")
            else:
                monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")
            if context == "pair-runtime-drift":
                with pytest.raises(click.ClickException, match=r"two-process.*different settings"):
                    local_server.ensure_local_omnigent_server()
                assert (tmp_path / "local_server.pid").exists()
                assert (tmp_path / "plane-pair.json").exists()
                return
            result = local_server.ensure_local_omnigent_server()
        elif context == "pair-missing-record":
            with pytest.raises(click.ClickException, match=r"pair record|verify"):
                local_server.ensure_local_omnigent_server(two_process=True)
            assert (tmp_path / "local_server.pid").exists()
            return
        else:
            result = local_server.ensure_local_omnigent_server()
    assert result.url == "http://127.0.0.1:8123" and result.spawned is False


def test_ensure_local_omnigent_server_respawns_on_config_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A healthy server with a stale config sig is stopped and respawned.

    This is the auth-drift fix: when the running server was spawned under a
    different auth source (its sidecar sig differs from this invocation's),
    reuse must NOT happen — the old server is stopped and a fresh one
    spawned so the new config takes effect.
    """
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    # Sidecar holds a signature that does not match this invocation's.
    sig_file = tmp_path / "local_server.sig"
    sig_file.write_text("stale-signature-0000\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=8000: 8766)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))

    stopped: list[bool] = []
    monkeypatch.setattr(local_server, "stop_local_omnigent_server", lambda: stopped.append(True))

    spawned: list[bool] = []

    class _Proc:
        pid = 9100

        def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            spawned.append(True)

        def poll(self) -> None:
            return None

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)
    monkeypatch.setattr(
        local_server,
        "_wait_for_local_omnigent_server",
        lambda base_url, proc, log_path, timeout=45.0: None,
    )
    # Ownership probe confirms our own child holds the port (no contention).
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 9100)

    result = local_server.ensure_local_omnigent_server()

    assert result.url == "http://127.0.0.1:8766"
    # A config-drift respawn started a fresh server, so it is ours.
    assert result.spawned is True
    # The stale server was stopped before the fresh one spawned.
    assert stopped == [True]
    assert spawned == [True]
    # The fresh server's sidecar carries this invocation's signature.
    assert (tmp_path / "local_server.sig").read_text().strip() == (
        local_server.server_config_signature()
    )


def test_resolve_effective_base_path_falls_back_to_persisted_when_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With no explicit opinion, the running server's persisted base path wins.

    ``OMNIGENT_WEB_BASE_PATH`` is set only by the specific ``server
    --background --base-path`` invocation that chose it; every later,
    unrelated command has no opinion on it and must not be read as "root".
    """
    base_path_file = tmp_path / "local_server.base_path"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", base_path_file)
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)

    # No server has ever recorded one — root.
    assert local_server._resolve_effective_base_path() == ""

    base_path_file.write_text("/proxy/6767\n")
    # Still unset this invocation — falls back to the persisted value.
    assert local_server._resolve_effective_base_path() == "/proxy/6767"

    # An explicit (even empty-after-normalization) opinion overrides it.
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/")
    assert local_server._resolve_effective_base_path() == ""

    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/absproxy/9000")
    assert local_server._resolve_effective_base_path() == "/absproxy/9000"


def test_ensure_local_omnigent_server_reuses_configured_base_path_when_unset(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An invocation with no ``--base-path`` opinion reuses a subpath server.

    Regression test: a server was launched with ``--base-path /proxy/6767``
    (its sidecars persist that). A later, unrelated invocation (``omnigent
    run``, ``connect``, ...) does not set ``OMNIGENT_WEB_BASE_PATH`` at all.
    Before the fix, the signature computed "" for that field, never matched
    the running server's stamped signature, and every such command silently
    stopped and respawned the server back at the origin root.
    """
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    base_path_file = tmp_path / "local_server.base_path"
    base_path_file.write_text("/proxy/6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", base_path_file)
    # Stamp the sig as the original `--base-path /proxy/6767` launch would
    # have: computed with that value in effect.
    sig_file = tmp_path / "local_server.sig"
    sig_file.write_text(local_server.server_config_signature() + "\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )

    def _must_not_popen(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("spawned a new server despite a healthy configured one existing")

    monkeypatch.setattr(local_server.subprocess, "Popen", _must_not_popen)

    result = local_server.ensure_local_omnigent_server()
    assert result.url == "http://127.0.0.1:8123"
    assert result.spawned is False


def test_ensure_local_omnigent_server_respawn_injects_persisted_base_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A crash-recovery respawn with no explicit opinion still boots the
    replacement server under the persisted base path — not just its sidecar.

    Regression test: a server was launched with ``--base-path /proxy/6767``.
    It crashes (or a version bump forces a respawn) and this invocation
    has no ``OMNIGENT_WEB_BASE_PATH`` opinion of its own.
    ``_resolve_effective_base_path`` correctly falls back to the persisted
    value for the *signature* and the *sidecar record* — but the actual
    spawned subprocess only inherits ``os.environ``, which lacks the var.
    Without explicitly injecting it into the child's env, the replacement
    server boots at root while its own freshly-stamped sidecar claims the
    configured prefix, so every later invocation "correctly" reuses a
    server that is silently wrong.
    """
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)
    # No healthy server — forces a spawn (stands in for a crash or a
    # version-drift respawn; either way this invocation has no base-path
    # opinion of its own).
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=8000: 8765)
    base_path_file = tmp_path / "local_server.base_path"
    base_path_file.write_text("/proxy/6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", base_path_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "local_server.sig")
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))

    captured: dict[str, object] = {}

    class _Proc:
        pid = 9001

        def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            captured["env"] = env

        def poll(self) -> None:
            return None

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)
    monkeypatch.setattr(
        local_server,
        "_wait_for_local_omnigent_server",
        lambda base_url, proc, log_path, timeout=45.0: None,
    )
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 9001)

    result = local_server.ensure_local_omnigent_server()

    assert result.spawned is True
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMNIGENT_WEB_BASE_PATH"] == "/proxy/6767"


@pytest.mark.parametrize("features", ["usage_page", "-claude_osc_status"])
def test_server_config_signature_changes_with_features(
    monkeypatch: pytest.MonkeyPatch,
    features: str,
) -> None:
    """Changing the startup feature set forces a managed-server respawn."""
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)
    default_signature = local_server.server_config_signature()

    monkeypatch.setenv("OMNIGENT_FEATURES", features)
    overridden_signature = local_server.server_config_signature()

    assert default_signature != overridden_signature
    assert overridden_signature == local_server.server_config_signature()


@pytest.fixture
def frame_ancestors_sidecar(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the frame-ancestors sidecar at a temp file, never a real local server's."""
    sidecar = tmp_path / "local_server.frame_ancestors"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_FRAME_ANCESTORS_PATH", sidecar)
    monkeypatch.delenv("OMNIGENT_FRAME_ANCESTORS", raising=False)
    return sidecar


def test_server_config_signature_changes_with_framing_setting(
    monkeypatch: pytest.MonkeyPatch,
    frame_ancestors_sidecar: Path,
) -> None:
    """The server reads the framing setting at boot, so a changed value must respawn it."""
    before = local_server.server_config_signature(include_features=False)
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://*.github.dev")
    after = local_server.server_config_signature(include_features=False)
    assert before != after


def test_unset_framing_setting_keeps_a_running_servers_signature(
    monkeypatch: pytest.MonkeyPatch,
    frame_ancestors_sidecar: Path,
) -> None:
    """A later command that leaves the variable unset must not respawn a server started with it."""
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://*.github.dev")
    running = local_server.server_config_signature(include_features=False)
    frame_ancestors_sidecar.write_text("https://*.github.dev\n")
    monkeypatch.delenv("OMNIGENT_FRAME_ANCESTORS")
    assert local_server.server_config_signature(include_features=False) == running


def test_explicit_empty_framing_setting_is_a_change(
    monkeypatch: pytest.MonkeyPatch,
    frame_ancestors_sidecar: Path,
) -> None:
    """An explicitly empty framing value is a change from the running server's value."""
    frame_ancestors_sidecar.write_text("https://*.github.dev\n")
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "")
    cleared = local_server.server_config_signature(include_features=False)
    monkeypatch.delenv("OMNIGENT_FRAME_ANCESTORS")
    assert cleared != local_server.server_config_signature(include_features=False)


@pytest.mark.parametrize(
    "padded", ["https://*.github.dev ", "https://*.github.dev\r", " https://*.github.dev"]
)
def test_padded_framing_setting_keeps_a_running_servers_signature(
    monkeypatch: pytest.MonkeyPatch,
    frame_ancestors_sidecar: Path,
    padded: str,
) -> None:
    """The stored copy is read back stripped, so surrounding whitespace is not a change."""
    frame_ancestors_sidecar.write_text("https://*.github.dev\n")
    running = local_server.server_config_signature(include_features=False)
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", padded)
    assert local_server.server_config_signature(include_features=False) == running


def test_undecodable_framing_sidecar_reads_as_absent(
    monkeypatch: pytest.MonkeyPatch,
    frame_ancestors_sidecar: Path,
) -> None:
    """A sidecar that is not valid UTF-8 is treated as no recorded value."""
    frame_ancestors_sidecar.write_bytes(b"\xff\xfe https://*.github.dev\n")
    assert local_server.server_config_signature(include_features=False) == (
        local_server.server_config_signature(include_features=False, frame_ancestors="")
    )


def test_foreground_server_records_its_own_framing_setting(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frame_ancestors_sidecar: Path,
) -> None:
    """A foreground server without the variable records "", not a crashed server's sidecar."""
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "sig")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", tmp_path / "base")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "logpath")
    frame_ancestors_sidecar.write_text("https://*.github.dev\n")

    local_server.register_local_server(8000)

    assert frame_ancestors_sidecar.read_text().strip() == ""
    recorded_sig = (tmp_path / "sig").read_text().strip()
    assert recorded_sig == local_server.server_config_signature(frame_ancestors="")
    # A later command that leaves the variable unset reuses the server.
    assert recorded_sig == local_server.server_config_signature(include_features=True)


def test_clear_local_server_record_removes_frame_ancestors_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frame_ancestors_sidecar: Path,
) -> None:
    """Shutdown cleanup removes the framing sidecar together with the pidfile."""
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "sig")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", tmp_path / "base")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "logpath")
    monkeypatch.setenv("OMNIGENT_FRAME_ANCESTORS", "https://*.github.dev")
    local_server.register_local_server(8000)
    assert frame_ancestors_sidecar.read_text().strip() == "https://*.github.dev"

    local_server.clear_local_server_record()

    assert not frame_ancestors_sidecar.exists()


def test_ensure_local_omnigent_server_respawn_injects_persisted_frame_ancestors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    frame_ancestors_sidecar: Path,
) -> None:
    """A respawn with no framing opinion boots the replacement under the persisted value.

    Mirrors the base-path respawn guarantee: the child inherits only ``os.environ``, which lacks
    the variable, so the resolved value must be injected explicitly.
    """
    monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH", raising=False)
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=8000: 8765)
    frame_ancestors_sidecar.write_text("https://*.github.dev\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", tmp_path / "base")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "local_server.sig")
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))

    captured: dict[str, object] = {}

    class _Proc:
        pid = 9001

        def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            captured["env"] = env

        def poll(self) -> None:
            return None

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)
    monkeypatch.setattr(
        local_server,
        "_wait_for_local_omnigent_server",
        lambda base_url, proc, log_path, timeout=45.0: None,
    )
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 9001)

    result = local_server.ensure_local_omnigent_server()

    assert result.spawned is True
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["OMNIGENT_FRAME_ANCESTORS"] == "https://*.github.dev"
    assert frame_ancestors_sidecar.read_text().strip() == "https://*.github.dev"


def test_server_config_signature_changes_with_session_title_instructions(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config_home = tmp_path / "config"
    config_home.mkdir()
    config_path = config_home / "config.yaml"
    config_path.write_text("{}\n")
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    sig_default = local_server.server_config_signature()

    config_path.write_text("session_title_instructions: Prefix titles with the current date.\n")
    sig_custom = local_server.server_config_signature()

    assert sig_default != sig_custom
    assert sig_custom == local_server.server_config_signature()


def test_remote_daemon_signature_ignores_local_server_features(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remote host daemons do not parse config for a server they do not own."""
    monkeypatch.setenv("OMNIGENT_FEATURES", "not-a-feature")

    assert local_server.server_config_signature(include_features=False)


def test_server_config_signature_changes_with_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A package-version bump changes the signature (auth held constant).

    This is what makes ``omni upgrade`` (and a manual ``uv tool upgrade``)
    cycle a running local server: the recorded signature no longer matches
    the upgraded CLI's, so ``ensure_local_omnigent_server`` respawns it on
    the new code through the existing config-drift path.
    """
    import importlib.metadata

    from omnigent.server import auth as auth_mod

    # Pin auth so only the version varies between the two signatures.
    monkeypatch.setattr(auth_mod, "resolve_auth_source", lambda: "noauth")

    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.0.0")
    sig_old = local_server.server_config_signature()

    monkeypatch.setattr(importlib.metadata, "version", lambda _name: "1.0.1")
    sig_new = local_server.server_config_signature()

    assert sig_old != sig_new
    # Same version → stable signature (no spurious respawns on every call).
    assert sig_new == local_server.server_config_signature()


@pytest.mark.parametrize(
    "case",
    [
        "same-settings",
        "unrelated-settings",
        "auth-settings",
        "bad-record",
        "not-ready",
        "session-unavailable",
        "project-unavailable",
        "project-success",
        "project-wrong-401",
    ],
)
def test_pair_adoption_checks_settings_and_both_health_boundaries(
    tmp_path, monkeypatch, caplog, case
):
    # Settings and probe failures form a component contract; no process grid is needed.
    from omnigent.planes.supervisor import _identity, adoptable

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "0")
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    original = local_server.server_config_signature()
    signature = local_server.server_config_signature(two_process=True)
    identity = _identity(os.getpid())
    record = {
        "ready": case != "not-ready",
        "parent": identity,
        "children": [identity, identity],
        "local_signature": signature,
        "runtime_signature": signature,
        "url": "http://127.0.0.1:8123",
    }
    (tmp_path / "plane-pair.json").write_text(
        "invalid JSON" if case == "bad-record" else json.dumps(record)
    )
    if case == "unrelated-settings":
        monkeypatch.setenv("OMNIGENT_ARTIFACT_LOCATION", str(tmp_path / "artifacts"))
    if case == "auth-settings":
        monkeypatch.setenv("OMNIGENT_AUTH_ENABLED", "1")
        monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "accounts")
    assert (local_server.server_config_signature() == original) is (case != "auth-settings")

    def session_health(url, **kwargs):
        assert url == record["url"] + "/health" and kwargs["trust_env"] is False
        return httpx.Response(503 if case == "session-unavailable" else 200)

    def project_health(request):
        assert request.url.path == "/health"
        assert "X-Omnigent-Plane-Token" not in request.headers
        if case == "project-unavailable":
            raise httpx.ReadTimeout("suspended peer", request=request)
        return httpx.Response(
            200 if case == "project-success" else 401,
            content=b"other middleware" if case == "project-wrong-401" else b"",
        )

    def project_transport(**kwargs):
        assert kwargs == {"uds": str(tmp_path / "plane-project.sock")}
        return httpx.MockTransport(project_health)

    monkeypatch.setattr(httpx, "get", session_health)
    monkeypatch.setattr(httpx, "HTTPTransport", project_transport)
    result = adoptable(tmp_path)
    assert result == (record["url"] if case in {"same-settings", "unrelated-settings"} else None)
    if case in {"auth-settings", "bad-record"}:
        assert "incompatible local settings" in caplog.text
    elif result is None:
        assert "unavailable health" in caplog.text


@pytest.mark.parametrize("mismatch", ["parent", "signature", "endpoint"])
def test_pair_publication_refuses_a_ready_record_from_another_launch(
    tmp_path, monkeypatch, caplog, mismatch
):
    # Ready and healthy are insufficient without the launch identity; never publish a foreign pair.
    import logging
    import time

    from omnigent.planes.supervisor import _identity

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    signature = local_server.server_config_signature(two_process=True)
    identity = _identity(os.getpid())
    record = {
        "ready": True,
        "parent": identity,
        "children": [identity, identity],
        "local_signature": signature,
        "runtime_signature": "another-launch" if mismatch == "signature" else signature,
        "url": "http://127.0.0.1:8124" if mismatch == "endpoint" else "http://127.0.0.1:8123",
    }
    (tmp_path / "plane-pair.json").write_text(json.dumps(record))
    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: httpx.Response(200))
    monkeypatch.setattr(
        httpx,
        "HTTPTransport",
        lambda **kwargs: httpx.MockTransport(lambda request: httpx.Response(401)),
    )
    caplog.set_level(logging.DEBUG, logger="omnigent.planes.supervisor")

    class Child:
        # The recorded identity is live but foreign to the simulated spawned child.
        pid = os.getpid() + 1 if mismatch == "parent" else os.getpid()
        stopped = False

        def poll(self):
            return 0 if self.stopped else None

        def terminate(self):
            self.stopped = True

        def wait(self, timeout):
            return 0

    # A controlled outside clock guarantees at least one readiness poll, even on a slow host.
    elapsed = [0.0]

    def advance(seconds):
        elapsed[0] += seconds

    monkeypatch.setattr(time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(time, "sleep", advance)
    child = Child()
    with pytest.raises(click.ClickException, match="failed to start"):
        local_server._wait_for_local_omnigent_server(
            "http://127.0.0.1:8123",
            child,
            tmp_path / "server.log",
            timeout=0.5,
            boot_ceiling=0.5,
            pair_signature=signature,
        )
    assert child.stopped
    assert not (tmp_path / "local_server.pid").exists()
    assert not any(
        entry.levelno >= logging.WARNING
        for entry in caplog.records
        if entry.name == "omnigent.planes.supervisor"
    )


@pytest.mark.parametrize("mode", ["single", "pair-readiness", "pair-base-path"])
def test_ensure_local_omnigent_server_spawns_when_none_healthy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
    caplog,
) -> None:
    """With no healthy server, spawn one on a loopback port and record it.

    Verifies the spawn path: a free port is bound, the server subprocess is
    launched as ``omnigent server`` on 127.0.0.1, the pidfile records
    ``pid\\nport``, and the chosen port is returned.
    The pair row delays readiness after public health, then immediately reuses the pair.
    """
    import logging

    caplog.set_level(logging.DEBUG, logger="omnigent.planes.supervisor")
    two_process = mode != "single"
    base_path = "/proxy/8765" if mode == "pair-base-path" else ""
    if not two_process:
        monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "")
    # ensure_local_omnigent_server picks the port via pick_local_port (prefers :8000,
    # falls back to a free one). Stub it to a fixed port so the assertion is
    # deterministic regardless of whether :8000 happens to be free on the box.
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=8000: 8765)
    pid_file = tmp_path / "local_server.pid"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    sig_file = tmp_path / "local_server.sig"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    base_path_file = tmp_path / "local_server.base_path"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_BASE_PATH_PATH", base_path_file)
    if base_path:
        base_path_file.write_text(base_path + "\n")
        monkeypatch.delenv("OMNIGENT_WEB_BASE_PATH")
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )
    # Point the persistent data dir at tmp so the test does not write to the
    # developer's real ~/.omnigent.
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    # The spawned server inherits the parent env unmodified — there is no
    # profile flag anymore, so an ambient DATABRICKS_CONFIG_PROFILE must
    # pass through to the server env as-is (asserted below).
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "ambient")

    captured: dict[str, object] = {}
    spawns = []
    pair_record = tmp_path / "plane-pair.json"

    class _Proc:
        pid = os.getpid() if two_process else 9001

        def __init__(self, args: list[str], *, env: dict[str, str], **_kwargs: object) -> None:
            captured["args"] = args
            captured["env"] = env
            spawns.append(self)
            if two_process:
                from omnigent.planes.supervisor import _identity

                identity = _identity(self.pid)
                # A restart can remove the sidecar after the launch settings were captured.
                base_path_file.unlink(missing_ok=True)
                with monkeypatch.context() as child:
                    child.setenv("OMNIGENT_WEB_BASE_PATH", env["OMNIGENT_WEB_BASE_PATH"])
                    signature = local_server.server_config_signature(two_process=True)
                pair_record.write_text(
                    json.dumps(
                        {
                            "parent": identity,
                            "children": [identity, identity],
                            "ready": False,
                            "url": "http://127.0.0.1:8765",
                            "local_signature": signature,
                            "runtime_signature": signature,
                        }
                    )
                )

        def poll(self) -> None:
            return None

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)
    # Skip the real health poll; we assert on spawn wiring, not boot.
    if not two_process:
        monkeypatch.setattr(
            local_server,
            "_wait_for_local_omnigent_server",
            lambda base_url, proc, log_path, timeout=45.0: None,
        )
    else:
        # Public health can precede pair readiness; returning early breaks the next caller.
        probes = 0

        def health(url, **kwargs):
            nonlocal probes
            probes += 1
            assert probes <= 4 or pid_file.exists(), (
                "ready pair never accepted after sidecar removal"
            )
            record = json.loads(pair_record.read_text())
            if not record["ready"]:
                assert not pid_file.exists(), "published registration before pair readiness"
            if probes >= 2:
                record["ready"] = True
                pair_record.write_text(json.dumps(record))
            return httpx.Response(200)

        monkeypatch.setattr(httpx, "get", health)
        monkeypatch.setattr(
            httpx,
            "HTTPTransport",
            lambda **kwargs: httpx.MockTransport(lambda request: httpx.Response(401)),
        )

        def no_stop(pid, signum):
            assert signum == 0, "stopped the pair during startup or immediate reuse"

        monkeypatch.setattr(os, "kill", no_stop)
    # Ownership probe confirms our own child holds the port (no contention).
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: _Proc.pid)
    # No real listener backs the faked server.
    monkeypatch.setattr(
        local_server,
        "_reused_server_listener_is_ours",
        lambda port, pid: (port, pid) == (8765, _Proc.pid),
    )

    result = local_server.ensure_local_omnigent_server(two_process=two_process)
    if two_process:
        assert json.loads(pair_record.read_text())["ready"], "returned before pair readiness"
        reused = local_server.ensure_local_omnigent_server(two_process=True)
        assert reused.url == result.url and reused.spawned is False
        assert len(spawns) == 1
        assert not any(
            item.levelno >= logging.WARNING
            for item in caplog.records
            if item.name == "omnigent.planes.supervisor"
        )

    assert result.url == "http://127.0.0.1:8765"
    assert base_path_file.read_text().strip() == base_path
    # Spawned a fresh server (none was healthy) — reported as ours.
    assert result.spawned is True
    args = captured["args"]
    assert isinstance(args, list)
    assert "server" in args
    assert "127.0.0.1" in args
    assert "8765" in args
    # Pidfile records PID then port — the contract _read_local_server_pid_file
    # parses; a wrong order silently breaks reuse on the next run.
    assert pid_file.read_text() == f"{_Proc.pid}\n8765\n"
    # The config-signature sidecar is stamped so a later differently-configured
    # invocation respawns instead of reusing this server.
    assert sig_file.read_text().strip() == local_server.server_config_signature(
        two_process=two_process
    )
    env = captured["env"]
    assert isinstance(env, dict)
    # Ambient passthrough, no injection: the spawned server sees the
    # shell's own DATABRICKS_CONFIG_PROFILE, untouched.
    assert env["DATABRICKS_CONFIG_PROFILE"] == "ambient"


@pytest.mark.parametrize("entrypoint", ["module", "console", "runner", "pair-config"])
def test_spawn_local_server_preserves_runtime_and_workspace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, entrypoint: str
) -> None:
    """Keep the selected runtime, cwd, and state paths without workspace imports."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "workspace_tool_module.py").write_text("def echo(message):\n    return message\n")
    conflicting = workspace / "omnigent"
    conflicting.mkdir()
    (conflicting / "__init__.py").write_text(
        'raise RuntimeError("conflicting workspace omnigent checkout was imported")\n'
    )
    monkeypatch.chdir(workspace)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_AUTH_PROVIDER", "header")
    for name in ("PYTHONSAFEPATH", "PYTHONPATH", "OMNIGENT_DATABASE_URI"):
        monkeypatch.delenv(name, raising=False)

    if entrypoint == "pair-config":
        global_config = local_server.global_config_path()
        global_config.parent.mkdir(parents=True)
        global_config.write_text("admins: [global-admin]\n")
        selected_config = tmp_path / "selected.yaml"
        selected_config.write_text("admins: [explicit-admin]\n")
        monkeypatch.setenv("OMNIGENT_CONFIG", str(selected_config))
    with patch.object(local_server.subprocess, "Popen") as popen:
        local_server._spawn_local_server(8765, "", two_process=entrypoint == "pair-config")
    popen.assert_called_once()
    args = popen.call_args.args[0]
    kwargs = popen.call_args.kwargs
    if entrypoint == "pair-config":
        # Background pair selection matches the existing single-process launcher.
        assert args[args.index("--config") + 1] == str(global_config)
    module_index = args.index("-m")
    assert args[module_index + 1 : module_index + 3] == ["omnigent.cli", "server"]
    # Exercise the captured interpreter options without starting a server
    # or inheriting the developer's credentials.
    probe_env = {
        name: value
        for name, value in kwargs["env"].items()
        if name in {"PATH", "SYSTEMROOT", "WINDIR", "OMNIGENT_CONFIG_HOME", "OMNIGENT_DATA_DIR"}
    }
    probe_env.update(HOME=str(tmp_path), USERPROFILE=str(tmp_path))
    probe = textwrap.dedent("""\
        import contextlib, importlib.util, io, json, os, runpy, sys

        startup_path = list(sys.path)
        import omnigent
        from omnigent.config import global_config_path
        from omnigent.host.local_server import _local_data_dir

        # --help runs the CLI entry without starting a server.
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                sys.argv = ["omnigent.cli", "--help"]
                if os.environ["OMNIGENT_TEST_ENTRYPOINT"] == "module":
                    runpy.run_module("omnigent.cli", run_name="__main__")
                elif os.environ["OMNIGENT_TEST_ENTRYPOINT"] == "runner":
                    from omnigent.runner import _entry
                    async def complete():
                        pass
                    _entry._run_tunnel_from_env = complete
                    _entry.main()
                else:
                    from omnigent.cli import main
                    main()
            except SystemExit as exc:
                assert exc.code == 0, exc.code

        print(json.dumps(dict(
            workspace_module_found=importlib.util.find_spec("workspace_tool_module") is not None,
            dispatch_path=list(sys.path),
            safe_path=sys.flags.safe_path,
            startup_path=startup_path,
            cwd=os.getcwd(),
            runtime=omnigent.__file__,
            config=str(global_config_path()),
            data=str(_local_data_dir()),
        )))
    """)
    result = subprocess.run(
        [*args[:module_index], "-c", probe],
        cwd=kwargs.get("cwd"),
        env={**probe_env, "OMNIGENT_TEST_ENTRYPOINT": entrypoint},
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    observed = json.loads(result.stdout)
    assert "" not in observed["startup_path"]
    assert workspace.resolve() not in {Path(entry).resolve() for entry in observed["startup_path"]}
    assert observed["safe_path"] is True
    assert not observed["workspace_module_found"]
    assert "" not in observed["dispatch_path"]
    assert workspace.resolve() not in {
        Path(entry).resolve() for entry in observed["dispatch_path"]
    }
    assert Path(observed["runtime"]).resolve() == Path(omnigent.__file__).resolve()
    assert Path(observed["cwd"]) == workspace.resolve()
    assert Path(observed["config"]) == local_server.global_config_path()
    assert Path(observed["data"]) == local_server._local_data_dir()


def test_stop_local_omnigent_server_reports_a_terminated_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop reports ``True`` only when it terminated a live recorded server."""
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: pid == 4242)
    terminated: list[int] = []
    monkeypatch.setattr(local_server, "_terminate_pid", lambda pid: terminated.append(pid) or True)

    assert local_server.stop_local_omnigent_server() is True
    assert terminated == [4242]
    assert not pid_file.exists()


def test_stop_local_omnigent_server_false_when_the_process_outlives_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An attempted stop is not a stop: an unconfirmed exit reports ``False``."""
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: True)
    monkeypatch.setattr(local_server, "_terminate_pid", lambda pid: False)

    assert local_server.stop_local_omnigent_server() is False
    assert pid_file.exists(), "a live server's record must survive a failed stop"


@pytest.mark.parametrize(
    ("alive_sequence", "expected"),
    [([False], True), ([True, True, False], True), ([True] * 400, False)],
)
def test_terminate_pid_reports_a_confirmed_exit(
    monkeypatch: pytest.MonkeyPatch, alive_sequence: list[bool], expected: bool
) -> None:
    """``_terminate_pid`` is ``True`` only once the process is observed gone."""
    answers = iter(alive_sequence)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: next(answers, alive_sequence[-1]))
    monkeypatch.setattr(local_server.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(local_server.time, "sleep", lambda _s: None)
    clock = iter(float(t) for t in range(100_000))
    monkeypatch.setattr(local_server.time, "monotonic", lambda: next(clock))

    assert local_server._terminate_pid(4242) is expected


def test_stop_local_omnigent_server_leaves_a_recycled_pid_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recorded pid that no longer names the server is not signalled; only its record goes."""
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: False)
    monkeypatch.setattr(
        local_server, "_terminate_pid", lambda pid: pytest.fail(f"signalled recycled pid {pid}")
    )

    assert local_server.stop_local_omnigent_server() is False
    assert not pid_file.exists()


def test_stop_local_omnigent_server_drops_a_pid_another_user_owns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable recycled pid that refuses SIGTERM loses its record, uncounted and unwaited."""
    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n6767\n")
    sig_file = tmp_path / "local_server.sig"
    sig_file.write_text("sig\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)

    class _OtherUsersProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def status(self) -> str:
            raise psutil.AccessDenied(self.pid)

        def cmdline(self) -> list[str]:
            raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(
        local_server,
        "psutil",
        SimpleNamespace(
            Process=_OtherUsersProcess,
            AccessDenied=psutil.AccessDenied,
            NoSuchProcess=psutil.NoSuchProcess,
            Error=psutil.Error,
            STATUS_ZOMBIE=psutil.STATUS_ZOMBIE,
        ),
    )
    signals: list[tuple[int, int]] = []

    def _refuse(pid: int, sig: int) -> None:
        signals.append((pid, sig))
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(local_server.os, "kill", _refuse)
    monkeypatch.setattr(
        local_server.time, "sleep", lambda _s: pytest.fail("waited on a pid it cannot signal")
    )

    assert local_server.stop_local_omnigent_server() is False
    assert signals == [(4242, signal.SIGTERM)]
    assert not pid_file.exists()
    assert not sig_file.exists()


@pytest.mark.parametrize(
    ("pair_outcome", "supervisor_alive", "expected"),
    [(True, False, True), (True, True, False), ("managed-survivors", False, False)],
)
def test_stop_local_omnigent_server_reports_a_pair_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pair_outcome: object,
    supervisor_alive: bool,
    expected: bool,
) -> None:
    """A pair stop counts once the supervisor is gone and no recorded process survived."""
    from omnigent.planes import supervisor

    pid_file = tmp_path / "local_server.pid"
    pid_file.write_text("4242\n6767\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: True)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: supervisor_alive)
    monkeypatch.setattr(
        local_server, "_terminate_pid", lambda pid: pytest.fail("the pair stop owns the signals")
    )

    def _stop_pair(root: Path, pid: int, *, managed_signature: str | None) -> bool:
        if pair_outcome == "managed-survivors":
            survivors = supervisor.PairSurvivors([4243])
            survivors.managed_pair = True
            raise survivors
        return bool(pair_outcome)

    monkeypatch.setattr(supervisor, "stop_recorded_pair", _stop_pair)

    assert local_server.stop_local_omnigent_server() is expected
    assert not pid_file.exists()


def test_stop_local_omnigent_server_false_without_a_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "absent.pid")

    assert local_server.stop_local_omnigent_server() is False


@pytest.mark.parametrize(
    ("alive", "cmdline", "expected"),
    [
        (False, ["python", "-m", "omnigent.cli", "server"], False),
        (True, ["python", "-m", "omnigent.cli", "server"], True),
        (
            True,
            [
                "python",
                "-P",
                "-m",
                "omnigent.cli",
                "server",
                "--host",
                "127.0.0.1",
                "--port",
                "6767",
            ],
            True,
        ),
        (True, ["python", "-m", "omnigent.cli", "server", "--port=6767"], True),
        (True, ["python", "-m", "omnigent.cli", "server", "--port", "8123"], False),
        (True, ["python", "-m", "omnigent.cli", "host", "status"], False),
        (True, ["/venv/bin/python", "/home/u/.local/bin/omni", "server", "--background"], True),
        (True, ["/venv/bin/python", "/home/u/.local/bin/omnigent", "server"], True),
        (True, ["/c/Users/u/Scripts/omni.exe", "server"], True),
        (True, ["sshd: user@pts/0"], False),
        (True, ["less", "omni-notes.txt"], False),
        (True, ["tail", "-f", "/home/u/.omnigent/logs/server.log"], False),
        (True, [], False),
        (True, psutil.AccessDenied(4242), True),
        (True, psutil.NoSuchProcess(4242), False),
    ],
)
def test_pid_is_local_server_requires_a_server_launch_on_the_recorded_port(
    monkeypatch: pytest.MonkeyPatch, alive: bool, cmdline: object, expected: bool
) -> None:
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: alive)

    class _Proc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def cmdline(self) -> list[str]:
            if isinstance(cmdline, Exception):
                raise cmdline
            return list(cmdline)  # type: ignore[call-overload]

    monkeypatch.setattr(
        local_server,
        "psutil",
        SimpleNamespace(Process=_Proc, NoSuchProcess=psutil.NoSuchProcess, Error=psutil.Error),
    )

    assert local_server._pid_is_local_server(4242, 6767) is expected


@pytest.mark.posix_only
@pytest.mark.parametrize("operation", ["stop", "stop-without-budget", "recover"])
def test_legacy_pair_refusal_preserves_live_records_without_signalling(
    tmp_path, monkeypatch, operation
):
    # Refusal depends on record format, not on a child process or shutdown timing.
    import psutil

    from omnigent.planes.supervisor import PairLease

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    for attr, name in (
        ("_LOCAL_SERVER_PID_PATH", "local_server.pid"),
        ("_LOCAL_SERVER_SIG_PATH", "local_server.sig"),
        ("_LOCAL_SERVER_BASE_PATH_PATH", "local_server.base_path"),
    ):
        monkeypatch.setattr(local_server, attr, tmp_path / name)
    identity = {"pid": os.getpid(), "created": psutil.Process().create_time()}
    record = {"parent": identity, "children": [identity]}
    if operation != "stop-without-budget":
        record["shutdown_grace_s"] = 0
    path = tmp_path / "plane-pair.json"
    path.write_text(json.dumps(record))
    local_server._write_local_server_record(
        os.getpid(), 8123, local_server.server_config_signature(two_process=True), ""
    )
    original_kill = os.kill

    def no_signal(pid, signum):
        assert signum == 0, "legacy identity must never authorize a signal"
        return original_kill(pid, signum)

    monkeypatch.setattr(os, "kill", no_signal)
    with pytest.raises(click.ClickException, match=r"legacy|older|verify"):
        if operation == "recover":
            with PairLease(tmp_path, "legacy-contract"):
                pass
        else:
            local_server.stop_local_omnigent_server()
    assert path.read_text() == json.dumps(record)
    assert (tmp_path / "local_server.pid").exists()


@pytest.mark.parametrize(
    ("record_kind", "supervisor_running", "process_running"),
    [
        ("live", True, True),
        ("unsigned", False, False),
        ("reused-pid", False, False),
        ("surviving-child", False, True),
        ("absent", False, False),
    ],
)
def test_local_pair_liveness_requires_a_signed_record_with_live_identities(
    tmp_path: Path, record_kind: str, supervisor_running: bool, process_running: bool
) -> None:
    from omnigent.planes.supervisor import (
        _identity,
        local_pair_has_live_process,
        local_pair_is_running,
    )

    parent = _identity(os.getpid())
    children = []
    if record_kind in ("reused-pid", "surviving-child"):
        parent["started"] -= 1
    if record_kind == "surviving-child":
        children.append(_identity(os.getpid()))
    record = {"parent": parent, "children": children, "local_signature": "sig"}
    if record_kind == "unsigned":
        del record["local_signature"]
    if record_kind != "absent":
        (tmp_path / "plane-pair.json").write_text(json.dumps(record))

    assert local_pair_is_running(tmp_path) is supervisor_running
    assert local_pair_has_live_process(tmp_path) is process_running


@pytest.mark.posix_only
@pytest.mark.parametrize(
    "record_kind",
    [
        "absent",
        "legacy",
        "pair",
        "wrong-child",
        "wrong-parent",
        "stale-pair-single",
        "stale-pair-single-survivor",
        "dead-parent",
        "zombie-parent",
        "recovery-drain",
        "retain-live",
        "clock-shift",
        "legacy-wall-clock-dead",
        "survivor",
    ],
)
def test_managed_stop_respects_recorded_pair_identities(
    tmp_path, monkeypatch, caplog, record_kind
):
    # Real disposable processes reveal unsafe PID reuse and survivors after a supervisor timeout.
    import contextlib
    import sys

    import psutil

    from omnigent.planes.supervisor import _identity, _process

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    for attr, name in (
        ("_LOCAL_SERVER_PID_PATH", "local_server.pid"),
        ("_LOCAL_SERVER_SIG_PATH", "local_server.sig"),
        ("_LOCAL_SERVER_BASE_PATH_PATH", "local_server.base_path"),
        ("_LOCAL_SERVER_LOG_REF_PATH", "local_server.logpath"),
    ):
        monkeypatch.setattr(local_server, attr, tmp_path / name)
    # The stand-ins are not server launches; the command-line guard has its own tests.
    monkeypatch.setattr(
        local_server, "_pid_is_local_server", lambda pid, port: local_server._pid_alive(pid)
    )
    processes = []

    def launch(ignore_term=False, drain_s=0):
        script = "import signal, time\n"
        if ignore_term:
            script += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        if drain_s:
            script += (
                "def drain(*args):\n"
                f"    time.sleep({drain_s})\n"
                f"    open({str(tmp_path / 'drained')!r}, 'w').write('complete')\n"
                "    raise SystemExit(0)\n"
                "signal.signal(signal.SIGTERM, drain)\n"
            )
        script += "print('ready', flush=True)\ntime.sleep(120)\n"
        process = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE)
        processes.append(process)
        assert process.stdout.readline() == b"ready\n"
        return process

    try:
        parent = launch(record_kind in ("pair", "wrong-child"))
        child = launch(drain_s=11 if record_kind == "recovery-drain" else 0)
        parent_identity = _identity(parent.pid)
        child_identity = _identity(child.pid)
        if record_kind == "wrong-child":
            child_identity["started"] -= 1
        if record_kind == "wrong-parent" or record_kind.startswith("stale-pair-single"):
            parent_identity["started"] -= 1
        pair_signature = local_server.server_config_signature(two_process=True)
        record = {
            "parent": parent_identity,
            "children": [child_identity],
            "shutdown_grace_s": 0,
            "local_signature": pair_signature,
        }
        if record_kind.startswith("legacy-wall-clock"):
            record["parent"] = {
                "pid": parent.pid,
                "created": psutil.Process(parent.pid).create_time(),
            }
            record["children"] = [
                {"pid": child.pid, "created": psutil.Process(child.pid).create_time()}
            ]
        if record_kind == "recovery-drain":
            from omnigent.planes.supervisor import shutdown_grace

            record["shutdown_grace_s"] = shutdown_grace(20)
        if record_kind == "legacy":
            del record["shutdown_grace_s"]
        if record_kind not in ("absent", "retain-live"):
            (tmp_path / "plane-pair.json").write_text(json.dumps(record))
        # The current managed registration, not stale metadata, determines ordinary-stop ownership.
        local_server._write_local_server_record(
            parent.pid,
            8123,
            local_server.server_config_signature()
            if record_kind.startswith("stale-pair-single")
            else pair_signature,
            "",
        )

        if record_kind in {"survivor", "stale-pair-single-survivor"}:
            real_kill = os.kill

            # Model the OS accepting signals while owned processes remain uninterruptible.
            def delayed_signal(pid, signum):
                protected = (
                    (child.pid,)
                    if record_kind.startswith("stale-pair-single")
                    else (parent.pid, child.pid)
                )
                if pid not in protected:
                    return real_kill(pid, signum)
                return None

            with monkeypatch.context() as boundary:
                boundary.setattr(os, "kill", delayed_signal)
                local_server.stop_local_omnigent_server()
            if record_kind.startswith("stale-pair-single"):
                assert parent.wait(timeout=2) is not None
            else:
                assert parent.poll() is None
            assert child.poll() is None
            assert (tmp_path / "plane-pair.json").exists()
            assert not (tmp_path / "local_server.pid").exists()
            assert str(child.pid) in caplog.text and "survived SIGKILL" in caplog.text
            return

        if record_kind == "clock-shift":
            if not sys.platform.startswith("linux"):
                pytest.skip("Boot-time reader adjustment is Linux-only")
            import psutil._pslinux as pslinux

            original_boot_time = pslinux.boot_time
            monkeypatch.setattr(pslinux, "boot_time", lambda: original_boot_time() + 3600)
            assert _process(child_identity) is not None
        if record_kind == "legacy-wall-clock-dead":
            parent.kill()
            child.kill()
            parent.wait(timeout=5)
            child.wait(timeout=5)
            local_server.stop_local_omnigent_server()
            assert not (tmp_path / "local_server.pid").exists()
            assert not (tmp_path / "plane-pair.json").exists()
            return

        if record_kind in ("dead-parent", "zombie-parent", "recovery-drain"):
            parent.kill()
            if record_kind == "zombie-parent":
                from tests._helpers.polling import poll_until

                poll_until(
                    lambda: psutil.Process(parent.pid).status() == psutil.STATUS_ZOMBIE,
                    timeout_s=2,
                    interval_s=0.01,
                )
            else:
                parent.wait(timeout=5)
        if record_kind in ("dead-parent", "zombie-parent"):
            import signal

            os.kill(child.pid, signal.SIGSTOP)
        if record_kind == "retain-live":
            from omnigent.planes.supervisor import PairLease, reusable

            with PairLease(tmp_path, "retention-contract") as lease:
                record["parent"] = _identity(os.getpid())
                (tmp_path / "plane-pair.json").write_text(json.dumps(record))
                lease.mark_stopping()
                with pytest.raises(click.ClickException, match="stopping"):
                    reusable(tmp_path)
            assert (tmp_path / "plane-pair.json").exists()
            assert child.poll() is None
            return
        if record_kind == "recovery-drain":
            from omnigent.planes.supervisor import PairLease

            # Recovery must honor the recorded grace rather than the 10-second fallback.
            with PairLease(tmp_path, "recovery-contract"):
                assert child.wait(timeout=2) == 0
                assert (tmp_path / "drained").read_text() == "complete"
        else:
            local_server.stop_local_omnigent_server()

        if record_kind == "wrong-parent":
            assert parent.poll() is None
        else:
            assert parent.wait(timeout=2) is not None
        if record_kind in (
            "pair",
            "dead-parent",
            "zombie-parent",
            "recovery-drain",
            "clock-shift",
            "wrong-parent",
            "stale-pair-single",
        ):
            assert child.wait(timeout=2) is not None
        else:
            assert child.poll() is None
        if record_kind != "recovery-drain":
            assert not (tmp_path / "local_server.pid").exists()
        if record_kind in ("dead-parent", "zombie-parent"):
            assert not (tmp_path / "plane-pair.json").exists()
    finally:
        for process in processes:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            process.wait(timeout=5)
            process.stdout.close()


def test_stop_local_omnigent_server_waits_for_process_exit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``stop_local_omnigent_server`` blocks until the server process dies.

    The bug: fire-and-forget SIGTERM left the port bound until the OS
    reaped the process, so the next ``ensure_local_omnigent_server`` or
    ``omnigent server`` failed to bind. The fix polls ``_pid_alive``
    until the process exits. This test verifies the poll loop runs and
    that both the pidfile and sig sidecar are cleaned up.
    """
    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    pid_file.write_text("7777\n8000\n")
    sig_file.write_text("somesig\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )

    kill_signals: list[int] = []

    def _fake_kill(pid: int, sig: int) -> None:
        kill_signals.append(sig)

    monkeypatch.setattr(local_server.os, "kill", _fake_kill)

    # Simulate the process dying after 2 alive checks.
    alive_calls = 0

    def _fake_pid_alive(pid: int) -> bool:
        nonlocal alive_calls
        alive_calls += 1
        # First two checks: alive (pre-SIGTERM guard + first poll iteration).
        # Third check: dead.
        return alive_calls <= 2

    monkeypatch.setattr(local_server, "_pid_alive", _fake_pid_alive)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: True)
    # Eliminate real sleeps — the poll interval is irrelevant in the test.
    monkeypatch.setattr(local_server.time, "sleep", lambda _s: None)

    local_server.stop_local_omnigent_server()

    import signal as signal_mod

    # SIGTERM was sent exactly once — the process exited before the
    # grace period, so SIGKILL was never needed.
    assert kill_signals == [signal_mod.SIGTERM], (
        f"Expected a single SIGTERM, got {kill_signals}. "
        f"If SIGKILL is present, the poll loop didn't detect the process exit."
    )
    # alive_calls >= 3 proves the poll loop ran (not just fire-and-forget).
    assert alive_calls >= 3, (
        f"_pid_alive called {alive_calls} time(s) — expected ≥3 "
        f"(guard + poll + exit-detect). If 1, the wait loop was skipped."
    )
    # Pidfile and sig sidecar cleaned up.
    assert not pid_file.exists()
    assert not sig_file.exists()


def test_stop_local_omnigent_server_escalates_to_sigkill(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Grace period exhaustion escalates to SIGKILL so the port is freed.

    A wedged server that ignores SIGTERM must be force-killed, otherwise
    the port stays bound indefinitely. The test stubs ``time.monotonic``
    to simulate the grace period expiring, then verifies SIGKILL is sent.
    """
    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    pid_file.write_text("8888\n8000\n")
    sig_file.write_text("sig\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )

    kill_signals: list[int] = []

    def _fake_kill(pid: int, sig: int) -> None:
        kill_signals.append(sig)

    monkeypatch.setattr(local_server.os, "kill", _fake_kill)

    # Process stays alive through SIGTERM grace period, dies after SIGKILL.
    def _fake_pid_alive(pid: int) -> bool:
        import signal as signal_mod

        # Die only after SIGKILL has been sent.
        return signal_mod.SIGKILL not in kill_signals

    monkeypatch.setattr(local_server, "_pid_alive", _fake_pid_alive)
    monkeypatch.setattr(local_server, "_pid_is_local_server", lambda pid, port: True)

    # Fast-forward time so the grace period expires immediately.
    clock = [0.0]

    def _fake_monotonic() -> float:
        clock[0] += 1.0
        return clock[0]

    monkeypatch.setattr(local_server.time, "monotonic", _fake_monotonic)
    monkeypatch.setattr(local_server.time, "sleep", lambda _s: None)

    local_server.stop_local_omnigent_server()

    import signal as signal_mod

    # Both SIGTERM and SIGKILL must have been sent, in that order.
    assert signal_mod.SIGTERM in kill_signals, "SIGTERM was never sent"
    assert signal_mod.SIGKILL in kill_signals, (
        "SIGKILL was never sent — the grace period expiry didn't escalate"
    )
    assert kill_signals.index(signal_mod.SIGTERM) < kill_signals.index(signal_mod.SIGKILL), (
        "SIGKILL was sent before SIGTERM — escalation order is wrong"
    )
    assert not pid_file.exists()
    assert not sig_file.exists()


def test_local_data_dir_honors_data_dir_not_config_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_local_data_dir`` isolates the runtime DB via ``OMNIGENT_DATA_DIR`` only.

    Two worktrees sharing ``~/.omnigent/chat.db`` with divergent Alembic
    heads can't migrate the shared DB, so the daemon-backed server fails to
    boot. ``OMNIGENT_DATA_DIR`` is the purpose-built data-isolation knob.
    ``OMNIGENT_CONFIG_HOME`` MUST NOT move the DB — it isolates config only;
    overloading it broke HOME-based data isolation (the resumption e2e tests
    set ``HOME`` to control the DB while inheriting a shared CONFIG_HOME).
    """
    monkeypatch.delenv("OMNIGENT_DATA_DIR", raising=False)
    monkeypatch.delenv("OMNIGENT_CONFIG_HOME", raising=False)
    # Default: ~/.omnigent.
    assert local_server._local_data_dir() == Path.home() / ".omnigent"
    # CONFIG_HOME does NOT move the data dir — a failure here means config
    # isolation is leaking back into data-dir selection.
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "cfg"))
    assert local_server._local_data_dir() == Path.home() / ".omnigent"
    # DATA_DIR is the data-isolation knob.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    assert local_server._local_data_dir() == tmp_path / "data"


def test_pick_local_port_returns_preferred_when_free() -> None:
    """``pick_local_port`` returns the preferred port when it's bindable.

    The local server prefers a stable port (8000) so its URL is identical
    across ``omnigent server`` and daemon spawns. We use an
    OS-assigned free port as ``preferred`` here so the assertion is
    deterministic regardless of what's already bound on the host (8000
    is often busy on shared CI boxes).
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = int(probe.getsockname()[1])
    # Socket closed: the port is now free, so pick must hand it straight back.

    assert local_server.pick_local_port(free_port) == free_port


def test_pick_local_port_falls_back_when_preferred_taken() -> None:
    """A bound preferred port forces a fallback to a different free port.

    Holding a listener on ``preferred`` makes its bind-test fail; the
    helper must return some OTHER, still-usable port rather than raising
    or returning the busy one — this is what lets the fallback never
    break daemon discovery (which keys off the pidfile, not the port).
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        busy_port = int(taken.getsockname()[1])

        chosen = local_server.pick_local_port(busy_port)

        assert chosen != busy_port
        # The fallback must itself be bindable, not just a different number.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as verify:
            verify.bind(("127.0.0.1", chosen))


def test_register_then_clear_local_server_round_trip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``register_local_server`` writes our pid+port; ``clear`` removes it.

    This is the handshake that lets a foreground ``omnigent server``
    advertise itself to the daemon: register writes ``<pid>\\n<port>\\n``
    so :func:`local_server_url_if_healthy` can discover it, and the
    shutdown clear leaves no stale record behind.
    """
    import os

    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )

    local_server.register_local_server(8000)
    assert pid_file.read_text() == f"{os.getpid()}\n8000\n"
    # The sig sidecar is written alongside the pidfile.
    assert sig_file.exists()

    local_server.clear_local_server_record()
    # Both files die together — a stale sig must not outlive the pidfile.
    assert not pid_file.exists()
    assert not sig_file.exists()


def test_register_local_server_stamps_matching_sig(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A foreground server's sidecar matches what connect/run compute.

    The regression this guards against: ``register_local_server`` wrote only the
    pidfile, so a foreground ``omnigent server`` presented no sig and the
    next ``connect``/``run`` saw ``None != desired`` and stopped + respawned
    it. With the sig stamped, the reuse path in ``ensure_local_omnigent_server``
    short-circuits to the healthy URL WITHOUT spawning — proving the
    foreground server is now reusable. Both sides compute the signature
    from the same resolved auth source, so the two signatures agree.
    """
    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )

    # Foreground `omnigent server` advertises itself in the pidfile + sig.
    local_server.register_local_server(8000)
    assert sig_file.read_text().strip() == local_server.server_config_signature()

    # A later connect/run under the same config finds it healthy and reuses
    # it — Popen must NOT fire (that would be the stop-and-respawn bug).
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000"
    )

    def _must_not_popen(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("respawned a foreground server with a matching sig")

    monkeypatch.setattr(local_server.subprocess, "Popen", _must_not_popen)

    result = local_server.ensure_local_omnigent_server()
    assert result.url == "http://127.0.0.1:8000"
    # Reused the foreground server — no respawn (the prior respawn regression).
    assert result.spawned is False


def test_clear_local_server_record_leaves_other_pids_alone(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Clear is a no-op when the pidfile points at a different process.

    The foreground server must never delete the record of a
    daemon-spawned server (or vice versa) on its own shutdown — only the
    process that registered itself may clear the file. We seed a foreign
    pid and assert the file survives.
    """
    import os

    pid_file = tmp_path / "local_server.pid"
    # A pid that is not ours; the value need not be alive for this check.
    pid_file.write_text(f"{os.getpid() + 1}\n9100\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)

    local_server.clear_local_server_record()

    assert pid_file.exists()
    assert pid_file.read_text() == f"{os.getpid() + 1}\n9100\n"


# ---------------------------------------------------------------------------
# Server log-path sidecar — so `server --background`/`status` name the exact log
# ---------------------------------------------------------------------------


def test_ensure_local_omnigent_server_spawn_records_and_returns_log_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A spawned server returns its captured-log path and records it for status.

    ``omnigent server --background`` used to be a black box — it printed only the
    URL. The spawn now threads the captured stdout/stderr log file out via
    ``LocalServerStartup.log_path`` AND into the log-path sidecar, so both
    the spawning call and a later ``server status`` can name the exact file.
    """
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda: None)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=8000: 8765)
    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    log_ref = tmp_path / "local_server.logpath"
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_LOG_REF_PATH", log_ref)
    # Point the persistent data dir at tmp so logs/server lands under tmp.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))

    class _Proc:
        pid = 9001

        def __init__(self, *_args: object, **_kwargs: object) -> None: ...

        def poll(self) -> None:
            return None

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)
    monkeypatch.setattr(
        local_server,
        "_wait_for_local_omnigent_server",
        lambda base_url, proc, log_path, timeout=45.0: None,
    )
    # Ownership probe confirms our own child holds the port (no contention).
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 9001)

    result = local_server.ensure_local_omnigent_server()

    assert result.spawned is True
    assert result.log_path is not None
    # The captured log lives under the per-user server log dir as a .log file.
    assert result.log_path.parent == tmp_path / ".omnigent" / "logs" / "server"
    assert result.log_path.suffix == ".log"
    assert result.log_path.name.startswith("server-")
    # Recorded in the sidecar so a later status/reuse names the same file.
    assert log_ref.read_text().strip() == str(result.log_path)

    # `server status` (health stub) surfaces the exact recorded log path —
    # not just the directory — proving the read path works end to end.
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8765"
    )
    info = local_server.local_server_status()
    assert info.running is True
    assert info.log_path == result.log_path


def test_ensure_local_omnigent_server_reuse_reads_log_path_sidecar(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Reusing a healthy server reports its log file from the sidecar.

    The reuse path never sees the original spawn's ``log_path`` variable, so
    it must read the recorded path back from the sidecar — otherwise a
    ``server --background`` that reuses an existing background server could not name
    its log. Popen must not fire (the stub fails the test if it does).
    """
    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8123"
    )
    sig_file = tmp_path / "local_server.sig"
    sig_file.write_text(local_server.server_config_signature() + "\n")
    log_ref = tmp_path / "local_server.logpath"
    recorded = tmp_path / ".omnigent" / "logs" / "server" / "server-cd34.log"
    log_ref.write_text(str(recorded) + "\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_LOG_REF_PATH", log_ref)

    def _must_not_popen(*_args: object, **_kwargs: object) -> Any:
        raise AssertionError("spawned despite a healthy reusable server")

    monkeypatch.setattr(local_server.subprocess, "Popen", _must_not_popen)

    result = local_server.ensure_local_omnigent_server()

    assert result.spawned is False
    assert result.log_path == recorded


def test_register_local_server_clears_stale_log_ref(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A foreground server clears any stale background log-path sidecar.

    A foreground ``omnigent server`` streams logs to its own terminal, not a
    file. If a prior background server left a log-ref sidecar behind, a later
    ``server status`` for the foreground one must NOT report that defunct
    file — register clears it so the log path resolves to ``None``.
    """
    pid_file = tmp_path / "local_server.pid"
    sig_file = tmp_path / "local_server.sig"
    log_ref = tmp_path / "local_server.logpath"
    log_ref.write_text(str(tmp_path / "stale-background.log") + "\n")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", pid_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", sig_file)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_LOG_REF_PATH", log_ref)

    local_server.register_local_server(8000)
    assert not log_ref.exists()

    monkeypatch.setattr(
        local_server, "local_server_url_if_healthy", lambda: "http://127.0.0.1:8000"
    )
    info = local_server.local_server_status()
    assert info.log_path is None


# ---------------------------------------------------------------------------
# stop_untracked_local_server — the off-switch's orphan sweep
# ---------------------------------------------------------------------------


class _FakeHealthResp:
    """Minimal stand-in for an httpx response from ``GET /health``."""

    def __init__(self, status_code: int, body: object) -> None:
        self.status_code = status_code
        self._body = body

    def json(self) -> object:
        """Return the canned decoded body."""
        return self._body


def _fake_subprocess(stdout: str | None = None, raises: BaseException | None = None) -> Any:
    """Build a stand-in for the ``subprocess`` module exposing ``run``.

    Replaces ``local_server.subprocess`` (the module's name binding) rather
    than mutating the real ``subprocess.run``, so nothing leaks across tests.

    :param stdout: ``run().stdout`` to return (the lsof ``-t`` PID lines).
    :param raises: If set, ``run`` raises this instead (e.g. lsof missing).
    """

    class _Completed:
        def __init__(self) -> None:
            self.stdout = stdout

    class _Sub:
        SubprocessError = Exception

        @staticmethod
        def run(*_args: object, **_kwargs: object) -> Any:
            if raises is not None:
                raise raises
            return _Completed()

    return _Sub


def test_stop_untracked_local_server_kills_orphan_on_default_port(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live Omnigent server on :8000 with no pidfile entry is found and stopped.

    This is the reported bug: the pidfile was lost while the server lived, so
    ``stop_local_omnigent_server`` (pidfile-scoped) couldn't see it. The sweep must
    confirm it's our server via ``/health``, resolve its PID via lsof, and
    terminate it — returning the PID so the off-switch can report it.
    """

    def _healthy(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _FakeHealthResp:
        assert trust_env is False
        return _FakeHealthResp(200, {"status": "ok"})

    monkeypatch.setattr("httpx.get", _healthy)
    monkeypatch.setattr(local_server, "subprocess", _fake_subprocess(stdout="93359\n93360\n"))
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(local_server, "_process_uses_local_data_dir", lambda pid: True)
    terminated: list[int] = []
    monkeypatch.setattr(local_server, "_terminate_pid", lambda pid: terminated.append(pid) or True)

    result = local_server.stop_untracked_local_server(port=8000)

    # The first lsof PID is the listener; it must actually be terminated.
    assert result == 93359
    assert terminated == [93359]


def test_stop_untracked_local_server_none_when_the_orphan_outlives_sigkill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An orphan that will not die is not reported as stopped."""
    monkeypatch.setattr(local_server, "_local_server_health_ok", lambda url: True)
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 93359)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(local_server, "_process_uses_local_data_dir", lambda pid: True)
    monkeypatch.setattr(local_server, "_terminate_pid", lambda pid: False)

    assert local_server.stop_untracked_local_server() is None


def test_stop_untracked_local_server_preserves_other_runtime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(local_server, "_local_server_health_ok", lambda url: True)
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 93359)
    monkeypatch.setattr(local_server, "_pid_alive", lambda pid: True)
    monkeypatch.setattr(local_server, "_process_uses_local_data_dir", lambda pid: False)
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)
    assert local_server.stop_untracked_local_server(port=8000) is None


@pytest.mark.parametrize(
    "home_name,data_dir,expected",
    [
        ("owner", None, True),
        ("other", None, False),
        ("other", "{root}/owner/.omnigent", True),
        ("owner", "{root}/other/.omnigent", False),
        ("owner", ".omnigent", True),
        ("owner", ".", False),
        ("owner", "~", False),
        ("owner", "~/.omnigent", True),
        ("owner", "~///.omnigent", True),
        ("other", "~//{root}/owner/.omnigent", False),
        (None, "{root}/owner/.omnigent", True),
        (None, "~/.omnigent", False),
        (None, None, False),
    ],
)
def test_process_runtime_ownership_uses_its_environment_and_working_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    home_name: str | None,
    data_dir: str | None,
    expected: bool,
) -> None:
    owner_home = tmp_path / "owner"
    monkeypatch.setattr(local_server, "_local_data_dir", lambda: owner_home / ".omnigent")
    environment = {"USERPROFILE": str(owner_home)} if os.name == "posix" else {}
    if home_name is not None:
        environment["HOME"] = str(tmp_path / home_name)
    if data_dir is not None:
        environment["OMNIGENT_DATA_DIR"] = data_dir.format(root=tmp_path)
    with patch.object(local_server.psutil, "Process") as process:
        process.return_value.environ.return_value = environment
        process.return_value.cwd.return_value = str(owner_home)
        assert local_server._process_uses_local_data_dir(93359) is expected


@pytest.mark.parametrize("error_name", ["AccessDenied", "NoSuchProcess"])
def test_process_runtime_ownership_refuses_uninspectable_process(
    error_name: str,
) -> None:
    with patch.object(local_server.psutil, "Process") as process:
        process.return_value.environ.side_effect = getattr(local_server.psutil, error_name)(93359)
        assert local_server._process_uses_local_data_dir(93359) is False


def test_stop_untracked_local_server_noop_when_nothing_listening(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No ``/health`` responder → nothing killed, and lsof is never consulted.

    Guards against the off-switch killing whatever happens to hold the port:
    if there's no Omnigent server answering, we must not even look up a PID.
    """
    import httpx

    def _refused(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> Any:
        assert trust_env is False
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr("httpx.get", _refused)
    monkeypatch.setattr(
        local_server,
        "subprocess",
        _fake_subprocess(raises=AssertionError("lsof consulted despite no Omnigent server")),
    )
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    assert local_server.stop_untracked_local_server(port=8000) is None


def test_stop_untracked_local_server_noop_on_non_omnigent_listener(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 200 that isn't ``{"status": "ok"}`` is some other app — never killed."""

    def _foreign(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _FakeHealthResp:
        assert trust_env is False
        return _FakeHealthResp(200, {"hello": "world"})

    monkeypatch.setattr("httpx.get", _foreign)
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    assert local_server.stop_untracked_local_server(port=8000) is None


def test_stop_untracked_local_server_noop_when_lsof_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A live Omnigent server but no resolvable PID (lsof missing) → degrade, no kill.

    Without a PID we can't terminate, so the sweep returns ``None`` rather
    than crashing — the off-switch then leaves a manual hint to the user.
    """

    def _healthy(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _FakeHealthResp:
        assert trust_env is False
        return _FakeHealthResp(200, {"status": "ok"})

    monkeypatch.setattr("httpx.get", _healthy)
    monkeypatch.setattr(
        local_server, "subprocess", _fake_subprocess(raises=FileNotFoundError("lsof"))
    )
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    assert local_server.stop_untracked_local_server(port=8000) is None


def _raise_if_called(pid: int) -> None:
    """A ``_terminate_pid`` stub that fails the test if a kill is attempted."""
    raise AssertionError(f"_terminate_pid({pid}) called when nothing should be stopped")


def _patch_spawn_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point the pidfile/sig/log-ref/home at *tmp_path* for a spawn test.

    Shared setup for the port-ownership tests below; mirrors the
    per-file patching the earlier ensure_* tests do inline.

    :param monkeypatch: The test's monkeypatch fixture.
    :param tmp_path: The test's tmp dir standing in for ``$HOME``.
    """
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda: None)
    # Keep the parent from binding real loopback ports: with the listener handoff
    # on, the spawn binds the port it was given, so the fake ports these tests
    # assert on (6767, 9111) would be replaced by whatever the OS hands out.
    monkeypatch.setattr(local_server, "listen_fd_handoff_enabled", lambda: False)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "local_server.sig")
    monkeypatch.setattr(
        local_server, "_LOCAL_SERVER_LOG_REF_PATH", tmp_path / "local_server.logpath"
    )
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr(
        local_server,
        "_wait_for_local_omnigent_server",
        lambda base_url, proc, log_path, timeout=45.0: None,
    )


def _proc_cls_with_pids(pids: list[int], polls: list[int | None] | None = None) -> type:
    """Build a fake ``Popen`` class assigning the given pids in spawn order.

    :param pids: Pids for successive spawns, e.g. ``[9001, 9002]``.
    :param polls: Per-spawn ``poll()`` results, e.g. ``[1, None]`` for an
        exited first child and a live second. Defaults to every child
        reporting exited (returncode 1), matching the bind-race loser's
        natural EADDRINUSE death that ``_await_doomed_child_exit`` waits
        for without sleeping.
    :returns: A class usable as a ``subprocess.Popen`` monkeypatch target.
    """
    pid_iter = iter(pids)
    poll_iter = iter(polls if polls is not None else [1] * len(pids))

    class _Proc:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            self.pid = next(pid_iter)
            self._poll = next(poll_iter)

        def poll(self) -> int | None:
            return self._poll

    return _Proc


def test_ensure_respawns_on_free_port_when_foreign_server_owns_preferred_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A foreign listener on the preferred port forces a free-port respawn.

    The stable-port preference lets two concurrent spawners (another HOME,
    a parallel test worker) race the same port: the loser's child dies
    EADDRINUSE while the winner's server answers the loser's /health
    probe. Adopting that foreign server means running against the wrong
    owner's DB and crashing when the owner stops it (the e2e
    session_id_pins flake). The spawn must instead let its doomed child
    exit naturally and respawn on an OS-assigned free port.
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    monkeypatch.setattr(local_server, "_find_free_local_port", lambda: 9111)
    monkeypatch.setattr(local_server.subprocess, "Popen", _proc_cls_with_pids([9001, 9002]))
    # Preferred port is owned by a foreign pid; the respawn port is ours.
    monkeypatch.setattr(
        local_server, "_pid_listening_on_port", lambda port: {6767: 4242, 9111: 9002}[port]
    )
    # The doomed child reports exited (default poll result), so the
    # terminate backstop must NOT fire: a SIGTERM mid-migration is exactly
    # the half-migrated-DB bug this flow exists to avoid.
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    result = local_server.ensure_local_omnigent_server()

    # The returned URL is the respawn's free port, NOT the contended one —
    # the preferred-port spawn was never adopted.
    assert result.url == "http://127.0.0.1:9111"
    assert result.spawned is True
    # The pidfile records the respawn, so later reuse finds the real server.
    assert (tmp_path / "local_server.pid").read_text() == "9002\n9111\n"


def test_ensure_retries_when_child_dies_and_foreign_owner_holds_port(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A child that dies during startup retries when a foreign owner holds the port.

    The bind-race loser can die fast enough that the readiness wait raises
    (child exited) before /health is ever answered. That startup failure
    is retryable when, and only when, a foreign listener owns the port —
    the failure was the race, not the server.
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    monkeypatch.setattr(local_server, "_find_free_local_port", lambda: 9111)
    monkeypatch.setattr(local_server.subprocess, "Popen", _proc_cls_with_pids([9001, 9002]))
    monkeypatch.setattr(
        local_server, "_pid_listening_on_port", lambda port: {6767: 4242, 9111: 9002}[port]
    )
    # The doomed child already exited (that's why the wait raised); the
    # terminate backstop must not fire on an already-dead child.
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    waits: list[str] = []

    def _wait(base_url: str, proc: object, log_path: object, timeout: float = 45.0) -> None:
        """First (contended) wait raises like a died-at-startup child."""
        waits.append(base_url)
        if "6767" in base_url:
            raise click.ClickException("Background local server failed to start")

    monkeypatch.setattr(local_server, "_wait_for_local_omnigent_server", _wait)

    result = local_server.ensure_local_omnigent_server()

    assert result.url == "http://127.0.0.1:9111"
    # Both spawns were awaited: the contended one (raised), then the retry.
    assert waits == ["http://127.0.0.1:6767", "http://127.0.0.1:9111"]


def test_ensure_startup_failure_without_contention_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A genuine startup failure (no foreign owner) still fails loud.

    The retry is reserved for port contention. When the child dies and
    nothing foreign owns the port (a real boot failure: bad spec, import
    error), the original error must propagate after ONE spawn — retrying
    would just fail again and hide the error for another timeout.
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    spawn_count: list[int] = []
    proc_cls = _proc_cls_with_pids([9001])

    class _CountingProc(proc_cls):  # type: ignore[valid-type,misc]
        def __init__(self, *args: object, **kwargs: object) -> None:
            spawn_count.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(local_server.subprocess, "Popen", _CountingProc)
    # Nothing is listening on the port (the child died without binding).
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: None)
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    def _wait(base_url: str, proc: object, log_path: object, timeout: float = 45.0) -> None:
        """Simulate the child dying before ever answering /health."""
        raise click.ClickException("Background local server failed to start")

    monkeypatch.setattr(local_server, "_wait_for_local_omnigent_server", _wait)

    with pytest.raises(click.ClickException) as excinfo:
        local_server.ensure_local_omnigent_server()

    assert "failed to start" in str(excinfo.value)
    # Exactly one spawn: a non-contention failure must not retry.
    assert spawn_count == [1]


def test_ensure_fails_loud_when_port_contention_persists(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Contention surviving the free-port respawn is an error, not a loop.

    A foreign owner on an OS-assigned free port means lsof is lying or
    something is racing us pathologically; respawning forever would hang
    the CLI. One retry, then fail loud naming the squatter pid.
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    monkeypatch.setattr(local_server, "_find_free_local_port", lambda: 9111)
    monkeypatch.setattr(local_server.subprocess, "Popen", _proc_cls_with_pids([9001, 9002]))
    # A foreign pid owns BOTH the preferred and the respawn port. Both
    # children report exited (default poll result), so no backstop kill.
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 4242)
    monkeypatch.setattr(local_server, "_terminate_pid", _raise_if_called)

    with pytest.raises(click.ClickException) as excinfo:
        local_server.ensure_local_omnigent_server()

    assert "contention persists" in str(excinfo.value)
    assert "4242" in str(excinfo.value)


def test_ensure_backstop_terminates_doomed_child_that_never_exits(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A doomed child that never exits is terminated after the grace period.

    The natural-exit wait exists to avoid SIGTERM mid-migration, but a
    wedged child (hung import, blocked I/O) must not stall the respawn
    forever: after the grace the terminate backstop fires and the respawn
    proceeds.
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    monkeypatch.setattr(local_server, "_find_free_local_port", lambda: 9111)
    # First child never exits (poll None); the respawn reports exited but
    # owns its port so its poll is irrelevant.
    monkeypatch.setattr(
        local_server.subprocess, "Popen", _proc_cls_with_pids([9001, 9002], polls=[None, 1])
    )
    monkeypatch.setattr(
        local_server, "_pid_listening_on_port", lambda port: {6767: 4242, 9111: 9002}[port]
    )
    # Zero grace so the backstop fires immediately instead of waiting 45s.
    monkeypatch.setattr(local_server, "_DOOMED_CHILD_EXIT_GRACE_S", 0.0)
    terminated: list[int] = []
    monkeypatch.setattr(local_server, "_terminate_pid", terminated.append)

    result = local_server.ensure_local_omnigent_server()

    assert result.url == "http://127.0.0.1:9111"
    # Exactly the wedged first child was backstop-killed; the respawn
    # survived. [] would mean the wedged child leaked past the respawn.
    assert terminated == [9001]


def test_ensure_does_not_advertise_pidfile_before_ownership_confirmed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The pidfile is written only AFTER health + ownership are confirmed.

    Discoverers poll ``local_server_url_if_healthy`` concurrently (the
    CLI's daemon-wait loop, every 0.2s). A record written at spawn time
    advertises a port the spawn may abandon: during the contended-port
    window a foreign server answers /health for the recorded port, the
    CLI adopts that URL, and crashes when the foreign owner stops it
    (the residual e2e session_id_pins failure after the adoption fix).
    """
    _patch_spawn_env(monkeypatch, tmp_path)
    pid_file = tmp_path / "local_server.pid"
    monkeypatch.setattr(local_server, "pick_local_port", lambda preferred=6767: 6767)
    monkeypatch.setattr(local_server.subprocess, "Popen", _proc_cls_with_pids([9001]))
    monkeypatch.setattr(local_server, "_pid_listening_on_port", lambda port: 9001)

    def _wait(base_url: str, proc: object, log_path: object, timeout: float = 45.0) -> None:
        """Stand-in for the readiness window: the record must not exist yet."""
        assert not pid_file.exists(), (
            "pidfile was written before ownership confirmation; a concurrent "
            "discoverer could adopt a contended port the spawn later abandons"
        )

    monkeypatch.setattr(local_server, "_wait_for_local_omnigent_server", _wait)

    result = local_server.ensure_local_omnigent_server()

    assert result.url == "http://127.0.0.1:6767"
    # Once confirmed, the record IS advertised for reuse/discovery.
    assert pid_file.read_text() == "9001\n6767\n"


def test_wait_adopts_a_slow_boot_while_the_process_is_alive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A server that outlives the ready timeout but is still booting is adopted.

    A first boot (cold imports + DB migrations) has taken ~40s in the
    wild — past the ready timeout. While the child process is alive the
    wait must extend to the boot ceiling instead of failing a server
    that is seconds from healthy (and then leaking it).
    """

    class _Proc:
        pid = 4321

        @staticmethod
        def poll() -> None:
            return None

    class _Resp:
        status_code = 200

    calls = {"n": 0}

    def _fake_get(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> _Resp:
        del url, timeout, trust_env
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("not ready yet")
        return _Resp()

    monkeypatch.setattr("httpx.get", _fake_get)

    local_server._wait_for_local_omnigent_server(
        "http://127.0.0.1:8123",
        _Proc(),
        tmp_path / "server.log",
        timeout=0.05,
        boot_ceiling=30.0,
    )

    assert calls["n"] == 3


def test_wait_stops_the_spawned_server_when_the_boot_ceiling_expires(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Exhausting the wait stops our own child before raising.

    Raising while the spawned server keeps running leaves a healthy but
    untracked orphan (the failure path clears the pidfile record) — the
    exact leak behind background servers accumulating on a dev box.
    """

    class _Proc:
        pid = 4321

        def __init__(self) -> None:
            self.terminated = False
            self.killed = False
            self._exited = False

        def poll(self) -> int | None:
            return 0 if self._exited else None

        def terminate(self) -> None:
            self.terminated = True
            self._exited = True

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

    def _fake_get(url: str, *, timeout: float, trust_env: bool, **_kwargs: Any) -> None:
        del url, timeout, trust_env
        raise httpx.ConnectError("never ready")

    monkeypatch.setattr("httpx.get", _fake_get)
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "local_server.sig")
    proc = _Proc()

    with pytest.raises(click.ClickException):
        local_server._wait_for_local_omnigent_server(
            "http://127.0.0.1:8123",
            proc,
            tmp_path / "server.log",
            timeout=0.05,
            boot_ceiling=0.3,
        )

    assert proc.terminated is True
    assert proc.killed is False


def test_wait_fails_fast_without_stopping_a_child_that_already_died(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A dead child fails immediately; there is nothing left to stop."""

    class _Proc:
        pid = 4321
        terminated = False

        @staticmethod
        def poll() -> int:
            return 1

        def terminate(self) -> None:
            type(self).terminated = True

    monkeypatch.setattr(local_server, "_LOCAL_SERVER_PID_PATH", tmp_path / "local_server.pid")
    monkeypatch.setattr(local_server, "_LOCAL_SERVER_SIG_PATH", tmp_path / "local_server.sig")
    proc = _Proc()

    with pytest.raises(click.ClickException):
        local_server._wait_for_local_omnigent_server(
            "http://127.0.0.1:8123",
            proc,
            tmp_path / "server.log",
            timeout=5.0,
            boot_ceiling=5.0,
        )

    assert proc.terminated is False


def test_log_tail_redacts_credentials_and_strips_control_sequences(tmp_path: Path) -> None:
    """
    Regression for the credential-exposure review finding: migration errors
    deliberately embed the full db_uri (``user:password@host``) for a
    copy-pasteable command, and that traceback lands in the server log. The
    surfaced tail must redact URL userinfo — terminal output routinely gets
    pasted into bug reports. ANSI/control sequences from captured subprocess
    output must be stripped so the log cannot inject terminal control.
    """
    log = tmp_path / "server-20260101-000000-000000.log"
    log.write_text(
        "RuntimeError: ... Take a backup of your database, then run\n"
        "    omnigent debug db-upgrade 'postgresql+psycopg://user:secret@host/db'\n"
        "\x1b[31mred alert\x1b[0m and a bell \x07 plus \x1b]0;title\x1b\\\n"
    )

    tail = local_server._read_log_tail(log)

    assert "secret" not in tail  # the password never reaches the terminal
    assert "[REDACTED]@host/db" in tail  # host part stays readable
    assert "\x1b" not in tail and "\x07" not in tail  # no terminal control
    assert "red alert" in tail  # visible text survives


def test_failure_record_roundtrip_requires_matching_pid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    The failure record must be surfaced only for the daemon attempt the CLI
    was waiting on: the recorded writer PID has to match. Freshness alone is
    not correlation — a record from another attempt (or a concurrent
    foreground server) must be dropped. Consumed on read either way, so a
    later unrelated failure can never resurface it.
    """
    import os

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    log_dir = tmp_path / "logs" / "server"
    log_dir.mkdir(parents=True)
    failed = log_dir / "server-20260101-000000-000000.log"
    failed.write_text("ModuleNotFoundError: No module named 'psycopg'\n")

    local_server._record_server_startup_failure(failed)

    # Matching PID (the recorder is this process): exact log surfaces.
    result = local_server.consume_failed_server_log_tail(os.getpid())
    assert result is not None
    path, tail = result
    assert path == failed
    assert "No module named 'psycopg'" in tail
    # Consumed: a second read finds nothing.
    assert local_server.consume_failed_server_log_tail(os.getpid()) is None

    # Mismatched PID: record is dropped (and still consumed), never shown.
    local_server._record_server_startup_failure(failed)
    assert local_server.consume_failed_server_log_tail(os.getpid() + 1) is None
    assert local_server.consume_failed_server_log_tail(os.getpid()) is None


def test_failure_record_ignores_stale_unknown_and_garbage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    A stale record (old log mtime), an unknown daemon PID, or a degenerate
    sidecar must yield ``None`` — better no tail than a misleading one, and
    never an exception.
    """
    import os
    import time

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    log_dir = tmp_path / "logs" / "server"
    log_dir.mkdir(parents=True)
    log = log_dir / "server-20260101-000000-000000.log"
    log.write_text("old failure\n")
    ancient = time.time() - 24 * 3600
    os.utime(log, (ancient, ancient))

    record_path = tmp_path / "local_server_failed.logpath"
    pid = os.getpid()
    # Stale: the referenced log was last written far outside the window.
    record_path.write_text(f"{log}\n{pid}\n")
    assert local_server.consume_failed_server_log_tail(pid) is None
    # Unknown daemon PID: nothing can be attributed.
    record_path.write_text(f"{log}\n{pid}\n")
    assert local_server.consume_failed_server_log_tail(None) is None
    # Missing PID line (legacy/corrupt record).
    record_path.write_text(f"{log}\n")
    assert local_server.consume_failed_server_log_tail(pid) is None
    # Non-numeric PID line.
    record_path.write_text(f"{log}\nnot-a-pid\n")
    assert local_server.consume_failed_server_log_tail(pid) is None
    # Record pointing at a vanished log file.
    record_path.write_text(f"{log_dir / 'gone.log'}\n{pid}\n")
    assert local_server.consume_failed_server_log_tail(pid) is None


def test_read_log_tail_is_bounded(tmp_path: Path) -> None:
    """
    Tailing must not read the whole file: a long-lived server's log can be
    hundreds of MB. Only the trailing block is read, and the last lines
    survive intact.
    """
    log = tmp_path / "big.log"
    filler = "x" * 100
    with log.open("w") as fh:
        for i in range(5000):  # ~500 KB, well past the 64 KB tail window
            fh.write(f"{filler} {i}\n")
        fh.write("FINAL: ModuleNotFoundError: No module named 'psycopg'\n")

    tail = local_server._read_log_tail(log, max_lines=50)

    assert "FINAL: ModuleNotFoundError" in tail
    assert len(tail.splitlines()) == 50


def test_read_log_tail_never_leaks_credentials_from_a_chopped_first_line(
    tmp_path: Path,
) -> None:
    """
    The 64 KiB tail window can start mid-line, chopping the ``scheme://``
    prefix off a credential-bearing URI while leaving ``user:password@host``
    in the retained fragment — which the userinfo redaction (anchored on
    ``://``) would then miss. The partial first line must be discarded so
    the chopped fragment can never reach the terminal.
    """
    log = tmp_path / "server.log"
    password = "hunter2secret" * 6000  # one ~78 KB line, larger than the window
    with log.open("w") as fh:
        fh.write(f"connecting to postgresql+psycopg://user:{password}@host/db failed\n")
        for i in range(10):
            fh.write(f"context line {i}\n")
        fh.write("ModuleNotFoundError: No module named 'psycopg'\n")

    tail = local_server._read_log_tail(log, max_lines=50)

    assert "hunter2secret" not in tail  # the chopped fragment never surfaces
    assert "ModuleNotFoundError" in tail  # complete trailing lines survive
    assert "context line 9" in tail


def test_read_log_tail_suppresses_single_oversized_line(tmp_path: Path) -> None:
    """
    A log that is one line larger than the tail window has no complete line
    inside the window; surfacing the fragment could leak a chopped
    credential, so the tail is suppressed with a placeholder instead.
    """
    log = tmp_path / "server.log"
    log.write_text("postgresql+psycopg://user:" + "s3cr3tvalue" * 7000 + "@host/db\n")

    tail = local_server._read_log_tail(log)

    assert "s3cr3tvalue" not in tail
    assert tail == "(log tail suppressed: last line exceeds the tail read window)"


def test_spawn_normalizes_paas_postgres_uri(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    ``OMNIGENT_DATABASE_URI=postgres://…`` (PaaS style) is not a SQLAlchemy
    dialect and bare ``postgresql://`` selects the psycopg2 driver no extra
    ships. The spawn path must canonicalize both to ``postgresql+psycopg://``
    — the same normalization the Docker entrypoint applies.
    """
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATABASE_URI", "postgres://user:pw@127.0.0.1:5432/db")

    captured_args: list[str] = []

    class _Proc:
        pid = 4242

        def __init__(self, args: list[str], **_kwargs: Any) -> None:
            captured_args.extend(args)

    monkeypatch.setattr(local_server.subprocess, "Popen", _Proc)

    local_server._spawn_local_server(6767, "")

    uri = captured_args[captured_args.index("--database-uri") + 1]
    assert uri == "postgresql+psycopg://user:pw@127.0.0.1:5432/db"


def test_local_server_base_path_applies_only_to_the_local_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The configured prefix is returned for the local managed server (loopback
    on the recorded pidfile port), and never for a remote --server or a
    different port, even when this machine's sidecar/env names a base path.

    Probe-free: matches against the recorded pidfile, not a /health probe."""
    monkeypatch.setattr(local_server, "_read_local_server_pid_file", lambda: (4242, 6767))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy/6767")

    # Local managed server URL -> carries the prefix (trailing slash tolerated).
    assert local_server.local_server_base_path("http://127.0.0.1:6767") == "/proxy/6767"
    assert local_server.local_server_base_path("http://127.0.0.1:6767/") == "/proxy/6767"
    assert local_server.local_server_base_path("http://localhost:6767") == "/proxy/6767"
    # A remote --server is a different host -> never inherits the local prefix.
    assert local_server.local_server_base_path("https://remote.example.com") == ""
    # A different loopback port is a different server -> no prefix.
    assert local_server.local_server_base_path("http://127.0.0.1:9999") == ""


def test_local_server_base_path_empty_for_root_local_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local server with no configured base path yields "" (root, unchanged)."""
    monkeypatch.setattr(local_server, "_read_local_server_pid_file", lambda: (4242, 6767))
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "")
    assert local_server.local_server_base_path("http://127.0.0.1:6767") == ""


def test_local_server_base_path_empty_when_no_local_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no local server pidfile, there is nothing to prefix."""
    monkeypatch.setattr(local_server, "_read_local_server_pid_file", lambda: None)
    monkeypatch.setenv("OMNIGENT_WEB_BASE_PATH", "/proxy/6767")
    assert local_server.local_server_base_path("http://127.0.0.1:6767") == ""


def test_runtime_module_subprocesses_use_safe_import_paths() -> None:
    """Keep every runtime Python module launch from adding its inherited cwd."""
    import ast

    import omnigent_client

    violations = []
    launches = 0
    for package in (omnigent, omnigent_client):
        root = Path(package.__file__).parent
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, (ast.List, ast.Tuple)):
                    args = node.elts
                elif isinstance(node, ast.Call):
                    args = node.args
                else:
                    continue
                for i, arg in enumerate(args):
                    if not (
                        isinstance(arg, ast.Attribute)
                        and arg.attr == "executable"
                        and isinstance(arg.value, ast.Name)
                        and arg.value.id == "sys"
                    ):
                        continue
                    options = []
                    for option in args[i + 1 :]:
                        if not isinstance(option, ast.Constant) or not isinstance(
                            option.value, str
                        ):
                            break
                        if option.value == "-m":
                            launches += 1
                            if not {"-P", "-I"}.intersection(options):
                                violations.append(f"{path.relative_to(root)}:{arg.lineno}")
                            break
                        options.append(option.value)
    assert launches > 0
    assert violations == []
