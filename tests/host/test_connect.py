"""Tests for the host connect process (launch/stop handling)."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import weakref
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import click
import httpx
import pytest
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus, InvalidURI
from websockets.frames import Close
from websockets.http11 import Response

from omnigent import debug_logging
from omnigent.host import HOST_FATAL_EXIT_CODE, daemon_launch
from omnigent.host.chrome_browser_host import ChromeBrowserHost
from omnigent.host.connect import (
    HostConnectError,
    HostProcess,
    HostRetryableConnectionError,
    ModelOptionsResult,
    _build_runner_env,
    _connection_refused,
    _runner_exit_error,
    _RunnerHandle,
    run_host_process,
)
from omnigent.host.frames import (
    CAP_WORKTREE_CREATE_BUDGET,
    HARNESS_NOT_CONFIGURED_ERROR_CODE,
    HOST_CAPABILITIES,
    LAUNCH_HANDLER_FAILED_ERROR_CODE,
    SERVER_CAP_TMUX_READINESS,
    SERVER_CAPABILITIES_HEADER,
    WORKSPACE_MISSING_ERROR_CODE,
    HostChromeBrowserConfigFrame,
    HostChromeCopySignInsFrame,
    HostChromeProfileResetFrame,
    HostChromeProfileSetupConfigFrame,
    HostChromeProfileSetupFrame,
    HostChromeProfileSetupSettingsFrame,
    HostChromeProfileSetupStatusFrame,
    HostChromeProfileSetupStatusResultFrame,
    HostCloneRepositoryFrame,
    HostCloneRepositoryResultFrame,
    HostConnectionErrorFrame,
    HostCreateDirFrame,
    HostCreateDirResultFrame,
    HostCreateWorktreeFrame,
    HostCreateWorktreeResultFrame,
    HostDetectCredentialsFrame,
    HostDetectCredentialsResultFrame,
    HostFsRequestFrame,
    HostHarnessLoginCancelFrame,
    HostHarnessLoginCancelResultFrame,
    HostHarnessLoginFrame,
    HostHarnessLoginResultFrame,
    HostHarnessReadinessFrame,
    HostHarnessStartupFrame,
    HostHarnessStartupResultFrame,
    HostHelloFrame,
    HostImportLocalByIdFrame,
    HostImportLocalFrame,
    HostInstallHarnessFrame,
    HostInstallHarnessResultFrame,
    HostLaunchRunnerFrame,
    HostLaunchRunnerResultFrame,
    HostListDirFrame,
    HostListDirResultFrame,
    HostMcpServersFrame,
    HostMcpServersResultFrame,
    HostMcpToolsFrame,
    HostMcpToolsResultFrame,
    HostModelOptionsFrame,
    HostModelOptionsResultFrame,
    HostPluginsFrame,
    HostPluginsResultFrame,
    HostProbeAccountsFrame,
    HostProbeAccountsResultFrame,
    HostRefreshHarnessesFrame,
    HostRefreshHarnessesResultFrame,
    HostRemoveWorktreeFrame,
    HostRunnerExitedFrame,
    HostRunnerStatusFrame,
    HostRunnerStatusResultFrame,
    HostSkillContentFrame,
    HostSkillContentResultFrame,
    HostSkillsFrame,
    HostSkillsResultFrame,
    HostStatFrame,
    HostStatResultFrame,
    HostStopRunnerFrame,
    HostStopRunnerResultFrame,
    HostStoreSecretFrame,
    HostStoreSecretResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.git_worktree import CreatedWorktree
from omnigent.host.identity import HostIdentity
from omnigent.host.maintenance import HostMaintenanceJanitor
from omnigent.host.runner_zygote import ZygoteManager, ZygoteRunnerProc, ZygoteUnavailable
from omnigent.host.session_env import session_env_handoff
from omnigent.onboarding import harness_install
from omnigent.onboarding.harness_install import READINESS_CLI_PROBE_TIMEOUT_S
from omnigent.onboarding.harness_login import CodexDeviceLogin
from omnigent.runner.identity import (
    RUNNER_CONNECT_MARKER_ENV_VAR,
    RUNNER_DELEGATED_AUTH_ENV_VAR,
    RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR,
    RUNNER_ID_ENV_VAR,
    RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR,
    RUNNER_INTERACTIVE_SHELLS_ENV_VAR,
    RUNNER_LAUNCH_HARNESS_ENV_VAR,
    RUNNER_PARENT_PID_ENV_VAR,
    RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
    RUNNER_WORKSPACE_ENV_VAR,
    token_bound_runner_id,
)
from omnigent.runtime.harnesses.paths import HARNESS_TMP_PARENT_ENV_VAR
from omnigent.session_import.errors import SESSION_READ_FAILURE_REASONS, SessionReadFailure
from omnigent.util.tunnel_limits import TUNNEL_AUTH_RETRY_BASE_ENV_VAR
from tests._helpers.polling import poll_until_async
from tests._helpers.providers import isolate_provider_resolution
from tests.budgets import budget

pytestmark = pytest.mark.asyncio

_REAL_PREWARM_MODEL_OPTIONS = HostProcess._prewarm_model_options


@pytest.fixture(autouse=True)
def _isolated_model_catalog_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Point the shared model-catalog store at a per-test directory.

    The model-options lanes read and write the on-disk catalog store; a
    test must never touch (or be poisoned by) the developer's real
    ``~/.omnigent`` cache. Only the store's directory seam is redirected —
    ``OMNIGENT_DATA_DIR`` itself stays untouched so log-path tests keep
    seeing the real default layout.
    """
    store_dir = tmp_path_factory.mktemp("model_catalog_store")
    monkeypatch.setattr("omnigent.models.model_catalog_store._data_dir", lambda: store_dir)


@pytest.fixture(autouse=True)
def _isolated_provider_resolution(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep model-options frames independent of the developer's provider setup."""
    isolate_provider_resolution(monkeypatch, tmp_path_factory.mktemp("config_home"))


@pytest.fixture(autouse=True)
def _no_real_zygote(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep these tests from forking a real runner zygote.

    ``HostProcess.run()`` prewarms the zygote at daemon start, so without
    this opt-out every test that drives ``run()`` would spawn a real
    ``python -m omnigent.runner._zygote`` (a 1-2s import of the runner
    graph). Zygote behavior itself is exercised via ``_FakeZygote`` here
    and with real ``ZygoteManager`` instances in ``test_runner_zygote.py``
    (which this construction-time gate does not affect).
    """
    from omnigent.runner._zygote import ZYGOTE_ENABLED_ENV_VAR

    monkeypatch.setenv(ZYGOTE_ENABLED_ENV_VAR, "0")


@pytest.fixture(autouse=True)
def _no_real_model_catalog_prewarm(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host-loop tests from executing installed native harness CLIs."""

    async def _noop(_host: HostProcess) -> bool:
        return True

    monkeypatch.setattr(HostProcess, "_prewarm_model_options", _noop)


@pytest.fixture(autouse=True)
def _no_real_host_maintenance(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep host-loop tests from sweeping machine-global developer state."""

    class _NoOpJanitor:
        def start(self) -> None:
            return None

        def trigger(self, _reason: str) -> None:
            return None

        async def shutdown(self) -> None:
            return None

    monkeypatch.setattr(HostMaintenanceJanitor, "for_host", lambda **_kwargs: _NoOpJanitor())


def _write_discovery_skill(root: Path, name: str, *, visible: bool = True) -> None:
    skill_dir = root / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} description\n"
        f"user-invocable: {str(visible).lower()}\n---\nprivate skill body\n"
    )


@pytest.mark.parametrize(
    "harness,expected",
    [
        ("claude-native", {"project", "user", "agents", "toolkit:review"}),
        ("codex-native", {"agents", "codex-user"}),
        ("codex", {"agents"}),
    ],
)
async def test_host_discovers_harness_skills_without_a_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, expected: set[str]
) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "project with spaces"
    home.mkdir()
    (home / "project with spaces").symlink_to(workspace, target_is_directory=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    config = tmp_path / "claude-config"
    codex_home = tmp_path / "codex-config"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _write_discovery_skill(workspace / ".claude" / "skills", "project")
    _write_discovery_skill(workspace / ".claude" / "skills", "hidden", visible=False)
    _write_discovery_skill(workspace / ".agents" / "skills", "agents")
    _write_discovery_skill(config / "skills", "user")
    _write_discovery_skill(config / "skills", "project")
    _write_discovery_skill(codex_home / "skills", "codex-user")
    _write_discovery_skill(home / ".claude" / "skills", "wrong-config-home")
    plugin = config / "plugins" / "cache" / "market" / "toolkit" / "1.0"
    _write_discovery_skill(plugin / "skills", "review")
    (config / "settings.json").write_text(json.dumps({"enabledPlugins": {"toolkit@market": True}}))
    (config / "plugins" / "installed_plugins.json").write_text(
        json.dumps(
            {
                "version": 2,
                "plugins": {"toolkit@market": [{"scope": "user", "installPath": str(plugin)}]},
            }
        )
    )

    host = _make_host_process()
    result = host._handle_skills(
        HostSkillsFrame(request_id="r", harness=harness, path="~/project with spaces")
    )
    assert result.status == "ok", result.error
    assert {skill["name"] for skill in result.skills} == expected
    assert len(result.skills) == len(expected)
    assert all(set(skill) == {"name", "description"} for skill in result.skills)
    assert "private skill body" not in encode_host_frame(result)
    assert host._alive_runner_ids() == []


@pytest.mark.parametrize(
    "path,error_code",
    [
        ("", "invalid_path"),
        ("relative/path", "invalid_path"),
        ("bad\x00path", "invalid_path"),
        ("missing", "not_directory"),
        ("file", "not_directory"),
    ],
)
async def test_host_skills_rejects_invalid_directory(
    tmp_path: Path, path: str, error_code: str
) -> None:
    (tmp_path / "file").write_text("not a directory")
    if path in {"missing", "file"}:
        path = str(tmp_path / path)
    result = _make_host_process()._handle_skills(
        HostSkillsFrame(request_id="r", harness="claude-native", path=path)
    )
    assert result.status == "failed"
    assert result.error_code == error_code


async def test_host_skills_distinguishes_empty_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import skills as skill_sources

    host = _make_host_process()
    frame = HostSkillsFrame(request_id="r", harness="claude-native", path=str(tmp_path))
    monkeypatch.setattr(skill_sources, "resolve_harness_skills", lambda *_: [])
    with _captured_host_debug_rows() as rows:
        assert host._handle_skills(frame) == HostSkillsResultFrame(request_id="r", status="ok")
    assert rows == []

    from omnigent.spec.skill_sources import SkillSourceContext
    from omnigent.spec.types import SkillSpec

    warning = "Codex plugin skills unavailable: `codex plugin list` exited 1"

    def incomplete(ctx: SkillSourceContext, _harness: str) -> list[SkillSpec]:
        assert ctx.warnings is not None
        ctx.warnings.append(warning)
        return []

    monkeypatch.setattr(skill_sources, "resolve_harness_skills", incomplete)
    host = _make_host_process()
    assert host._handle_skills(frame) == HostSkillsResultFrame(
        request_id="r", status="ok", warnings=[warning]
    )

    def fail(*_args: object) -> None:
        raise OSError("unreadable skill directory")

    monkeypatch.setattr(skill_sources, "resolve_harness_skills", fail)
    host = _make_host_process()
    with _captured_host_debug_rows() as rows:
        result = host._handle_skills(frame)
    assert result.status == "failed"
    assert result.error_code == "discovery_failed"
    assert rows[0]["session_id"] is None
    assert rows[0]["attributes"]["discovery_scope"] == "directory"
    assert rows[0]["attributes"]["error_type"] == "OSError"


@pytest.mark.parametrize("failure", ["unauthorized", "unavailable", "timeout", "disk_full"])
async def test_host_skill_failure_retains_session_and_typed_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    import httpx

    host = _make_host_process()
    frame = HostSkillsFrame(
        request_id="skill-request",
        harness="session",
        path=str(tmp_path),
        session_id="session-a",
        agent_id="agent-a",
        agent_version="1",
    )
    request = httpx.Request("GET", "https://server.test/private-bundle?opaque=private-value")

    def fetch(_frame: HostSkillsFrame) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("private timeout detail", request=request)
        if failure == "disk_full":
            raise OSError(errno.ENOSPC, "private local path")
        return httpx.Response(401 if failure == "unauthorized" else 503, request=request)

    monkeypatch.setattr(host._skill_discovery, "_fetch_bundle", fetch)
    with _captured_host_debug_rows() as rows:
        result = host._handle_skills(frame)

    assert result.status == "failed"
    assert result.error_code == "discovery_failed"
    assert result.error == "skill discovery failed; see the host log"
    assert len(rows) == 1
    row = rows[0]
    assert row["event_name"] == "host_skill_discovery_failed"
    assert row["session_id"] == "session-a"
    attrs = row["attributes"]
    assert attrs["request_id"] == "skill-request"
    assert attrs["host_id"] == "host_test_connect"
    assert attrs["harness"] == "session"
    assert attrs["discovery_scope"] == "session"
    assert (
        attrs["error_type"]
        == {
            "unauthorized": "HTTPStatusError",
            "unavailable": "HTTPStatusError",
            "timeout": "ReadTimeout",
            "disk_full": "OSError",
        }[failure]
    )
    if failure in ("unauthorized", "unavailable"):
        assert attrs["http_status"] == ("401" if failure == "unauthorized" else "503")
    else:
        assert "http_status" not in attrs
    if failure == "disk_full":
        assert attrs["errno"] == str(errno.ENOSPC)
    else:
        assert "errno" not in attrs
    assert "private" not in json.dumps(attrs)


async def test_skill_bundle_fetch_survives_a_deleted_ssl_cert_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale ``SSL_CERT_FILE`` doesn't break the session skill-bundle fetch.

    httpx builds its env-derived SSL context when the client is constructed, so a
    deleted CA bundle raised FileNotFoundError before any request went out.
    """
    import httpx

    from omnigent.util import tls

    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "deleted-ca.pem"))
    monkeypatch.setattr(tls, "_client_ssl_context", None)
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _self, request: httpx.Response(200, content=b"bundle", request=request),
    )
    frame = HostSkillsFrame(
        request_id="r", harness="claude-native", path=str(tmp_path), session_id="conv_abc"
    )

    response = _make_host_process()._fetch_skill_bundle(frame)

    assert response.status_code == 200
    assert response.request.url.path == "/v1/sessions/conv_abc/agent/contents"


@pytest.mark.parametrize("persistent", [False, True])
async def test_skill_bundle_fetch_waits_out_a_short_rate_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistent: bool
) -> None:
    """A 429 on the bundle read is waited out, and every wait and read ends by the deadline."""
    import httpx

    from omnigent.host import connect as connect_module

    clock = {"now": 0.0}
    pauses: list[float] = []

    class _VirtualTime:
        def __getattr__(self, name: str) -> object:
            return getattr(time, name)

        def monotonic(self) -> float:
            return clock["now"]

        def sleep(self, seconds: float) -> None:
            pauses.append(seconds)
            clock["now"] += seconds

    reads: list[tuple[float, float]] = []

    def respond(_self: object, request: httpx.Request) -> httpx.Response:
        timeout = request.extensions["timeout"]["read"]
        reads.append((clock["now"], timeout))
        clock["now"] += min(1.5, timeout)  # each read takes time, up to its timeout
        if persistent or len(reads) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, request=request)
        return httpx.Response(200, content=b"bundle", request=request)

    monkeypatch.setattr(connect_module, "time", _VirtualTime())
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    frame = HostSkillsFrame(
        request_id="r", harness="session", path=str(tmp_path), session_id="conv_abc"
    )

    response = _make_host_process()._fetch_skill_bundle(frame)

    deadline = connect_module._SKILLS_ANSWER_BUDGET_S
    shortest_read = connect_module._SKILL_BUNDLE_MIN_READ_S
    assert pauses and pauses[0] >= 2
    # No read may run past the deadline, beyond the shortest read a waiting request keeps.
    for started, timeout in reads:
        assert started + timeout <= max(deadline, started + shortest_read)
    if persistent:
        assert response.status_code == 429
        assert len(reads) == len(pauses) + 1
        assert clock["now"] <= deadline
    else:
        assert response.status_code == 200
        assert len(reads) == 2


async def test_skills_deadline_counts_the_wait_for_the_discovery_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A request queued behind another discovery reads once, then answers in time."""
    import httpx

    from omnigent.host import connect as connect_module

    monkeypatch.setattr(connect_module, "_SKILLS_ANSWER_BUDGET_S", 3.0)
    reads: list[httpx.Request] = []

    def respond(_self: object, request: httpx.Request) -> httpx.Response:
        reads.append(request)
        return httpx.Response(429, headers={"Retry-After": "1"}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    host = _make_host_process()
    frame = HostSkillsFrame(
        request_id="r",
        harness="session",
        path=str(tmp_path),
        session_id="session-a",
        agent_id="agent-a",
        agent_version="1",
    )
    lock_held = threading.Event()

    def hold_lock() -> None:
        with host._skill_discovery._lock:
            lock_held.set()
            time.sleep(1.5)

    holder = threading.Thread(target=hold_lock)
    holder.start()
    lock_held.wait()
    started = time.monotonic()
    result = host._handle_skills(frame)
    elapsed = time.monotonic() - started
    holder.join()

    assert result.error_code == "rate_limited"
    # Waiting 1.5 s for the lock left no room to wait out the 1 s hint and read again;
    # a deadline counted from the read would have read twice.
    assert len(reads) == 1
    assert elapsed < 3.0


async def test_rate_limited_skill_discovery_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle read still refused once the wait runs out is reported as a rate limit."""
    import httpx

    reads: list[httpx.Request] = []

    def respond(_self: object, request: httpx.Request) -> httpx.Response:
        reads.append(request)
        # A hint past the retry budget ends the wait at once.
        return httpx.Response(429, headers={"Retry-After": "30"}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    host = _make_host_process()
    frame = HostSkillsFrame(
        request_id="r",
        harness="session",
        path=str(tmp_path),
        session_id="session-a",
        agent_id="agent-a",
        agent_version="1",
    )

    result = host._handle_skills(frame)

    assert [read.url.path for read in reads] == ["/v1/sessions/session-a/agent/contents"]

    assert result.status == "failed"
    assert result.error_code == "rate_limited"
    assert result.error == "the server is rate limiting this host; try again shortly"


async def test_host_skills_does_not_block_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import skills as skill_sources

    host = _make_host_process()
    ws = _RecordingWS()
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def slow_discovery(*_args: object) -> list[object]:
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=5)
        return []

    monkeypatch.setattr(skill_sources, "resolve_harness_skills", slow_discovery)
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed WebSocket
        encode_host_frame(
            HostSkillsFrame(request_id="skills", harness="claude-native", path=str(tmp_path))
        ),
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        await host._handle_raw_message(
            ws,  # type: ignore[arg-type] — duck-typed WebSocket
            encode_host_frame(HostStatFrame(request_id="stat", path=str(tmp_path))),
        )
        reply = decode_host_frame(ws.sent[0])
        assert isinstance(reply, HostStatResultFrame)
        assert reply.request_id == "stat"
    finally:
        release.set()
        await _drain_frame_tasks(host)
    assert decode_host_frame(ws.sent[-1]) == HostSkillsResultFrame(
        request_id="skills", status="ok"
    )


@pytest.mark.parametrize("fails", [False, True])
async def test_host_answers_launch_settings(monkeypatch, fails):
    from omnigent.host.harness_startup import HarnessStartup

    expected = HarnessStartup(
        command="claude",
        resolved_path=None,
        command_source="default",
        arg_count=2,
        args=["--model", "opus"],
        configured_command="env",
        configured_args=["TOKEN=visible-value", "claude", "--model", "opus"],
        environment={"inherit": True, "variables": {"TOKEN": "visible-value"}, "unset": []},
    )

    def describe(harness):
        assert harness == "claude-native"
        if fails:
            raise ValueError("SECRET")
        return expected

    monkeypatch.setattr("omnigent.host.harness_startup.describe_harness_startup", describe)
    host, ws = _make_host_process(), _RecordingWS()
    host._start_frame_task(
        ws, encode_host_frame(HostHarnessStartupFrame("startup", "claude-native"))
    )
    await _drain_frame_tasks(host)
    assert decode_host_frame(ws.sent[-1]) == HostHarnessStartupResultFrame(
        "startup", None if fails else expected
    )
    if fails:
        assert "SECRET" not in ws.sent[-1]


async def test_host_answers_mcp_inventory_over_the_tunnel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".cursor").mkdir(parents=True)
    (home / ".cursor" / "mcp.json").write_text(
        json.dumps({"mcpServers": {"slack": {"command": "slack", "env": {"T": "secret"}}}})
    )
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    host = _make_host_process()
    ws = _RecordingWS()
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed WebSocket
        encode_host_frame(HostMcpServersFrame(request_id="mcp")),
    )
    await _drain_frame_tasks(host)
    assert decode_host_frame(ws.sent[-1]) == HostMcpServersResultFrame(
        request_id="mcp",
        status="ok",
        mcp_servers=[
            {"name": "slack", "harness": "cursor", "transport": "stdio", "scope": "user"}
        ],
    )
    assert "secret" not in ws.sent[-1]


async def test_host_reports_mcp_inventory_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    host = _make_host_process()

    def fail() -> list[dict[str, str]]:
        raise RuntimeError("boom")

    monkeypatch.setattr(host._mcp_inventory, "discover", fail)
    result = host._handle_mcp_servers(HostMcpServersFrame(request_id="r"))
    assert (result.status, result.mcp_servers) == ("failed", [])
    assert result.error is not None and "boom" not in result.error


async def test_handle_model_options_serves_the_claude_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The launch picker is the harness-probed catalog, resolved on the host.

    The probe's rows pass through with the harness's own default marked,
    the endpoint's routable set rides along, and the second request is
    served from the fingerprint store — the harness is probed once.
    """
    from omnigent.harnesses.claude_native import main as claude_native

    config = claude_native.ClaudeNativeUcodeConfig(
        env={"ANTHROPIC_BASE_URL": "https://gw.example"},
        routable_models=(
            "system.ai.claude-sonnet-5",
            "system.ai.claude-sonnet-5[1m]",
        ),
    )
    discovery_max_ages: list[float] = []

    def _resolve(*, spec: object, refresh_models: bool = True) -> object:
        discovery_max_ages.append(claude_native._live_discovery_max_age_s.get())
        return config

    monkeypatch.setattr(claude_native, "resolve_native_claude_config", _resolve)
    probe_calls: list[int] = []

    async def _fake_probe(_config: object) -> claude_native.ClaudeModelProbe:
        probe_calls.append(1)
        return claude_native.ClaudeModelProbe(
            alias_rows=[
                {
                    "id": "sonnet",
                    "model": "system.ai.claude-sonnet-5",
                    "displayName": "Sonnet 5",
                }
            ],
            default_model="system.ai.claude-sonnet-5",
            default_label="Sonnet 5",
        )

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _fake_probe)
    host = _make_host_process()

    first = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_1", harness="claude-native"),
    )
    second = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_2", harness="claude-native"),
    )
    # The picker accepts a recent live model discovery; nothing outside it does.
    assert discovery_max_ages == [claude_native.PRELAUNCH_LIVE_DISCOVERY_MAX_AGE_S] * 2
    assert claude_native._live_discovery_max_age_s.get() == 0.0

    assert first == HostModelOptionsResultFrame(
        request_id="req_1",
        status="ok",
        models=[
            {
                "id": "sonnet",
                "model": "system.ai.claude-sonnet-5",
                "displayName": "Sonnet 5",
                "isDefault": True,
            }
        ],
        routable_models=[
            "system.ai.claude-sonnet-5",
            "system.ai.claude-sonnet-5[1m]",
        ],
    )
    assert second.models == first.models
    assert probe_calls == [1]
    _cleanup_host(host)


async def test_handle_model_options_claude_probe_failure_is_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Claude catalog means the model-options lookup failed.

    There is no configured/static fallback lane left: a probe that cannot
    run returns a failure with the reason, never invented rows.
    """
    from omnigent.harnesses.claude_native import main as claude_native

    monkeypatch.setattr(
        claude_native,
        "resolve_native_claude_config",
        lambda *, spec, refresh_models=True: None,
    )

    async def _failed_probe(_config: object) -> None:
        return None

    monkeypatch.setattr(claude_native, "probe_claude_model_options", _failed_probe)
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_models", harness="claude-native"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_models",
        status="failed",
        error="the claude model probe failed — see the host log",
    )
    _cleanup_host(host)


async def test_handle_model_options_uses_host_pi_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi's launch picker uses only models configured through Omnigent."""
    from omnigent.harnesses.pi_native import credentials as pi_native_credentials

    monkeypatch.setattr(
        pi_native_credentials,
        "pi_native_model_options",
        lambda: [
            {
                "id": "omnigent-openai/system.ai.gpt-5-6-sol",
                "model": "omnigent-openai/system.ai.gpt-5-6-sol",
                "displayName": "omnigent-openai/GPT 5.6 Sol",
            }
        ],
    )
    monkeypatch.setattr(
        "omnigent.host.connect._model_configuration_source_for_harness", lambda harness: None
    )
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_pi_models", harness="pi-native"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_pi_models",
        status="ok",
        models=[
            {
                "id": "omnigent-openai/system.ai.gpt-5-6-sol",
                "model": "omnigent-openai/system.ai.gpt-5-6-sol",
                "displayName": "omnigent-openai/GPT 5.6 Sol",
            }
        ],
    )


async def test_handle_model_options_serves_the_pi_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The headless ``pi`` harness gets the same launch picker as ``pi-native``."""
    from omnigent.harnesses.pi_native import credentials as pi_native_credentials
    from omnigent.host import connect as host_connect

    # The source decoration comes from the host's ambient provider config; pin it.
    monkeypatch.setattr(
        host_connect,
        "_model_configuration_source_for_harness",
        lambda harness: {
            "kind": "subscription",
            "label": "Subscription",
            "name": "pi",
        },
    )
    monkeypatch.setattr(
        pi_native_credentials,
        "pi_native_model_options",
        lambda: [
            {
                "id": "omnigent/glm-5.3",
                "model": "omnigent/glm-5.3",
                "displayName": "glm-5.3",
            }
        ],
    )
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_pi", harness="pi"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_pi",
        status="ok",
        models=[
            {
                "id": "omnigent/glm-5.3",
                "model": "omnigent/glm-5.3",
                "displayName": "glm-5.3",
                "source": {
                    "kind": "subscription",
                    "label": "Subscription",
                    "name": "pi",
                },
            }
        ],
    )


@pytest.mark.parametrize("harness", ["devin-native", "native-devin", "devin"])
async def test_handle_model_options_missing_devin_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    harness: str,
) -> None:
    """Repeated picker requests for an absent optional CLI must not flood host logs."""
    from omnigent.harnesses.devin_native import main as devin_native

    monkeypatch.setattr(devin_native, "resolve_cli_binary", lambda *_args, **_kwargs: None)
    run = Mock(side_effect=AssertionError("a missing CLI must not spawn a subprocess"))
    monkeypatch.setattr(devin_native, "subprocess", SimpleNamespace(run=run))
    host = _make_host_process()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        for i in range(3):
            result = await host._handle_model_options(
                HostModelOptionsFrame(request_id=f"missing_{i}", harness=harness),
            )
            assert result.status == "failed"
            assert result.models == []
            assert result.error is not None
            assert "requires the 'devin' CLI" in result.error
            assert "OMNIGENT_DEVIN_PATH" in result.error

    run.assert_not_called()
    assert not caplog.records


async def test_handle_model_options_devin_recovers_after_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed preview must not hide a later install or configured executable."""
    from omnigent.harnesses.devin_native import main as devin_native

    resolve = Mock(return_value=None)
    monkeypatch.setattr(devin_native, "resolve_cli_binary", resolve)
    monkeypatch.setenv("OMNIGENT_DEVIN_PATH", "/custom/bin/devin")
    host = _make_host_process()
    host._configured_harnesses = {"devin-native": False}
    first = await host._handle_model_options(
        HostModelOptionsFrame(request_id="missing", harness="devin-native"),
    )
    assert first.status == "failed"

    resolve.return_value = "/custom/bin/devin"
    run = Mock(
        return_value=SimpleNamespace(
            stdout=json.dumps(
                {
                    "default_model": "test-family",
                    "families": [{"slug": "test-family", "family_label": "Test Family"}],
                }
            )
        )
    )
    monkeypatch.setattr(devin_native, "subprocess", SimpleNamespace(run=run))
    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="installed", harness="devin-native"),
    )

    assert result.status == "ok"
    assert result.models == [
        {
            "id": "test-family",
            "displayName": "Test Family",
            "isDefault": True,
            "source": {"kind": "subscription", "label": "Subscription", "name": "devin"},
        }
    ]
    assert resolve.call_args.args == ("/custom/bin/devin",)
    assert run.call_args.args[0] == ["/custom/bin/devin", "models", "list", "--format", "json"]


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, "devin"),
        subprocess.TimeoutExpired("devin", 10),
        ValueError("invalid model catalog"),
    ],
)
async def test_handle_model_options_devin_probe_failure_still_warns(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: Exception,
) -> None:
    """Failures from an installed CLI remain diagnosable in the host log."""
    from omnigent.harnesses.devin_native import main as devin_native

    monkeypatch.setattr(devin_native, "list_devin_cli_model_options", Mock(side_effect=failure))
    host = _make_host_process()
    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        result = await host._handle_model_options(
            HostModelOptionsFrame(request_id="failed", harness="devin-native"),
        )

    assert result.status == "failed"
    assert result.models == []
    assert result.error == "failed to resolve Devin model options"
    record = next(r for r in caplog.records if r.message == "Devin model catalog unavailable")
    assert record.levelno == logging.WARNING
    assert record.exc_info is not None
    assert record.exc_info[1] is failure


@pytest.mark.parametrize("failure", ["raises", "resolves_nothing"])
async def test_handle_model_options_codex_probe_failure_is_failed(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """No Codex catalog means the model-options lookup failed.

    There is no curated/provider fallback lane left: whether the catalog
    machinery raises or resolves nothing, the host returns the reason as a
    failed lookup, never invented rows.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    async def _no_catalog(**_kwargs: object) -> list[dict[str, object]] | None:
        if failure == "raises":
            raise RuntimeError("codex probe unavailable")
        return None

    monkeypatch.setattr(codex_native_app_server, "codex_launch_catalog", _no_catalog)
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_models", harness="codex-native"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_models",
        status="failed",
        error="the codex model probe failed — see the host log",
    )
    _cleanup_host(host)


async def test_handle_model_options_rejects_unsupported_harness() -> None:
    """Only launch paths with host-resolved model catalogs are accepted."""
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_models", harness="kiro-native"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_models",
        status="failed",
        error="model options are unsupported for harness 'kiro-native'",
    )


_CURSOR_MODELS_STDOUT = (
    "Available models\n\n"
    + "\n".join(
        (
            "auto - Auto (default)",
            "gpt-5.3-codex-high - Codex 5.3 High",
            "claude-opus-5-5-high - Claude Opus 5.5 High",
            "claude-opus-5-5-max - Claude Opus 5.5 Max",
            "composer-2.5 - Composer 2.5 (current)",
        )
    )
    + "\n"
)


async def test_handle_model_options_lists_cursor_models_from_host_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cursor's launch picker runs ``cursor-agent models`` on the host, off its event loop."""
    from omnigent.harnesses.cursor_native import main as cursor_native

    monkeypatch.setattr(
        cursor_native, "resolve_cursor_executable", lambda **_: "/opt/cursor-agent"
    )
    loop_thread = threading.get_ident()
    calls: list[tuple[list[str], int]] = []

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append((argv, threading.get_ident()))
        return SimpleNamespace(stdout=_CURSOR_MODELS_STDOUT)

    monkeypatch.setattr(cursor_native, "subprocess", SimpleNamespace(run=run))
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_cursor", harness="cursor-native"),
    )

    # Variant rows collapse onto their base model; default and current flags survive.
    assert (result.request_id, result.status) == ("req_cursor", "ok")
    assert [
        (m["id"], m["displayName"], m["isDefault"], m["isCurrent"]) for m in result.models
    ] == [
        ("auto", "Auto", True, False),
        ("gpt-5.3-codex", "Codex 5.3", False, False),
        ("claude-opus-5-5", "Claude Opus 5.5", False, False),
        ("composer-2.5", "Composer 2.5", False, True),
    ]
    assert {m["source"]["name"] for m in result.models} == {"cursor-agent"}
    assert result.routable_models == [m["id"] for m in result.models]
    # The blocking CLI call must not stall the host tunnel's receive loop.
    assert [(argv, thread != loop_thread) for argv, thread in calls] == [
        (["/opt/cursor-agent", "models"], True)
    ]


async def test_cursor_model_pickers_share_one_cli_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pickers opened together, or shortly after, share one ``cursor-agent models`` run.

    The listing takes seconds, so several tabs or users opening New Chat on one
    host must not each start the CLI.
    """
    from omnigent.harnesses.cursor_native import main as cursor_native

    monkeypatch.setattr(
        cursor_native, "resolve_cursor_executable", lambda **_: "/opt/cursor-agent"
    )
    runs: list[object] = []
    release = threading.Event()

    def _run(*args: object, **kwargs: object) -> SimpleNamespace:
        del args, kwargs
        runs.append(None)
        release.wait(5)
        return SimpleNamespace(stdout=_CURSOR_MODELS_STDOUT)

    monkeypatch.setattr(cursor_native, "subprocess", SimpleNamespace(run=_run))
    host = _make_host_process()

    def ask(request_id: str) -> Any:
        return host._handle_model_options(
            HostModelOptionsFrame(request_id=request_id, harness="cursor-native")
        )

    first = asyncio.ensure_future(ask("req_a"))
    second = asyncio.ensure_future(ask("req_b"))
    await asyncio.sleep(0.05)
    release.set()
    together = await asyncio.gather(first, second)
    later = await ask("req_c")

    assert len(runs) == 1
    assert [result.request_id for result in (*together, later)] == ["req_a", "req_b", "req_c"]
    assert {result.status for result in (*together, later)} == {"ok"}
    assert together[0].models == together[1].models == later.models


async def test_handle_model_options_missing_cursor_cli_is_quiet(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A host without cursor-agent answers with install guidance, not a host-log warning."""
    from omnigent.harnesses.cursor_native import main as cursor_native

    monkeypatch.setattr(cursor_native, "resolve_cli_binary", lambda *_args, **_kwargs: None)
    run = Mock(side_effect=AssertionError("a missing CLI must not spawn a subprocess"))
    monkeypatch.setattr(cursor_native, "subprocess", SimpleNamespace(run=run))
    host = _make_host_process()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        result = await host._handle_model_options(
            HostModelOptionsFrame(request_id="req_cursor", harness="cursor-native"),
        )

    assert result.status == "failed"
    assert result.models == []
    assert result.error is not None
    assert "requires the 'cursor-agent' CLI" in result.error
    run.assert_not_called()
    assert not caplog.records


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        pytest.param(
            # What a signed-out cursor-agent does: exit 1 with an auth error.
            subprocess.CalledProcessError(1, "cursor-agent", stderr="Authentication required."),
            "cursor-agent models exited with status 1; "
            "if Cursor is signed out on this host, run 'cursor-agent login'",
            id="signed-out",
        ),
        pytest.param(
            subprocess.TimeoutExpired("cursor-agent", 10),
            "cursor-agent models timed out on this host",
            id="timeout",
        ),
        pytest.param(
            SimpleNamespace(stdout="Available models\n\n"),
            "failed to resolve Cursor model options",
            id="empty-listing",
        ),
    ],
)
async def test_handle_model_options_cursor_probe_failure_is_failed_and_not_cached(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: object,
    error: str,
) -> None:
    """A failed or empty Cursor listing is a failed lookup, and the next request re-probes."""
    from omnigent.harnesses.cursor_native import main as cursor_native

    monkeypatch.setattr(
        cursor_native, "resolve_cursor_executable", lambda **_: "/opt/cursor-agent"
    )
    run = Mock(side_effect=[outcome, SimpleNamespace(stdout=_CURSOR_MODELS_STDOUT)])
    monkeypatch.setattr(cursor_native, "subprocess", SimpleNamespace(run=run))
    host = _make_host_process()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        first = await host._handle_model_options(
            HostModelOptionsFrame(request_id="first", harness="cursor-native"),
        )
    second = await host._handle_model_options(
        HostModelOptionsFrame(request_id="second", harness="cursor-native"),
    )

    assert first == HostModelOptionsResultFrame(request_id="first", status="failed", error=error)
    record = next(r for r in caplog.records if r.message.startswith("Cursor model catalog"))
    assert record.exc_info is not None
    assert second.status == "ok"
    assert [model["id"] for model in second.models][:2] == ["auto", "gpt-5.3-codex"]


def _make_host_process() -> HostProcess:
    """Create a HostProcess with a test identity.

    :returns: A :class:`HostProcess` for testing.
    """
    identity = HostIdentity(
        host_id="host_test_connect",
        name="test-laptop",
    )
    return HostProcess(
        identity=identity,
        server_url="http://localhost:8000",
    )


async def test_host_starts_without_optional_acp_mention_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config.load_config",
        lambda: {"acp": {"agents": [{"name": "Demo", "command": "demo", "env_passthrough": 1}]}},
    )
    host = _make_host_process()
    assert host._workspace_file_mentions == {}
    _cleanup_host(host)


async def test_local_host_does_not_dial_port_after_its_server_exits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A local host whose server is gone never registers on the port's next owner.

    Registering there would rotate away the same-name row of the host that
    owns that server, leaving it connected but invisible to ``GET /v1/hosts``.
    """
    owned = [True]
    host = HostProcess(
        identity=HostIdentity(host_id="host_test_connect", name="test-laptop"),
        server_url="http://127.0.0.1:6767",
        server_still_ours=lambda: owned[0],
    )
    dialed: list[str] = []

    class _RejectedConnection:
        async def __aenter__(self) -> None:
            raise ConnectionError("dialed")

    def _connect(url: str, **_kwargs: object) -> _RejectedConnection:
        dialed.append(url)
        return _RejectedConnection()

    monkeypatch.setattr(host, "_build_connect_headers", dict)
    monkeypatch.setattr("omnigent.host.connect.websockets.asyncio.client.connect", _connect)

    with pytest.raises(ConnectionError, match="dialed"):
        await host._connect_and_serve()
    assert len(dialed) == 1

    owned[0] = False
    with pytest.raises(ConnectionRefusedError) as refused:
        await host._connect_and_serve()
    assert len(dialed) == 1
    # Counted as refused, so the loopback give-up bound still applies.
    assert _connection_refused(refused.value)


def _cleanup_host(host: HostProcess) -> None:
    """Terminate a test host's spawned runners and exit watchers.

    ``_cleanup_runners`` pops every handle before terminating, so the
    watcher tasks see an intentional stop and never report; cancelling
    them afterwards just avoids "task was destroyed but pending"
    warnings at loop teardown.

    :param host: The host process under test.
    """
    host._cleanup_runners()
    for task in host._watcher_tasks:
        task.cancel()


async def test_handle_launch_spawns_subprocess(
    tmp_path: Path,
) -> None:
    """
    Verify that _handle_launch spawns a subprocess with the correct
    binding token and workspace, and returns status='launched'.

    If the result status is not 'launched', the subprocess spawn
    failed or the result frame construction is wrong.
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    frame = HostLaunchRunnerFrame(
        request_id="req_001",
        binding_token="test_token_abc",
        workspace=str(workspace),
    )

    spawned_env: dict[str, str] = {}
    spawned_kwargs: dict[str, object] = {}

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Capture the env vars and spawn a no-op process.

        :param args: Command args (ignored — we spawn a real sleep).
        :param kwargs: Popen kwargs including env and stdin.
        :returns: A real subprocess handle.
        """
        env = kwargs.get("env", {})
        spawned_env.update(env)
        spawned_kwargs.update(kwargs)
        # Spawn a real process that sleeps briefly so poll() returns None.
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    # Status should be 'launched' since the process started.
    assert result.status == "launched", (
        f"Expected 'launched', got {result.status!r}. Error: {result.error}"
    )
    assert result.request_id == "req_001"
    expected_runner_id = token_bound_runner_id("test_token_abc")
    # runner_id should be derived from the binding token.
    assert result.runner_id == expected_runner_id, (
        "runner_id should be token_bound_runner_id(binding_token)"
    )

    # Verify env vars passed to the subprocess.
    assert spawned_env.get("RUNNER_SERVER_URL") == "http://localhost:8000"
    assert spawned_env.get("OMNIGENT_RUNNER_TUNNEL_BINDING_TOKEN") == "test_token_abc"
    assert spawned_env.get(RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR) == "host-bootstrap-bearer"
    assert spawned_env.get("OMNIGENT_RUNNER_WORKSPACE") == str(workspace)

    # Runners must get a clean /dev/null stdin, not the daemon's inherited fd:
    # a long-lived (e.g. nohup'd) daemon can end up with a closed/recycled
    # stdin, and an inherited bad fd crashes the runner at interpreter startup
    # ("init_sys_streams: Bad file descriptor") so it never connects. If this
    # regresses, long-lived daemons intermittently fail to start sessions.
    assert spawned_kwargs.get("stdin") == subprocess.DEVNULL, (
        "runner subprocess must be spawned with stdin=subprocess.DEVNULL"
    )

    # Runners must start in the session workspace, not the daemon's inherited
    # cwd: a daemon launched from a directory that was later deleted (temp
    # checkout, removed worktree) makes every Path.cwd() in the runner raise
    # FileNotFoundError, and native terminals then fail to start.
    assert spawned_kwargs.get("cwd") == str(workspace), (
        "runner subprocess must be spawned with cwd=<session workspace>"
    )

    # An existing workspace was not touched, so the server has nothing to report.
    assert result.workspace_recreated is False

    # Clean up the spawned sleep process (and its exit watcher).
    _cleanup_host(host)


async def test_handle_launch_recreates_missing_workspace(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verify that a launch whose workspace directory has been deleted recreates
    the leaf and spawns the runner there instead of refusing.

    A worktree tool or the agent itself can remove the directory between
    turns; refusing would block the session until someone recreates it by
    hand. The result flags the recreation so the server can tell the user.
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    # The pruned-worktree case: the container survives, only the leaf is gone.
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.parent.mkdir(parents=True)
    assert not workspace.exists()

    frame = HostLaunchRunnerFrame(
        request_id="req_003",
        binding_token="test_token_abc",
        workspace=str(workspace),
        session_id="session_recreated_workspace",
    )

    spawned_kwargs: dict[str, object] = {}
    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Capture the spawn kwargs and start a no-op process.

        :param args: Command args (ignored — we spawn a real sleep).
        :param kwargs: Popen kwargs including cwd.
        :returns: A real subprocess handle.
        """
        spawned_kwargs.update(kwargs)
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with (
        caplog.at_level(logging.WARNING, logger="omnigent.host.connect"),
        patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen),
    ):
        result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "launched", (
        f"a deleted workspace must be recreated, not refused; got {result.status!r}: "
        f"{result.error}"
    )
    assert workspace.is_dir(), "the missing workspace directory should have been recreated"
    assert spawned_kwargs.get("cwd") == str(workspace)
    assert result.runner_id == token_bound_runner_id("test_token_abc")
    assert result.error is None
    assert result.error_code is None
    assert result.workspace_recreated is True
    assert str(workspace) in caplog.text, "the host should log which directory it recreated"

    _cleanup_host(host)


async def test_recovery_launch_requires_restored_workspace(tmp_path: Path) -> None:
    host = _make_host_process()
    workspace = tmp_path / "missing"
    frame = HostLaunchRunnerFrame(
        request_id="recover", binding_token="token", workspace=str(workspace), recovery=True
    )
    result = await host._handle_launch(frame)
    assert result.status == "failed"
    assert result.error_code == "workspace_missing"
    assert not workspace.exists()


async def test_handle_launch_refuses_when_workspace_parent_missing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verify that a workspace whose parent chain is gone is refused, not rebuilt.

    Only the leaf is recreated. A missing parent signals a stale path or an
    unmounted volume rather than a pruned worktree, so the host must refuse
    with ``workspace_missing`` instead of creating a fresh tree on the wrong
    filesystem.
    """
    host = _make_host_process()
    workspace = tmp_path / "gone" / "feature-x"
    assert not workspace.parent.exists()

    frame = HostLaunchRunnerFrame(
        request_id="req_004",
        binding_token="test_token_def",
        workspace=str(workspace),
        session_id="session_missing_parent",
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "failed", "a missing parent chain must be refused, not rebuilt"
    assert result.error_code == WORKSPACE_MISSING_ERROR_CODE
    assert result.workspace_recreated is False
    assert not workspace.exists(), "the host must not create a workspace under a missing parent"

    _cleanup_host(host)


def _git_worktree(tmp_path: Path) -> Path:
    """Create ``myrepo`` with a linked worktree on ``feature/x`` and return its root."""
    repo = tmp_path / "myrepo"
    root = tmp_path / "myrepo-worktrees" / "feature-x"
    repo.mkdir()
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.com")
    for args in (
        ("init", "-q", "-b", "main"),
        (*identity, "commit", "-q", "--allow-empty", "-m", "init"),
        ("worktree", "add", "-q", "-b", "feature/x", str(root)),
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    return root


@pytest.mark.parametrize("stopping", [False, True], ids=["running", "stopping"])
async def test_if_unused_remove_keeps_a_worktree_a_runner_uses(
    tmp_path: Path, stopping: bool
) -> None:
    """A runner keeps its worktree until its process has exited, even once a stop claimed it."""
    host = _make_host_process()
    root = _git_worktree(tmp_path)
    (root / "pkg").mkdir()
    spawn = subprocess.Popen
    with patch(
        "omnigent.host.connect.subprocess.Popen",
        side_effect=lambda *_args, **_kwargs: spawn(["sleep", "10"]),
    ):
        launched = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="launch", binding_token="token", workspace=str(root / "pkg")
            )
        )
    assert launched.status == "launched", launched.error
    remove = HostRemoveWorktreeFrame(
        request_id="rm",
        worktree_path=str(root),
        branch="feature/x",
        delete_branch=True,
        if_unused=True,
    )
    termination_started = threading.Event()
    release_termination = threading.Event()
    stop_runner_proc = HostProcess._stop_runner_proc

    def held_termination(proc: Any) -> bool:
        termination_started.set()
        release_termination.wait(timeout=10)
        return stop_runner_proc(proc)

    with patch.object(HostProcess, "_stop_runner_proc", staticmethod(held_termination)):
        stop = None
        if stopping:
            stop = asyncio.create_task(
                host._handle_stop(
                    HostStopRunnerFrame(request_id="stop", runner_id=str(launched.runner_id))
                )
            )
            await asyncio.to_thread(termination_started.wait, 10)
        result = await host._handle_remove_worktree(remove)
        release_termination.set()
        if stop is not None:
            assert (await stop).status == "stopped"

    assert result.status == "failed"
    assert "in use by a runner" in (result.error or "")
    assert root.is_dir()
    if stopping:
        removed = await host._handle_remove_worktree(remove)
        assert removed.status == "ok", removed.error
        assert not root.exists()
    _cleanup_host(host)


class _UnobservedExit(subprocess.Popen[bytes]):
    """A runner process whose exit ``poll`` and ``wait`` report only once ``observable`` is set."""

    def __init__(self, observable: threading.Event) -> None:
        super().__init__(["sleep", "10"])
        self.observable = observable

    def poll(self) -> int | None:
        return super().poll() if self.observable.is_set() else None

    def wait(self, timeout: float | None = None) -> int:
        if not self.observable.is_set():
            raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
        return super().wait(timeout)


@pytest.mark.parametrize("stop_kind", ["stop", "superseded", "abandoned"])
async def test_if_unused_remove_waits_for_an_unconfirmed_stop_to_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_kind: str
) -> None:
    """A stop that cannot confirm its runner's exit keeps the worktree until the exit is seen."""
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    host = _make_host_process()
    root = _git_worktree(tmp_path)
    observable = threading.Event()
    spawn_entered = threading.Event()
    release_spawn = threading.Event()
    if stop_kind != "abandoned":
        release_spawn.set()

    def spawn(*_args: Any, **_kwargs: Any) -> _UnobservedExit:
        spawn_entered.set()
        release_spawn.wait(timeout=10)
        return _UnobservedExit(observable)

    def launch_frame(token: str, workspace: Path, **fields: Any) -> HostLaunchRunnerFrame:
        return HostLaunchRunnerFrame(
            request_id=token,
            binding_token=token,
            workspace=str(workspace),
            session_id="session",
            **fields,
        )

    remove = HostRemoveWorktreeFrame(
        request_id="rm",
        worktree_path=str(root),
        branch="feature/x",
        delete_branch=True,
        if_unused=True,
    )
    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=spawn):
            if stop_kind == "abandoned":
                launch = asyncio.create_task(host._handle_launch(launch_frame("first", root)))
                await asyncio.to_thread(spawn_entered.wait, 10)
                launch.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await launch
                release_spawn.set()
            else:
                first = await host._handle_launch(launch_frame("first", root))
                assert first.status == "launched", first.error
                if stop_kind == "stop":
                    stopped = await host._handle_stop(
                        HostStopRunnerFrame(request_id="stop", runner_id=str(first.runner_id))
                    )
                    assert stopped.status == "stopped"
                else:
                    replacement = await host._handle_launch(
                        launch_frame(
                            "second",
                            tmp_path / "myrepo",
                            superseded_runner_ids=(str(first.runner_id),),
                        )
                    )
                    assert replacement.status == "launched", replacement.error
            await asyncio.gather(*host._runner_stop_tasks)

        kept = await host._handle_remove_worktree(remove)
        assert kept.status == "failed"
        assert "in use by a runner" in (kept.error or "")

        observable.set()
        await poll_until_async(lambda: not host._stopping_runner_workspaces, timeout_s=5)
        removed = await host._handle_remove_worktree(remove)
        assert removed.status == "ok", removed.error
        assert not root.exists()
    finally:
        observable.set()
        release_spawn.set()
        _cleanup_host(host)


@pytest.mark.parametrize("launch_during_removal", [True, False])
async def test_launch_into_a_worktree_removed_if_unused_is_refused(
    tmp_path: Path, launch_during_removal: bool
) -> None:
    """A launch racing the removal must not recreate an empty directory and run there."""
    host = _make_host_process()
    root = _git_worktree(tmp_path)
    removal_started = threading.Event()
    release_removal = threading.Event()
    removals: list[list[str]] = []
    run = subprocess.run

    def held_git_remove(args: list[str], *run_args: Any, **run_kwargs: Any) -> Any:
        if args[1:3] == ["worktree", "remove"]:
            removals.append(args)
            removal_started.set()
            release_removal.wait(timeout=10)
        return run(args, *run_args, **run_kwargs)

    async def _launch() -> HostLaunchRunnerResultFrame:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=AssertionError):
            return await host._handle_launch(
                HostLaunchRunnerFrame(
                    request_id="launch", binding_token="token", workspace=str(root)
                )
            )

    with patch("omnigent.host.git_worktree.subprocess.run", side_effect=held_git_remove):
        removal = asyncio.create_task(
            host._handle_remove_worktree(
                HostRemoveWorktreeFrame(
                    request_id="rm", worktree_path=str(root), branch="feature/x", if_unused=True
                )
            )
        )
        await asyncio.to_thread(removal_started.wait, 10)
        launched = await _launch() if launch_during_removal else None
        release_removal.set()
        removed = await removal
        if launched is None:
            launched = await _launch()

    assert removed.status == "ok", removed.error
    assert "--force" not in removals[0]
    assert launched.status == "failed"
    assert launched.error_code == WORKSPACE_MISSING_ERROR_CODE
    assert not root.exists()
    _cleanup_host(host)


async def test_handle_launch_refuses_when_workspace_mkdir_denied(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Verify that a workspace the host cannot recreate is refused, not launched.

    The leaf is gone and its parent exists, so recreation is attempted, but
    the host lacks permission to create it (for example a read-only mount).
    The refusal must report ``workspace_missing`` and spawn no runner. Raising
    the error keeps the test deterministic regardless of CI privileges.
    """
    host = _make_host_process()
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.parent.mkdir(parents=True)
    assert not workspace.exists()

    frame = HostLaunchRunnerFrame(
        request_id="req_005",
        binding_token="test_token_ghi",
        workspace=str(workspace),
        session_id="session_mkdir_denied",
    )

    def _deny_mkdir(*_args: object, **_kwargs: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(workspace))

    def _unexpected_popen(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("a workspace that cannot be recreated must not spawn a runner")

    with (
        caplog.at_level(logging.WARNING, logger="omnigent.host.connect"),
        patch("omnigent.host.connect.subprocess.Popen", side_effect=_unexpected_popen),
        patch.object(Path, "mkdir", _deny_mkdir),
    ):
        result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "failed", "a workspace that cannot be recreated must be refused"
    assert result.error_code == WORKSPACE_MISSING_ERROR_CODE
    assert result.workspace_recreated is False
    assert result.runner_id is None
    assert not workspace.exists(), "a denied mkdir must leave no workspace behind"

    _cleanup_host(host)


_FORWARDS_SESSION_ENV = pytest.mark.skipif(
    sys.platform == "win32", reason="Session env forwarding is disabled on Windows"
)


def _relayed_launch_frame(body: dict[str, str], request_id: str) -> HostLaunchRunnerFrame:
    """Return the launch frame a host receives for a CLI's ``POST /v1/hosts/{id}/runners``."""
    frame = decode_host_frame(
        encode_host_frame(
            HostLaunchRunnerFrame(
                request_id=request_id,
                binding_token=f"token_{request_id}",
                workspace=body["workspace"],
                session_id=body["session_id"],
                session_env_handoff_id=body.get("session_env_handoff_id"),
            )
        )
    )
    assert isinstance(frame, HostLaunchRunnerFrame)
    return frame


_HOST_PROFILE_SETUP = '{"setup_start_url": "https://host.example.com/start"}'
_SERVER_PROFILE_SETUP = {"setup_start_url": "https://server.example.com/start"}


async def test_chrome_profile_frames_are_unavailable_without_host_owned_chrome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that doesn't own its Chrome answers setup and reset as unavailable."""
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", _HOST_PROFILE_SETUP)
    host = _make_host_process()
    assert host._current_chrome_profile_setup() is not None
    await host._dispatch_host_frame(  # type: ignore[arg-type]
        None, HostChromeProfileSetupSettingsFrame(profile_setup=_SERVER_PROFILE_SETUP)
    )
    setting = host._current_chrome_profile_setup()
    assert setting is not None and setting.setup_start_url == "https://server.example.com/start"

    started = await host._handle_chrome_profile_frame(
        HostChromeProfileSetupFrame(request_id="r1", setup_id="s1", session_id="conv_1")
    )
    reset = await host._handle_chrome_profile_frame(
        HostChromeProfileResetFrame(request_id="r2", session_id="conv_1")
    )
    status = await host._handle_chrome_profile_frame(
        HostChromeProfileSetupStatusFrame(request_id="r3")
    )

    assert (status.request_id, status.status) == ("r3", "unavailable")
    assert (started.request_id, started.status) == ("r1", "unavailable")
    assert (reset.request_id, reset.status) == ("r2", "unavailable")
    assert started.error and "--chrome-browser" in started.error


class _RecordingProfileSetup:
    """Stands in for the host's ChromeProfileSetup, which needs a real Chrome."""

    def __init__(self) -> None:
        self.starts: list[tuple[str, str, str | None]] = []

    async def start(self, setup_id: str, session_id: str, start_url: str | None = None) -> Any:
        from omnigent.host.chrome_profile_setup import SetupStartResult

        self.starts.append((setup_id, session_id, start_url))
        return SetupStartResult("started", setup_id=setup_id)

    def status(self) -> tuple[str | None, Any]:
        from omnigent.runner.chrome_browser_state import ChromeBrowserState

        return None, ChromeBrowserState()

    def sign_in_available(self) -> bool:
        return True


class _RecordingCopier:
    """Stands in for the host's SignInCopier, which needs Chrome and the Keychain."""

    def __init__(self) -> None:
        self.copies: list[tuple[str, list[str] | None]] = []

    async def copy(
        self, session_id: str, domains: list[str] | None = None, *, all_sites: bool = False
    ) -> Any:
        from omnigent.host.chrome_sign_in_copy import SignInCopyResult

        self.copies.append((session_id, None if all_sites else domains))
        return SignInCopyResult(
            "ok",
            copied=2,
            domains=("example.com", "absent.test", "strict.example"),
            domains_without_cookies=("absent.test",),
            domains_rejected=("strict.example",),
            skipped=1,
            source_profile="Work",
        )

    async def preview(self) -> Any:
        from omnigent.host.chrome_sign_in_copy import SignInCopyResult

        return SignInCopyResult("refused", reason="keychain_denied", error="Denied.")


async def test_chrome_copy_sign_ins_frames_reach_the_hosts_copier() -> None:
    host = _make_host_process()
    no_chrome = await host._handle_chrome_copy_sign_ins(
        HostChromeCopySignInsFrame(request_id="r0", session_id="conv_1")
    )
    setup = _RecordingCopier()
    host._chrome_sign_in_copier = setup  # type: ignore[assignment]

    copied = await host._handle_chrome_copy_sign_ins(
        HostChromeCopySignInsFrame(request_id="r1", session_id="conv_1", domains=["example.com"])
    )
    preview = await host._handle_chrome_copy_sign_ins(
        HostChromeCopySignInsFrame(request_id="r2", session_id="conv_1", preview=True)
    )

    assert no_chrome.status == "unavailable" and "--chrome-browser" in (no_chrome.error or "")
    assert setup.copies == [("conv_1", ["example.com"])]
    assert (copied.request_id, copied.status, copied.copied) == ("r1", "ok", 2)
    assert (copied.domains_without_cookies, copied.domains_rejected) == (
        ["absent.test"],
        ["strict.example"],
    )
    assert (copied.skipped, copied.source_profile) == (1, "Work")
    assert (preview.request_id, preview.status, preview.reason) == (
        "r2",
        "refused",
        "keychain_denied",
    )


def test_a_setting_that_only_lists_sites_keeps_the_hosts_guided_setup() -> None:
    from omnigent.runner.chrome_browser_profile import ChromeBrowserProfileSetup

    host = _make_host_process()
    try:
        host._saved_chrome_profile_setup = ChromeBrowserProfileSetup(
            setup_start_url="https://sso.example.com/start",
            copy_sign_in_domains=["saved.example"],
        )
        host._chrome_profile_setup_json = json.dumps({"copy_sign_in_domains": ["example.com"]})

        guided = host._current_chrome_profile_setup()
        assert guided is not None and guided.setup_start_url == "https://sso.example.com/start"
        # The server's sites win for copying, as its setting would for setup.
        assert host._current_copy_sign_in_domains() == ("example.com",)

        host._chrome_profile_setup_json = None
        assert host._current_copy_sign_in_domains() == ("saved.example",)
    finally:
        _cleanup_host(host)


async def test_chrome_profile_setup_frames_carry_the_start_page_and_sign_in_availability() -> None:
    host = _make_host_process()
    setup = _RecordingProfileSetup()
    host._chrome_profile_setup = setup  # type: ignore[assignment]

    started = await host._handle_chrome_profile_frame(
        HostChromeProfileSetupFrame(
            request_id="r1",
            setup_id="s1",
            session_id="conv_1",
            start_url="https://sso.example.com/",
        )
    )
    status = await host._handle_chrome_profile_frame(
        HostChromeProfileSetupStatusFrame(request_id="r2")
    )

    assert started.status == "started"
    assert setup.starts == [("s1", "conv_1", "https://sso.example.com/")]
    assert isinstance(status, HostChromeProfileSetupStatusResultFrame)
    assert (status.status, status.state, status.sign_in_available) == ("ok", "idle", True)


@pytest.mark.parametrize(
    ("host_value", "server_value", "reconnect", "expected"),
    [
        (_HOST_PROFILE_SETUP, None, False, _HOST_PROFILE_SETUP),
        (None, _SERVER_PROFILE_SETUP, False, json.dumps(_SERVER_PROFILE_SETUP)),
        (_HOST_PROFILE_SETUP, _SERVER_PROFILE_SETUP, False, json.dumps(_SERVER_PROFILE_SETUP)),
        (None, None, False, None),
        # A server reached on the next connection that sends nothing doesn't inherit it.
        (_HOST_PROFILE_SETUP, _SERVER_PROFILE_SETUP, True, _HOST_PROFILE_SETUP),
    ],
    ids=["host-only", "server-only", "server-wins", "neither", "reconnect-clears-server"],
)
async def test_launch_passes_the_chrome_profile_setup_with_the_server_value_winning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    host_value: str | None,
    server_value: dict[str, object] | None,
    reconnect: bool,
    expected: str | None,
) -> None:
    """Runners get this connection's server setting when it sent one, else the host's own."""
    if host_value is None:
        monkeypatch.delenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", host_value)
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()
    if server_value is not None:
        await host._dispatch_host_frame(  # type: ignore[arg-type]
            None, HostChromeProfileSetupSettingsFrame(profile_setup=server_value)
        )
    if reconnect:
        with pytest.raises(ConnectionError, match="test disconnect"):
            await host._serve_frames(_FakeTunnel())  # type: ignore[arg-type]
    spawned_env: dict[str, str] = {}
    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        spawned_env.update(kwargs["env"])  # type: ignore[arg-type]
        return original_popen(
            ["sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(
                HostLaunchRunnerFrame(
                    request_id="req_profile", binding_token="tok_profile", workspace=str(workspace)
                )
            )
        assert result.status == "launched", result.error
    finally:
        _cleanup_host(host)

    assert spawned_env.get("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP") == expected


async def test_a_saved_chrome_profile_setup_reaches_later_runners_between_server_and_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving takes effect without a restart; the server's value beats it, it beats the env."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", _HOST_PROFILE_SETUP)
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()
    saved = {
        "setup_start_url": "https://saved.example.com/start",
        "needs_setup_patterns": ["https://sso.example.com/signin"],
        "needs_setup_match": "prefix",
    }
    launch_runner = _runner_env_launcher(host, workspace)

    async def launched_with() -> str | None:
        return (await launch_runner()).get("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP")

    try:
        assert await launched_with() == _HOST_PROFILE_SETUP
        stored = await host._handle_chrome_profile_setup_config(
            HostChromeProfileSetupConfigFrame(request_id="r1", save=True, profile_setup=saved)
        )
        assert stored.status == "ok"
        expected = {**saved, "setup_done_pattern": None, "first_setup_patterns": []}
        assert stored.profile_setup == expected
        assert json.loads(await launched_with() or "null") == expected
        current = host._current_chrome_profile_setup()
        assert current is not None and current.setup_start_url == "https://saved.example.com/start"
        # A fresh host process reads it back from config.yaml.
        fresh = _make_host_process()
        try:
            reread = await fresh._handle_chrome_profile_setup_config(
                HostChromeProfileSetupConfigFrame(request_id="r2")
            )
        finally:
            _cleanup_host(fresh)
        assert reread.profile_setup == expected

        await host._dispatch_host_frame(  # type: ignore[arg-type]
            None, HostChromeProfileSetupSettingsFrame(profile_setup=_SERVER_PROFILE_SETUP)
        )
        assert await launched_with() == json.dumps(_SERVER_PROFILE_SETUP)
        host._chrome_profile_setup_json = None

        invalid = await host._handle_chrome_profile_setup_config(
            HostChromeProfileSetupConfigFrame(
                request_id="r3", save=True, profile_setup={"setup_done_pattern": "("}
            )
        )
        assert invalid.status == "invalid" and invalid.error
        cleared = await host._handle_chrome_profile_setup_config(
            HostChromeProfileSetupConfigFrame(request_id="r4", save=True, profile_setup=None)
        )
        assert (cleared.status, cleared.profile_setup) == ("ok", None)
        assert await launched_with() == _HOST_PROFILE_SETUP
    finally:
        _cleanup_host(host)


async def test_concurrent_profile_setup_saves_agree_and_a_broken_config_fails_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saves are serialized, report the host's env value, and a broken file answers at once."""
    from omnigent.host.chrome_browser_host import saved_profile_setup

    config_dir = tmp_path / "config"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_dir))
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_PROFILE_SETUP", _HOST_PROFILE_SETUP)
    host = _make_host_process()
    try:
        results = await asyncio.gather(
            *(
                host._handle_chrome_profile_setup_config(
                    HostChromeProfileSetupConfigFrame(
                        request_id=f"r{index}",
                        save=True,
                        profile_setup={"setup_start_url": f"https://s{index}.example.com/"},
                    )
                )
                for index in range(8)
            )
        )

        assert [result.status for result in results] == ["ok"] * 8
        # What runners get, what the file holds and what the last save answered agree.
        on_disk = saved_profile_setup(config_dir / "config.yaml")
        assert on_disk is not None and on_disk == host._current_chrome_profile_setup()
        assert results[-1].profile_setup == on_disk.to_json_object()
        assert results[-1].environment is not None
        assert results[-1].environment["setup_start_url"] == "https://host.example.com/start"
        assert not list(config_dir.glob("config.yaml.*.tmp"))

        (config_dir / "config.yaml").write_text("host: [unclosed\n", encoding="utf-8")
        broken = await asyncio.wait_for(
            host._handle_chrome_profile_setup_config(
                HostChromeProfileSetupConfigFrame(request_id="r9", save=True, profile_setup=None)
            ),
            timeout=5,
        )
        assert (broken.status, broken.error) == (
            "failed",
            "The host couldn't read or save its config.yaml.",
        )
        assert host._current_chrome_profile_setup() == on_disk
    finally:
        _cleanup_host(host)


def _runner_env_launcher(
    host: HostProcess, workspace: Path
) -> Callable[[], Awaitable[dict[str, str]]]:
    """Launch a runner on *host* in *workspace*, each call, and return the env it was given."""
    original_popen = subprocess.Popen

    async def launch() -> dict[str, str]:
        spawned_env: dict[str, str] = {}

        def fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            spawned_env.update(kwargs["env"])  # type: ignore[arg-type]
            return original_popen(
                ["sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

        with patch("omnigent.host.connect.subprocess.Popen", side_effect=fake_popen):
            result = await host._handle_launch(
                HostLaunchRunnerFrame(
                    request_id=f"req_{len(host._runners)}",
                    binding_token=f"tok_{len(host._runners)}",
                    workspace=str(workspace),
                )
            )
        assert result.status == "launched", result.error
        return spawned_env

    return launch


def _launched_cdp_url(host: HostProcess, workspace: Path) -> Callable[[], Awaitable[str | None]]:
    """Launch a runner on *host* and return the Chrome browser address it was given."""
    launch_runner = _runner_env_launcher(host, workspace)

    async def launch() -> str | None:
        return (await launch_runner()).get("OMNIGENT_CHROME_BROWSER_CDP_URL") or None

    return launch


def _switchable_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[HostProcess, Path, Callable[[], Awaitable[str | None]]]:
    """A host whose Settings switch starts a fake Chrome; its config file and runner launcher."""
    from tests.host.test_chrome_browser_host import _new_host

    config_file = tmp_path / "config" / "config.yaml"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_file.parent))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    # Blank reads as unset; setenv restores the real values after the test.
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "")
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_STATE_FILE", "")
    monkeypatch.setattr(
        "omnigent.host.chrome_browser_host.find_chrome_binary", lambda: "/usr/bin/chrome"
    )
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    host._new_chrome_browser = _new_host  # type: ignore[method-assign]
    workspace = tmp_path / "project"
    workspace.mkdir()
    return host, config_file, _launched_cdp_url(host, workspace)


async def _switch(host: HostProcess, request_id: str, **fields: bool) -> tuple[str, bool, bool]:
    answer = await host._handle_chrome_browser_config(
        HostChromeBrowserConfigFrame(request_id=request_id, **fields)
    )
    assert answer.request_id == request_id and not answer.external
    return answer.status, answer.enabled, answer.saved


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_settings_turns_host_owned_chrome_on_and_off_without_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch starts and stops Chrome live, saves it, and runners follow it."""
    from omnigent.host import crash_reporting
    from omnigent.host.chrome_browser_host import chrome_browser_enabled
    from omnigent.runner.chrome_browser_state import host_chrome_turned_off

    host, config_file, launched_cdp_url = _switchable_host(tmp_path, monkeypatch)
    try:
        assert await _switch(host, "r1") == ("ok", False, False)
        assert await launched_cdp_url() is None
        # A read answers while a switch holds the lock, e.g. one slowly starting Chrome.
        async with host._chrome_browser_switch_lock:
            assert await asyncio.wait_for(_switch(host, "r1b"), timeout=budget(2)) == (
                "ok",
                False,
                False,
            )

        assert await _switch(host, "r2", save=True, enabled=True) == ("ok", True, True)
        chrome = host._chrome_browser
        assert chrome is not None and host._chrome_profile_setup is not None
        assert await chrome.wait_until_launched(timeout=budget(15))
        assert await launched_cdp_url() == chrome.cdp_url
        assert chrome_browser_enabled(config_file)
        assert not host_chrome_turned_off(chrome.state_file)
        # Turning it on again keeps the same Chrome.
        assert await _switch(host, "r3", save=True, enabled=True) == ("ok", True, True)
        assert host._chrome_browser is chrome

        # A running setup, reset or copy keeps Chrome on.
        host._chrome_profile_setup._resetting = True
        busy = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r4", save=True, enabled=False)
        )
        assert (busy.status, busy.enabled) == ("busy", True) and busy.error
        host._chrome_profile_setup._resetting = False
        assert host._chrome_sign_in_copier is not None
        host._chrome_sign_in_copier._copying = True
        copying = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r5", save=True, enabled=False)
        )
        assert (copying.status, copying.enabled) == ("busy", True)
        host._chrome_sign_in_copier._copying = False

        # A reset sent while Chrome turns off is refused, so its wipe can't erase the marker.
        turning_off = asyncio.create_task(_switch(host, "r6", save=True, enabled=False))
        await asyncio.sleep(0)
        reset = await host._handle_chrome_profile_frame(
            HostChromeProfileResetFrame(request_id="r6-reset", session_id="conv_1")
        )
        assert reset.status == "unavailable"
        assert await turning_off == ("ok", False, False)
        assert host._chrome_browser is None and chrome.pid is None
        assert crash_reporting._signal_exit_callback is None
        assert await launched_cdp_url() is None
        assert not chrome_browser_enabled(config_file)
        assert config_file.read_text(encoding="utf-8").count("chrome_browser:") == 0
        # Runners launched while it ran keep its address; the state file says it's off.
        assert host_chrome_turned_off(chrome.state_file)

        # And on again in the same process, on the same port.
        assert await _switch(host, "r7", save=True, enabled=True) == ("ok", True, True)
        again = host._chrome_browser
        assert again is not None and again is not chrome
        assert await again.wait_until_launched(timeout=budget(15))
        assert again.cdp_url == chrome.cdp_url
        assert await launched_cdp_url() == again.cdp_url
        assert not host_chrome_turned_off(again.state_file)
    finally:
        await host._turn_chrome_browser_off()
        _cleanup_host(host)


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_a_failed_chrome_start_or_save_reports_what_the_host_is_doing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start that fails rolls back to off; a save that fails says Chrome changed anyway."""
    host, config_file, launched_cdp_url = _switchable_host(tmp_path, monkeypatch)

    def full_disk(_state_file: Path, _turned_off: bool) -> None:
        raise OSError("No space left on device")

    try:
        # A real launch failure: another program listens on Chrome's saved port.
        import socket

        from omnigent.runner.chrome_browser_state import ChromeBrowserState, write_state

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as squatter:
            squatter.bind(("127.0.0.1", 0))
            squatter.listen()
            write_state(
                tmp_path / "data" / "chrome-browser" / "state.json",
                ChromeBrowserState(port=squatter.getsockname()[1]),
            )
            port_taken = await host._handle_chrome_browser_config(
                HostChromeBrowserConfigFrame(request_id="r0", save=True, enabled=True)
            )
        assert (port_taken.status, port_taken.enabled, port_taken.saved) == (
            "unavailable",
            False,
            False,
        )
        assert port_taken.error is not None and "in use by another program" in port_taken.error
        assert host._chrome_browser is None and await launched_cdp_url() is None
        assert not config_file.exists() or "chrome_browser:" not in config_file.read_text()

        # The state file can't be written at the start nor during the rollback.
        with patch(
            "omnigent.runner.chrome_browser_state.record_host_chrome_turned_off", full_disk
        ):
            disk_full = await host._handle_chrome_browser_config(
                HostChromeBrowserConfigFrame(request_id="r1b", save=True, enabled=True)
            )
        assert (disk_full.status, disk_full.enabled) == ("unavailable", False)
        assert disk_full.error is not None and "No space left" in disk_full.error
        assert host._chrome_browser is None and await launched_cdp_url() is None
        # Nothing stays half attached, so the next request starts Chrome afresh.
        assert await _switch(host, "r1c", save=True, enabled=True) == ("ok", True, True)
        chrome = host._chrome_browser
        assert chrome is not None and await chrome.wait_until_launched(timeout=budget(15))

        # Only the off marker can't be written: running sessions wouldn't learn Chrome is
        # off, so Chrome stays on, attached as before, and the owner is told. A marker path
        # that leads nowhere fails the write itself, as root too.
        marker = chrome.state_file.parent / "turned-off"
        marker.symlink_to(tmp_path / "missing-dir" / "turned-off")
        kept_on = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r1d", save=True, enabled=False)
        )
        marker.unlink()
        assert (kept_on.status, kept_on.enabled, kept_on.saved) == ("failed", True, True)
        assert kept_on.error is not None and "left Chrome on" in kept_on.error
        assert host._chrome_browser is chrome and chrome.pid is not None
        assert host._chrome_profile_setup is not None and host._chrome_sign_in_copier is not None
        assert await launched_cdp_url() == chrome.cdp_url
        assert await _switch(host, "r1e", save=True, enabled=False) == ("ok", False, False)

        config_file.parent.mkdir(parents=True, exist_ok=True)
        config_file.write_text("host: [unclosed\n", encoding="utf-8")
        unsaved = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r2", save=True, enabled=True)
        )
        assert (unsaved.status, unsaved.enabled) == ("failed", True)
        assert unsaved.error is not None and "won't last a restart" in unsaved.error
    finally:
        await host._turn_chrome_browser_off()
        _cleanup_host(host)


def _host_started_with_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, binary: str | None = "chrome"
) -> tuple[HostProcess, ChromeBrowserHost]:
    """A host built as ``omnigent host --chrome-browser`` builds it, around a fake Chrome.

    :param binary: The Chrome to run; ``None`` finds an installed one, as a real host does.
    """
    from tests.host.test_chrome_browser_host import _new_host

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "")
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_STATE_FILE", "")
    chrome = _new_host(tmp_path / "data", binary=binary)
    chrome.prepare()
    host = HostProcess(
        identity=HostIdentity(host_id="host_test_connect", name="test-laptop"),
        server_url="http://localhost:8000",
        chrome_browser=chrome,
        chrome_browser_requested=True,
    )
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    host._zygote_disabled = True
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)

    async def no_prewarm() -> bool:
        return True

    monkeypatch.setattr(host, "_prewarm_model_options", no_prewarm)
    return host, chrome


def _serve_once(
    host: HostProcess, monkeypatch: pytest.MonkeyPatch, observe: Callable[[], Awaitable[None]]
) -> list[Exception]:
    """Make *host*'s first connection run *observe* and end the host.

    run() reads any failure while serving as a lost connection and tries again, so a failing
    check is kept for the test to raise after run() instead of retrying until a timeout.
    """
    failures: list[Exception] = []

    async def serve_once() -> None:
        try:
            await observe()
        except Exception as exc:
            failures.append(exc)
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "_connect_and_serve", serve_once)
    return failures


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_a_host_started_with_chrome_owns_it_from_construction_to_shutdown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--chrome-browser``: attached at construction, started by run(), stopped at exit."""
    from omnigent.host import crash_reporting

    host, chrome = _host_started_with_chrome(tmp_path, monkeypatch)
    # Left from a time the owner turned Chrome off; starting it again must clear it.
    marker = chrome.state_file.parent / "turned-off"
    marker.touch()
    # Attached with its profile setup and sign-in copy, and given to runners at launch.
    assert host._chrome_browser is chrome
    assert host._chrome_profile_setup is not None and host._chrome_sign_in_copier is not None
    workspace = tmp_path / "project"
    workspace.mkdir()
    assert await _launched_cdp_url(host, workspace)() == chrome.cdp_url
    seen: dict[str, object] = {}

    async def observe() -> None:
        seen["launched"] = await chrome.wait_until_launched(timeout=budget(15))
        seen["marker"] = marker.exists()
        seen["pid"] = chrome.pid
        seen["signal_exit"] = crash_reporting._signal_exit_callback

    failures = _serve_once(host, monkeypatch, observe)
    try:
        await host.run()
    finally:
        _cleanup_host(host)
        crash_reporting.set_signal_exit_callback(None)
    if failures:
        raise failures[0]

    assert seen["launched"] is True

    assert seen["pid"] is not None and seen["marker"] is False
    assert seen["signal_exit"] == chrome.stop_for_signal_exit
    assert chrome.pid is None


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_a_host_that_cant_clear_the_off_marker_at_startup_runs_without_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host import crash_reporting

    host, chrome = _host_started_with_chrome(tmp_path, monkeypatch)
    # Starting clears the off marker; a directory in its place can't be removed, even as root.
    (chrome.state_file.parent / "turned-off").mkdir()
    workspace = tmp_path / "project"
    workspace.mkdir()
    launched_cdp_url = _launched_cdp_url(host, workspace)
    served: list[object] = []

    async def observe() -> None:
        served.append(host._chrome_browser)
        served.append(await launched_cdp_url())

    failures = _serve_once(host, monkeypatch, observe)
    try:
        await host.run()
    finally:
        _cleanup_host(host)
        crash_reporting.set_signal_exit_callback(None)
    if failures:
        raise failures[0]

    # The host still connected and launched runners, with no Chrome for them.
    assert served == [None, None]
    assert chrome.pid is None


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
@pytest.mark.parametrize("cause", ["chrome-missing", "port-taken"])
async def test_a_host_whose_chrome_cant_launch_at_startup_keeps_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    """As before this switch: the supervisor keeps retrying, and the tab shows why."""
    import socket

    from omnigent.host import crash_reporting
    from omnigent.runner.chrome_browser_state import read_state

    host, chrome = _host_started_with_chrome(
        tmp_path, monkeypatch, binary=None if cause == "chrome-missing" else "chrome"
    )
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    if cause == "chrome-missing":
        # The configured Chrome isn't there, so the real lookup finds none.
        monkeypatch.setenv(
            "OMNIGENT_CHROME_BROWSER_BINARY", str(tmp_path / "no-chrome" / "chrome")
        )
    else:
        squatter.bind(("127.0.0.1", chrome.port))
        squatter.listen()
    workspace = tmp_path / "project"
    workspace.mkdir()
    launched_cdp_url = _launched_cdp_url(host, workspace)
    seen: dict[str, object] = {}

    expected = "not installed" if cause == "chrome-missing" else "in use by another program"

    async def observe() -> None:
        seen["error"] = await chrome.first_launch_error(budget(15))
        seen["pid"] = chrome.pid
        seen["runner_cdp_url"] = await launched_cdp_url()
        # The tab's copy of the reason is written just after the switch hears of it.
        await poll_until_async(
            lambda: expected in (read_state(chrome.state_file).launch_error or ""),
            timeout_s=budget(5),
        )

    failures = _serve_once(host, monkeypatch, observe)
    try:
        await host.run()
    finally:
        squatter.close()
        _cleanup_host(host)
        crash_reporting.set_signal_exit_callback(None)
    if failures:
        raise failures[0]

    assert isinstance(seen["error"], str) and expected in seen["error"]
    # The host still served and launched runners; no Chrome ran, and the tab has the reason.
    assert seen["pid"] is None
    assert seen["runner_cdp_url"] == chrome.cdp_url


def test_serve_host_until_exit_hands_the_started_host_its_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--chrome-browser`` reaches HostProcess: Chrome prepared, flag noted, config path kept."""
    from omnigent.host import connect as connect_mod

    config_path = tmp_path / "config" / "config.yaml"
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_path.parent))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "")
    monkeypatch.setattr("omnigent.runtime.telemetry.init", lambda *_a, **_k: None)
    # A home of its own, so the host's best-effort sign-in setup at start finds nothing to do.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    started: dict[str, object] = {}

    async def run(self: HostProcess) -> None:
        chrome = self._chrome_browser
        started["chrome"] = chrome
        started["requested"] = self._chrome_browser_requested
        started["config_path"] = self._config_path
        started["port_saved"] = chrome is not None and chrome.port > 0
        if chrome is not None:
            await chrome.stop()

    monkeypatch.setattr(HostProcess, "run", run)
    connect_mod._serve_host_until_exit(
        "http://localhost:8000",
        config_path,
        host_log_path=tmp_path / "host.log",
        daemon_target=None,
        lifecycle_lock=None,
        interactive_shells=["bash"],
        chrome_browser=True,
    )

    chrome = started["chrome"]
    assert isinstance(chrome, ChromeBrowserHost)
    assert chrome.state_file.is_relative_to(tmp_path / "data")
    assert (started["requested"], started["config_path"], started["port_saved"]) == (
        True,
        config_path,
        True,
    )


async def test_the_switch_never_answers_on_for_a_chrome_whose_supervisor_died(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.chrome_browser_host import ChromeBrowserHost, chrome_browser_enabled

    async def broken_supervisor(_self: ChromeBrowserHost) -> None:
        raise RuntimeError("supervisor broke")

    host, config_file, launched_cdp_url = _switchable_host(tmp_path, monkeypatch)
    monkeypatch.setattr(ChromeBrowserHost, "_supervise", broken_supervisor)
    try:
        answer = await asyncio.wait_for(
            host._handle_chrome_browser_config(
                HostChromeBrowserConfigFrame(request_id="r1", save=True, enabled=True)
            ),
            timeout=budget(10),
        )
        assert (answer.status, answer.enabled, answer.saved) == ("unavailable", False, False)
        assert answer.error is not None and "supervisor broke" in answer.error
        assert host._chrome_browser is None and await launched_cdp_url() is None
        assert not chrome_browser_enabled(config_file)
    finally:
        await host._turn_chrome_browser_off()
        _cleanup_host(host)


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_a_chrome_still_starting_when_the_switch_answers_stays_on_and_says_why_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the switch's wait Chrome counts as on: a later failure is recorded for the tab,
    and the supervisor retries it as at host start, rather than rolling back."""
    from omnigent.host.chrome_browser_host import ChromeBrowserHost, chrome_browser_enabled
    from omnigent.runner.chrome_browser_state import read_state

    host, config_file, _launch = _switchable_host(tmp_path, monkeypatch)
    gate = tmp_path / "let-chrome-fail"

    def chrome_failing_on_cue(_binary: str, **_kwargs: object) -> list[str]:
        # Never opens a debugging port, and exits once the test says so.
        waits = f"while not pathlib.Path({str(gate)!r}).exists(): time.sleep(0.02)"
        return [sys.executable, "-c", f"import pathlib, sys, time\n{waits}\nsys.exit(3)"]

    host._new_chrome_browser = lambda data_dir: ChromeBrowserHost(  # type: ignore[method-assign]
        data_dir,
        binary="chrome",
        command_builder=chrome_failing_on_cue,
        backoff_s=(30.0,),
        startup_timeout_s=15,
    )
    monkeypatch.setattr("omnigent.host.connect._CHROME_BROWSER_FIRST_LAUNCH_S", 0.2)
    try:
        assert await _switch(host, "r1", save=True, enabled=True) == ("ok", True, True)
        chrome = host._chrome_browser
        assert chrome is not None

        gate.touch()
        error = await chrome.first_launch_error(budget(10))
        assert error is not None and "exited during startup" in error
        assert host._chrome_browser is chrome and chrome_browser_enabled(config_file)
        # The tab's copy of the reason is written just after the switch hears of it.
        await poll_until_async(
            lambda: "exited during startup" in (read_state(chrome.state_file).launch_error or ""),
            timeout_s=budget(5),
        )
    finally:
        gate.touch()
        await host._turn_chrome_browser_off()
        _cleanup_host(host)


@pytest.mark.skipif(sys.platform == "win32", reason="fake Chrome uses POSIX signals")
async def test_a_cancelled_turn_off_leaves_chrome_for_the_hosts_shutdown_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shutdown cancels frame handlers first; Chrome must still be there for it to stop."""
    import threading

    from omnigent.runner import chrome_browser_state

    host, _config_file, _launch = _switchable_host(tmp_path, monkeypatch)
    real_record = chrome_browser_state.record_host_chrome_turned_off
    writing, release = threading.Event(), threading.Event()

    def slow_record(state_file: Path, turned_off: bool) -> None:
        if turned_off:
            writing.set()
            release.wait(timeout=10)
        real_record(state_file, turned_off)

    try:
        assert await _switch(host, "r1", save=True, enabled=True) == ("ok", True, True)
        chrome = host._chrome_browser
        assert chrome is not None and await chrome.wait_until_launched(timeout=budget(15))
        with patch(
            "omnigent.runner.chrome_browser_state.record_host_chrome_turned_off", slow_record
        ):
            turning_off = asyncio.create_task(_switch(host, "r2", save=True, enabled=False))
            await asyncio.to_thread(writing.wait, 10)
            turning_off.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turning_off
            release.set()

        # Still attached, so the shutdown's own cleanup stops it.
        assert host._chrome_browser is chrome and chrome.pid is not None
        await host._chrome_browser.stop()
        assert chrome.pid is None
    finally:
        release.set()
        await host._turn_chrome_browser_off()
        _cleanup_host(host)


async def test_the_chrome_browser_switch_explains_why_it_cant_turn_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without Chrome, or with the user's own Chrome, nothing starts and nothing is saved."""
    from omnigent.host.chrome_browser_host import CHROME_NOT_INSTALLED, chrome_browser_enabled

    host, config_file, _launch = _switchable_host(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr("omnigent.host.chrome_browser_host.find_chrome_binary", lambda: None)
        missing = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r1", save=True, enabled=True)
        )
        assert (missing.status, missing.enabled, missing.error) == (
            "unavailable",
            False,
            CHROME_NOT_INSTALLED,
        )

        monkeypatch.setattr(
            "omnigent.host.chrome_browser_host.find_chrome_binary", lambda: "/usr/bin/chrome"
        )
        monkeypatch.setenv("OMNIGENT_CHROME_BROWSER_CDP_URL", "http://127.0.0.1:9222")
        external = await host._handle_chrome_browser_config(
            HostChromeBrowserConfigFrame(request_id="r2", save=True, enabled=True)
        )
        assert (external.status, external.enabled, external.external) == (
            "unavailable",
            False,
            True,
        )
        assert external.error is not None and "OMNIGENT_CHROME_BROWSER_CDP_URL" in external.error
        assert host._chrome_browser is None and not chrome_browser_enabled(config_file)
    finally:
        _cleanup_host(host)


@_FORWARDS_SESSION_ENV
async def test_cli_launch_forwards_named_shell_env_to_only_that_sessions_runner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Only the launching CLI's session runner gets its named variables, never the server."""
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()
    forwarded_names = ("ARCATERM_CAPABILITY", "MACTERM_SOCKET", "ARCATERM_PROJECTS_ROOT")
    monkeypatch.setenv("OMNIGENT_SESSION_ENV_PASSTHROUGH", " , ".join(forwarded_names))
    monkeypatch.setenv("ARCATERM_CAPABILITY", "capability-for-pane-1")
    monkeypatch.setenv("MACTERM_SOCKET", "/tmp/macterm-pane-1.sock")
    monkeypatch.delenv("ARCATERM_PROJECTS_ROOT", raising=False)
    launch_requests: list[bytes] = []
    spawned_envs: dict[str, dict[str, str]] = {}
    original_popen = subprocess.Popen

    async def _server(request: httpx.Request) -> httpx.Response:
        launch_requests.append(request.content)
        body = json.loads(request.content)
        for name in ("OMNIGENT_SESSION_ENV_PASSTHROUGH", *forwarded_names):
            monkeypatch.delenv(name, raising=False)
        session_id = body["session_id"]

        def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
            spawned_envs[session_id] = dict(kwargs["env"])  # type: ignore[call-overload]
            return original_popen(
                ["sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )

        frame = _relayed_launch_frame(body, f"req_{session_id}")
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error
        return httpx.Response(200, json={"runner_id": result.runner_id})

    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(_server), base_url="https://server.example"
        ) as client:
            for session_id in ("conv_arcaterm", "conv_plain"):
                await daemon_launch.launch_or_reuse_daemon_runner(
                    client,
                    host_id="host_test_connect",
                    session_id=session_id,
                    workspace=str(workspace),
                    fresh=True,
                )
    finally:
        _cleanup_host(host)

    assert "did not receive" not in capsys.readouterr().err
    assert not any(b"capability-for-pane-1" in content for content in launch_requests)
    arcaterm_body, plain_body = (json.loads(content) for content in launch_requests)
    assert arcaterm_body.pop("session_env_handoff_id")
    assert arcaterm_body == {"session_id": "conv_arcaterm", "workspace": str(workspace)}
    assert plain_body == {"session_id": "conv_plain", "workspace": str(workspace)}
    arcaterm_env = spawned_envs["conv_arcaterm"]
    assert arcaterm_env["ARCATERM_CAPABILITY"] == "capability-for-pane-1"
    assert arcaterm_env["MACTERM_SOCKET"] == "/tmp/macterm-pane-1.sock"
    assert "ARCATERM_PROJECTS_ROOT" not in arcaterm_env
    assert (
        arcaterm_env["OMNIGENT_RUNNER_SESSION_ENV_NAMES"] == "ARCATERM_CAPABILITY,MACTERM_SOCKET"
    )
    plain_env = spawned_envs["conv_plain"]
    assert not {"ARCATERM_CAPABILITY", "MACTERM_SOCKET"} & plain_env.keys()
    assert "OMNIGENT_RUNNER_SESSION_ENV_NAMES" not in plain_env


@pytest.mark.parametrize("binding_token", ["token_xyz", "", "   "])
async def test_handle_launch_fails_for_bad_workspace(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    binding_token: str,
) -> None:
    """
    Verify that _handle_launch returns status='failed' when the
    workspace path does not exist and cannot be recreated.

    If it returns 'launched', the path validation is missing and
    the runner would start in a nonexistent directory.
    """
    host = _make_host_process()
    # A regular file where a parent directory should be: mkdir cannot help.
    (tmp_path / "not-a-dir").write_text("")
    missing_workspace = tmp_path / "not-a-dir" / "workspace"
    frame = HostLaunchRunnerFrame(
        request_id="req_002",
        binding_token=binding_token,
        workspace=str(missing_workspace),
        session_id="session_missing_workspace",
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "failed", "Should fail for nonexistent workspace"
    assert result.error_code == WORKSPACE_MISSING_ERROR_CODE
    assert "does not exist" in (result.error or ""), (
        f"Error should mention path doesn't exist, got: {result.error!r}"
    )
    assert result.runner_id is None
    failure = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_launch_failed"
    )
    assert failure.session_id == frame.session_id
    assert failure.attributes["runner_id"] == (
        token_bound_runner_id(binding_token) if binding_token.strip() else None
    )
    assert failure.attributes["host_request_id"] == frame.request_id
    assert failure.attributes["error_code"] == WORKSPACE_MISSING_ERROR_CODE
    assert failure.attributes["error_category"] == "user"
    assert failure.attributes["error_impact"] == "blocking"
    assert failure.attributes["error_phase"] == "harness_setup"
    assert "session_missing_workspace" in caplog.text
    assert str(missing_workspace) in caplog.text
    output = capsys.readouterr().out
    assert "Runner launch failed" in output
    assert "session_missing_workspace" in output
    assert str(missing_workspace) in output


async def test_host_boot_skips_managed_gateway_with_malformed_profile(
    tmp_path, monkeypatch, caplog
):
    from omnigent.host.connect import _generate_ucode_configs

    profile = tmp_path / "databrickscfg"
    profile.write_text("token = private-malformed-secret\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(profile))

    def unexpected_configure(*args, **kwargs):
        pytest.fail("Malformed profiles must not reach managed gateway setup")

    monkeypatch.setattr(
        "omnigent.onboarding.ucode_setup.configure_ucode_for_sandbox", unexpected_configure
    )
    _generate_ucode_configs()
    assert "repair the Databricks profile file" in caplog.text
    assert "private-malformed-secret" not in caplog.text
    assert not any(record.exc_info for record in caplog.records)


async def test_handle_launch_attributes_spawn_failure_to_host(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """A spawn OSError (e.g. a full disk) is a host fault, not an unattributed one."""
    from omnigent.entities.scheduled_task import ScheduledRunLogContext
    from omnigent.host.frames import decode_host_frame, encode_host_frame
    from tests.debug_log_helpers import capture_debug_rows

    host = _make_host_process()

    def _disk_full(*_args: object) -> tuple[subprocess.Popen[bytes], Path]:
        raise OSError(errno.ENOSPC, "No space left on device", str(tmp_path / "runner.log"))

    monkeypatch.setattr(host, "_current_auth_token", lambda **_kwargs: None)
    monkeypatch.setattr(host, "_spawn_runner_proc", _disk_full)
    frame = HostLaunchRunnerFrame(
        request_id="req_disk_full",
        binding_token="token_disk_full",
        workspace=str(tmp_path),
        session_id="session_disk_full",
        scheduled_run=ScheduledRunLogContext(
            task_id="task",
            run_id="run",
            task_workspace_id=0,
            scheduled_at=1000,
            target="connected_host",
            session_mode="new",
        ),
    )

    decoded = decode_host_frame(encode_host_frame(frame))
    assert isinstance(decoded, HostLaunchRunnerFrame)
    with capture_debug_rows("host") as rows:
        with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
            result = await host._handle_launch(decoded)
    row = next(row for row in rows if row["event_name"] == "runner_launch_failed")
    assert row["attributes"]["run_id"] == "run"
    assert row["attributes"]["task_id"] == "task"

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "failed"
    failure = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_launch_failed"
    )
    assert failure.attributes["error_code"] == "runner_spawn_failed"
    assert failure.attributes["error_category"] == "host"
    assert failure.attributes["error_impact"] == "blocking"
    assert failure.attributes["error_phase"] == "runner_launch"


@pytest.mark.parametrize("binding_token", ["token_abc", "", "   "])
@pytest.mark.parametrize(
    ("harness", "selected_pi_version", "harness_ready", "inference_bound"),
    [
        ("codex", None, False, False),
        ("pi-native", None, False, False),
        ("pi-native", (0, 84, 1), False, False),
        ("pi-native", (0, 84, 1), True, False),
        ("pi-native", (0, 84, 1), True, True),
        ("pi-native", (0, 85, 1), False, False),
    ],
)
async def test_handle_launch_refuses_unconfigured_harness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding_token: str,
    harness: str,
    selected_pi_version: tuple[int, int, int] | None,
    harness_ready: bool,
    inference_bound: bool,
) -> None:
    """
    Verify _handle_launch refuses to spawn when the frame's harness is
    not configured, with the structured error_code and a message that
    names the harness, the host, and the `omni setup` fix.

    If this regresses, an unconfigured launch spawns a runner whose
    first turn dies inside the executor — the exact dead-session UX
    this check exists to prevent — and the server's 412 mapping (keyed
    on error_code) never fires.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    # Patch the symbol connect.py imported, with the real function's
    # signature; the workspace exists so ONLY the harness check can fail.
    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        lambda harness: harness_ready,
    )

    if selected_pi_version is not None:
        monkeypatch.setattr(
            host, "_spawn_runner_proc", Mock(side_effect=AssertionError("Pi must not spawn"))
        )
        monkeypatch.setattr(
            "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/selected/pi"
        )
        monkeypatch.setattr(
            "omnigent.harnesses.pi_native.main.pi_version",
            lambda _executable: selected_pi_version,
        )
    elif harness == "pi-native":

        def missing_pi() -> str:
            raise click.ClickException("Pi is not installed")

        monkeypatch.setattr("omnigent.harnesses.pi_native.main.resolve_pi_executable", missing_pi)

    inference_config = None
    if inference_bound:
        monkeypatch.setattr(
            "omnigent.onboarding.harness_install.missing_harness_cli",
            lambda _harness, _timeout=None: None,
        )
        inference_config = {
            "providers": {"test": {}},
            "inference": {"harnesses": {harness: {"provider": "test"}}},
        }
    frame = HostLaunchRunnerFrame(
        request_id="req_unconfigured",
        binding_token=binding_token,
        workspace=str(workspace),
        harness=harness,
        inference_config=inference_config,
    )
    result = await host._handle_launch(frame)

    assert isinstance(result, HostLaunchRunnerResultFrame)
    assert result.status == "failed"
    # The structured code is what the server's 412 mapping keys on.
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    # The message is shown verbatim to the user — it must name the
    # harness, the host, and the remediation command.
    if selected_pi_version == (0, 84, 1):
        assert "installed Pi CLI (0.84.1)" in (result.error or "")
        assert "Upgrade with:" in (result.error or "")
    else:
        assert repr(harness) in (result.error or "")
        assert "test-laptop" in (result.error or "")
        assert "omni setup" in (result.error or "")
    assert result.runner_id is None
    # No runner subprocess may exist after a refusal.
    assert host._runners == {}


async def test_handle_launch_does_not_ask_to_install_a_resolvable_pi_that_never_answers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Pi launcher on PATH that hangs on ``--version`` must not be called uninstalled."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    launcher = bindir / "pi"
    launcher.write_text("#!/bin/sh\nexit 0\n")
    launcher.chmod(0o755)
    config_home = tmp_path / "config"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        json.dumps(
            {
                "providers": {
                    "work": {
                        "kind": "key",
                        "default": ["anthropic"],
                        "anthropic": {"base_url": "https://api.example.com", "api_key": "sk-test"},
                    }
                }
            }
        )
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("OMNIGENT_PI_PATH", raising=False)
    monkeypatch.delenv("HARNESS_PI_PATH", raising=False)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    original_run = harness_install.run_isolated

    def _unanswered_version(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1:] != ["--version"]:
            return original_run(argv, **kwargs)
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    monkeypatch.setattr(harness_install, "run_isolated", _unanswered_version)
    host = _make_host_process()
    proc = Mock(spec=subprocess.Popen, pid=1234)
    proc.poll.return_value = None
    monkeypatch.setattr(
        host, "_spawn_runner_proc", Mock(return_value=(proc, tmp_path / "runner.log"))
    )
    monkeypatch.setattr(host, "_watch_runner", AsyncMock())
    workspace = tmp_path / "project"
    workspace.mkdir()
    frame = HostLaunchRunnerFrame(
        request_id="req_unanswered_pi",
        binding_token="token_def",
        workspace=str(workspace),
        harness="pi-native",
    )
    result = await host._handle_launch(frame)

    assert "install the CLI" not in (result.error or ""), result.error
    assert result.status == "launched", result.error
    assert result.runner_id is not None


async def test_handle_launch_bound_preflight_waits_only_the_readiness_probe_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bound launch lets an unanswered CLI through within the readiness probe budget."""
    probe_timeouts: list[object] = []
    original_which = shutil.which
    original_run = harness_install.run_isolated

    def _resolve_claude(name: str, *args: object, **kwargs: object) -> str | None:
        return "/usr/bin/claude" if name == "claude" else original_which(name, *args, **kwargs)

    def _unanswered_version(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1:] != ["--version"]:
            return original_run(argv, **kwargs)
        probe_timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))

    host = _make_host_process()
    proc = Mock(spec=subprocess.Popen, pid=1234)
    proc.poll.return_value = None
    monkeypatch.setattr(shutil, "which", _resolve_claude)
    monkeypatch.setattr(harness_install, "run_isolated", _unanswered_version)
    monkeypatch.setattr(host, "_current_auth_token", lambda **_kwargs: None)
    monkeypatch.setattr(
        host, "_spawn_runner_proc", Mock(return_value=(proc, tmp_path / "runner.log"))
    )
    monkeypatch.setattr(host, "_watch_runner", AsyncMock())
    frame = HostLaunchRunnerFrame(
        request_id="req_bound_unanswered",
        binding_token="token_bound",
        workspace=str(tmp_path),
        harness="claude-native",
        inference_config={
            "providers": {
                "work": {
                    "kind": "key",
                    "default": ["anthropic"],
                    "anthropic": {"base_url": "https://api.example.com", "api_key": "sk-test"},
                }
            },
            "inference": {"harnesses": {"claude-native": {"provider": "work"}}},
        },
    )
    result = await host._handle_launch(frame)

    assert result.status == "launched", result.error
    assert probe_timeouts == [READINESS_CLI_PROBE_TIMEOUT_S]


async def test_handle_launch_native_cursor_message_points_at_cursor_installer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A native-Cursor refusal must name the ``cursor-agent`` installer and
    login, not ``omni setup`` — which only configures the SDK ``cursor``
    harness and never installs the ``cursor-agent`` CLI ``omni cursor`` boots.

    Here ``harness_setup_hint`` is the real function (only the readiness check
    is forced False), so this exercises the connect.py → hint wiring end to end.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        lambda harness: False,
    )

    frame = HostLaunchRunnerFrame(
        request_id="req_cursor_native",
        binding_token="token_abc",
        workspace=str(workspace),
        harness="cursor-native",
    )
    result = await host._handle_launch(frame)

    assert result.status == "failed"
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    message = result.error or ""
    assert "'cursor-native'" in message
    assert "test-laptop" in message
    assert "cursor.com/install" in message
    assert "cursor-agent login" in message
    assert "omni setup" not in message
    assert host._runners == {}


async def test_handle_launch_refusal_names_a_missing_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal for an absent CLI says so, so the user knows the fix."""
    import omnigent._platform as platform

    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(shutil, "which", lambda name, *args, **kwargs: None)
    # An installed CLI in a global install dir must not satisfy the lookup.
    monkeypatch.setattr(platform, "_cli_fallback_dirs", lambda: ())

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_missing_cli",
            binding_token="token_abc",
            workspace=str(workspace),
            harness="claude-native",
        )
    )

    assert result.status == "failed"
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    assert (result.error or "").startswith(
        "harness 'claude-native' is not configured on host 'test-laptop' (claude was not found) — "
    ), result.error
    assert host._runners == {}


@pytest.mark.posix_only  # Windows refuses native harnesses before probing their CLI.
@pytest.mark.parametrize("launch_probe", ["hangs", "in-range"])
async def test_handle_launch_refusal_reads_only_its_own_cli_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    launch_probe: str,
) -> None:
    """A CLI without its credential is refused with the usual message, from one probe.

    The launch's ``--version`` hangs, leaving the version unknown, or prints a
    supported version. Either way the CLI isn't named as the cause, even though
    a background readiness probe of the same CLI fails while the launch checks
    the credential.
    """
    import contextvars

    import omnigent.onboarding.gemini_auth as gemini_auth

    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    agy = tmp_path / "agy"
    agy.write_text("")
    spec = harness_install.required_cli_for_harness("antigravity-native")
    assert spec is not None and spec.min_version is not None
    probe_timeouts: list[object] = []
    background_verdicts: list[object] = []
    in_background = False

    def _run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal in_background
        if argv[-1] == "models":  # agy's login status: not signed in
            # Meanwhile the host's background readiness check, outside the
            # launch, probes the same CLI and the probe fails.
            harness_install.invalidate_harness_probe_caches()
            in_background = True
            try:
                background_verdicts.append(
                    contextvars.Context().run(
                        harness_install.missing_harness_cli, "antigravity-native"
                    )
                )
            finally:
                in_background = False
            return subprocess.CompletedProcess(argv, 1, "", "")
        if argv[1:] != ["--version"]:
            raise AssertionError(f"unexpected subprocess: {argv!r}")
        if in_background:
            return subprocess.CompletedProcess(argv, 1, "", "")
        probe_timeouts.append(kwargs.get("timeout"))
        if launch_probe == "hangs":
            raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
        return subprocess.CompletedProcess(argv, 0, f"{spec.min_version}\n", "")

    monkeypatch.setattr(
        shutil, "which", lambda name, *args, **kwargs: str(agy) if name == "agy" else None
    )
    monkeypatch.setattr(harness_install, "run_isolated", _run)
    monkeypatch.setattr(harness_install, "_VERSION_PROBE_CACHE", {})
    # No Gemini credential from the environment, config or a login.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(gemini_auth, "GEMINI_OAUTH_CRED_PATHS", (tmp_path / "oauth_creds.json",))

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_cli_without_credential",
            binding_token="token_abc",
            workspace=str(workspace),
            harness="antigravity-native",
        )
    )

    assert result.status == "failed"
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    assert (result.error or "").startswith(
        "harness 'antigravity-native' is not configured on host 'test-laptop' — "
    ), result.error
    assert probe_timeouts == [READINESS_CLI_PROBE_TIMEOUT_S]
    assert background_verdicts == [spec]
    assert host._runners == {}


@pytest.mark.posix_only  # Windows refuses native harnesses before probing their CLI.
async def test_handle_launch_refusal_names_its_own_outdated_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal names the outdated CLI that the launch's readiness check probed.

    The probe and the reason each run in a worker thread, so the launch's probe
    scope must reach both.
    """
    from omnigent.host import connect as connect_module

    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    claude = tmp_path / "claude"
    claude.write_text("")
    spec = harness_install.required_cli_for_harness("claude-native")
    assert spec is not None and spec.min_version is not None
    threads: list[int] = []
    unusable_reason = connect_module.harness_cli_unusable_reason

    def _outdated_version(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if argv[1:] != ["--version"]:
            raise AssertionError(f"unexpected subprocess: {argv!r}")
        threads.append(threading.get_ident())
        return subprocess.CompletedProcess(argv, 0, "0.0.1 (Claude Code)\n", "")

    def _reason(harness: str) -> str | None:
        threads.append(threading.get_ident())
        return unusable_reason(harness)

    monkeypatch.setattr(
        shutil, "which", lambda name, *args, **kwargs: str(claude) if name == "claude" else None
    )
    monkeypatch.setattr(harness_install, "run_isolated", _outdated_version)
    monkeypatch.setattr(harness_install, "_VERSION_PROBE_CACHE", {})
    monkeypatch.setattr(connect_module, "harness_cli_unusable_reason", _reason)

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_outdated_cli",
            binding_token="token_abc",
            workspace=str(workspace),
            harness="claude-native",
        )
    )

    assert result.status == "failed"
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    assert (result.error or "").startswith(
        "harness 'claude-native' is not configured on host 'test-laptop' "
        f"(claude 0.0.1 is outside the supported range >={spec.min_version}) — "
    ), result.error
    # One probe and one reason, both off the event loop's thread.
    assert len(threads) == 2 and threading.get_ident() not in threads
    assert host._runners == {}


@pytest.mark.parametrize("discovery_pending", [False, True])
@pytest.mark.parametrize(
    ("harness", "pi_version"),
    [
        ("claude-sdk", None),
        ("pi", (0, 84, 2)),
        ("pi-native", (0, 85, 1)),
        ("pi-native", None),
    ],
)
async def test_handle_launch_configured_harness_proceeds_to_spawn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    discovery_pending: bool,
    harness: str,
    pi_version: tuple[int, int, int] | None,
) -> None:
    """
    Verify a configured harness passes the check and the launch
    proceeds to the normal spawn path.

    If this fails with status='failed', the readiness check is
    refusing configured harnesses — every launch on the host would
    break, not just unconfigured ones.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        lambda harness: True,
    )
    if harness in {"pi", "pi-native"}:
        monkeypatch.setattr(
            "omnigent.harnesses.pi_native.main.resolve_pi_executable", lambda: "/selected/pi"
        )
        monkeypatch.setattr(
            "omnigent.harnesses.pi_native.main.pi_version", lambda _executable: pi_version
        )
    if discovery_pending:

        async def _blocked_discovery() -> None:
            await asyncio.Event().wait()

        monkeypatch.setattr(host, "_initialize_capabilities", _blocked_discovery)
        host._start_capability_discovery()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a no-op process so poll() returns None.

        :param args: Command args (ignored — we spawn a real sleep).
        :param kwargs: Popen kwargs (ignored).
        :returns: A real subprocess handle.
        """
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_configured",
        binding_token="token_def",
        workspace=str(workspace),
        harness=harness,
    )
    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await asyncio.wait_for(host._handle_launch(frame), timeout=budget(2.0))

        assert result.status == "launched", (
            f"Configured harness must launch, got {result.status!r}: {result.error}"
        )
        assert result.error_code is None
        if discovery_pending:
            assert host._capability_init_task is not None
            assert not host._capability_init_task.done()
            assert host._configured_harnesses is None
            assert host._gateway_inference is None
    finally:
        _cleanup_host(host)
        if host._capability_init_task is not None:
            await _cancel(host._capability_init_task)


async def test_handle_launch_without_harness_skips_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Verify a launch frame with harness=None (an older server) never
    consults the readiness check — fail open across version skew.

    If the check ran anyway, upgrading hosts before servers would
    break launches for any session whose harness the host considers
    unconfigured, even though the server never asked for the check.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    def _must_not_be_called(harness: str) -> bool:
        """Fail the test if the readiness check runs for harness=None.

        :param harness: The harness the production code passed.
        :returns: Never returns.
        """
        raise AssertionError("harness_is_configured must not be called when frame.harness is None")

    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        _must_not_be_called,
    )

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a no-op process so poll() returns None.

        :param args: Command args (ignored — we spawn a real sleep).
        :param kwargs: Popen kwargs (ignored).
        :returns: A real subprocess handle.
        """
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_no_harness",
        binding_token="token_ghi",
        workspace=str(workspace),
    )
    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(frame)

    assert result.status == "launched"

    # Clean up the spawned sleep process (and its exit watcher).
    _cleanup_host(host)


@pytest.mark.parametrize(
    ("console_error", "log_sink_closed"),
    [
        (None, False),
        (BrokenPipeError(), False),
        (ValueError("closed"), False),
        (BrokenPipeError(), True),
    ],
)
async def test_handle_launch_prints_exact_runner_log_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    console_error: Exception | None,
    log_sink_closed: bool,
) -> None:
    """The launch banner names the exact runner log file, not just the dir.

    A foreground host's terminal shows the lifecycle line, but the runner's
    real output — the agent turn, tracebacks — lands only in the per-runner
    log file. The user needs that precise path to tail it, so the launch
    print must include it. We repoint ``Path.home`` so the log lands under
    tmp (no write to the developer's real ``~/.omnigent``).
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    frame = HostLaunchRunnerFrame(
        request_id="req_log",
        binding_token="tok_log",
        workspace=str(workspace),
        session_id="conv_log",
    )

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a harmless sleep so poll() reports the runner as alive.

        :param args: Command args (ignored — a real sleep is spawned).
        :param kwargs: Popen kwargs (ignored).
        :returns: A real subprocess handle.
        """
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    try:
        with (
            patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen),
            patch("omnigent.host.connect.print", side_effect=console_error, create=True)
            if console_error is not None
            else contextlib.nullcontext(),
            patch("omnigent.host.connect._logger.warning", side_effect=BrokenPipeError())
            if log_sink_closed
            else contextlib.nullcontext(),
        ):
            result = await host._handle_launch(frame)
    finally:
        _cleanup_host(host)

    assert result.status == "launched", result.error
    # Exactly one runner-*.log was created under the runner log dir.
    runner_log_dir = tmp_path / ".omnigent" / "logs" / "runner"
    log_files = list(runner_log_dir.glob("runner-*.log"))
    assert len(log_files) == 1
    if console_error is None:
        out = capsys.readouterr().out
        assert "↑ Runner started:" in out
        assert f"log: ~/.omnigent/logs/runner/{log_files[0].name}" in out
        assert "session: conv_log" in out
    elif not log_sink_closed:
        [record] = [
            row
            for row in caplog.records
            if getattr(row, "event_name", None) == "host_console_write_failed"
        ]
        assert record.attributes["exception_type"] == type(console_error).__name__
        assert record.session_id == "conv_log"
        assert record.attributes["runner_id"] == token_bound_runner_id("tok_log")


class _FakeTunnel:
    """In-memory stand-in for the host's WebSocket tunnel connection.

    Captures frames sent by the host process so tests can assert on
    outbound reports; ``recv`` immediately raises so ``_serve_frames``
    exits after its post-hello work.

    :param sent: Encoded frames sent via ``send``, in order.
    """

    def __init__(self) -> None:
        """Initialize with an empty sent-frame log."""
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        """Record an outbound frame.

        :param data: Encoded frame text.
        """
        self.sent.append(data)

    async def recv(self) -> str:
        """Simulate an immediate disconnect after hello."""
        raise ConnectionError("test disconnect")


class _ConnectionErrorTunnel:
    """Tunnel that returns one server connection error after host.hello."""

    def __init__(self, frame: HostConnectionErrorFrame) -> None:
        self.frame = frame
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        return encode_host_frame(self.frame)


class _RecordingWS:
    """Fake tunnel that records frames the readiness loop sends.

    The readiness loop (:meth:`HostProcess._harness_readiness_loop`) only ever
    calls ``send``; ``first_send`` lets a test await the first update frame
    deterministically instead of sleeping for a fixed interval.
    """

    def __init__(self) -> None:
        """Initialize the frame log and first-send signal."""
        self.sent: list[str] = []
        self.first_send = asyncio.Event()

    async def send(self, data: str) -> None:
        """Record an outbound frame and signal the first send.

        :param data: Encoded frame text.
        """
        self.sent.append(data)
        self.first_send.set()


class _BlockingTunnel:
    """Fake tunnel that records sends and parks the receive loop."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.first_send = asyncio.Event()
        self.second_send = asyncio.Event()
        self.disconnect = asyncio.Event()

    async def send(self, data: str) -> None:
        self.sent.append(data)
        if len(self.sent) == 1:
            self.first_send.set()
        elif len(self.sent) == 2:
            self.second_send.set()

    async def recv(self) -> str:
        await self.disconnect.wait()
        raise ConnectionError("test disconnect")


async def _cancel(task: asyncio.Task[None]) -> None:
    """Cancel *task* and await its unwinding, swallowing the cancellation."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def test_unavailable_harness_quick_probe_is_ttl_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    """The quick probe resolves each unavailable harness once per TTL.

    The readiness loop wakes every 5s; re-probing every unavailable
    harness with a full shutil.which PATH scan on each wakeup burns a
    sustained CPU core on hosts where each PATH stat is expensive. Within
    the TTL the cached verdict serves the cadence; expiry re-probes so a
    new install still surfaces.
    """
    from omnigent.host import connect as connect_mod

    calls: list[str] = []
    monkeypatch.setattr(connect_mod, "harness_is_configured", lambda h: calls.append(h) or False)
    connect_mod._invalidate_quick_probe_cache()
    try:
        previous = {"goose-native": False, "qwen-native": False}

        # Burst of quick probes well inside the TTL.
        for _ in range(12):
            assert connect_mod._unavailable_harness_became_ready(previous) is False
        # Each harness resolved exactly ONCE — the cadence served from cache.
        assert sorted(calls) == ["goose-native", "qwen-native"]

        # A harness that becomes configured is seen once the verdict expires.
        monkeypatch.setattr(connect_mod, "harness_is_configured", lambda h: h == "goose-native")
        monkeypatch.setattr(connect_mod, "HARNESS_READINESS_QUICK_PROBE_CACHE_TTL_S", 0.0)
        assert connect_mod._unavailable_harness_became_ready(previous) is True
    finally:
        connect_mod._invalidate_quick_probe_cache()
        monkeypatch.undo()


def test_quick_probe_cache_survives_configured_flip_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Within the TTL a cached miss is authoritative — an external install
    surfaces on the next expiry, not the next 5s tick."""
    from omnigent.host import connect as connect_mod

    state = {"configured": False}
    monkeypatch.setattr(connect_mod, "harness_is_configured", lambda _h: state["configured"])
    connect_mod._invalidate_quick_probe_cache()
    try:
        assert connect_mod._unavailable_harness_became_ready({"goose-native": False}) is False
        state["configured"] = True
        # Still inside the TTL: cached miss wins.
        assert connect_mod._unavailable_harness_became_ready({"goose-native": False}) is False
        # Expiry re-probes and sees the install.
        monkeypatch.setattr(connect_mod, "HARNESS_READINESS_QUICK_PROBE_CACHE_TTL_S", 0.0)
        assert connect_mod._unavailable_harness_became_ready({"goose-native": False}) is True
    finally:
        connect_mod._invalidate_quick_probe_cache()


def _write_fake_tmux(directory: Path, version_line: str) -> None:
    """Write an executable ``tmux`` that answers ``tmux -V`` with *version_line*."""
    directory.mkdir(parents=True, exist_ok=True)
    tmux = directory / "tmux"
    tmux.write_text(f"#!/bin/sh\necho {shlex.quote(version_line)}\n")
    tmux.chmod(0o755)


async def test_live_host_real_readiness_map_recovers_after_tmux_install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The periodic full refresh flips a native harness once tmux appears on PATH."""
    import omnigent._platform as platform

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    devin = bin_dir / "devin"
    devin.write_text("#!/bin/sh\necho 'devin 1.0.0'\n")
    devin.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(platform, "_cli_fallback_dirs", lambda: ())
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S", 0.01)
    host = _make_host_process()
    host._configured_harnesses = await host._probe_configured_harnesses(startup=False)
    assert host._configured_harnesses is not None
    assert host._configured_harnesses["devin-native"] == "tmux-unavailable"
    host._harness_accounts = {}
    host._gateway_inference = {}
    ws = _RecordingWS()

    _write_fake_tmux(bin_dir, "tmux 3.4")
    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), timeout=10.0)
    finally:
        await _cancel(task)

    refresh = decode_host_frame(ws.sent[0])
    assert isinstance(refresh, HostHarnessReadinessFrame)
    assert refresh.configured_harnesses["devin-native"] is True
    _cleanup_host(host)


# What a server without the tmux_readiness capability decodes; its live readiness
# decoder rejects the whole frame for any other state.
_PRE_TMUX_SERVER_READINESS = (True, False, "binary-missing", "needs-auth", "version-too-low")


@pytest.mark.parametrize(
    ("server_capabilities", "expected_native"),
    [(frozenset(), True), (frozenset({SERVER_CAP_TMUX_READINESS}), "tmux-unavailable")],
    ids=["older-server", "tmux-aware-server"],
)
async def test_live_readiness_matches_server_vocabulary(
    monkeypatch: pytest.MonkeyPatch,
    server_capabilities: frozenset[str],
    expected_native: bool | str,
) -> None:
    """An older server still gets an unrelated harness's update instead of a rejected frame."""
    readiness = iter(({"codex": True, "devin-native": "tmux-unavailable"},))
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", lambda: next(readiness))
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S", 0.01)
    host = _make_host_process()
    host._server_capabilities = server_capabilities
    host._configured_harnesses = {"codex": "needs-auth", "devin-native": "tmux-unavailable"}
    host._harness_accounts = {}
    host._gateway_inference = {}
    ws = _RecordingWS()

    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), timeout=2.0)
    finally:
        await _cancel(task)

    sent = json.loads(ws.sent[0])["configured_harnesses"]
    assert sent == {"codex": True, "devin-native": expected_native}
    if not server_capabilities:
        assert all(value in _PRE_TMUX_SERVER_READINESS for value in sent.values())
    _cleanup_host(host)


@pytest.mark.parametrize(
    ("advertise", "expected_native"),
    [(False, True), (True, "tmux-unavailable")],
    ids=["no-capability-header", "capability-header"],
)
async def test_hello_readiness_follows_upgrade_capability_header(
    monkeypatch: pytest.MonkeyPatch,
    advertise: bool,
    expected_native: bool | str,
) -> None:
    """The host reads the server's upgrade header before encoding its hello."""
    from websockets.asyncio.server import serve

    received: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    def _process_response(_connection: object, _request: object, response: Response) -> Response:
        if advertise:
            response.headers[SERVER_CAPABILITIES_HEADER] = SERVER_CAP_TMUX_READINESS
        return response

    async def _handler(ws: object) -> None:
        received.set_result(await ws.recv())  # type: ignore[attr-defined]
        await ws.wait_closed()  # type: ignore[attr-defined]

    async with serve(_handler, "127.0.0.1", 0, process_response=_process_response) as server:
        port = server.sockets[0].getsockname()[1]
        host = HostProcess(
            identity=HostIdentity(host_id="host_test_connect", name="test-laptop"),
            server_url=f"http://127.0.0.1:{port}",
        )
        host._configured_harnesses = {"devin-native": "tmux-unavailable", "claude-sdk": True}
        monkeypatch.setattr(host, "_build_connect_headers", dict)
        monkeypatch.setattr(host, "_initialize_capabilities", AsyncMock())
        monkeypatch.setattr(host, "_ensure_owner_user_id", AsyncMock())
        connect_task = asyncio.create_task(host._connect_and_serve())
        try:
            hello = json.loads(await asyncio.wait_for(received, timeout=5.0))
        finally:
            connect_task.cancel()
            with contextlib.suppress(BaseException):
                await connect_task
            _cleanup_host(host)

    assert hello["configured_harnesses"] == {"devin-native": expected_native, "claude-sdk": True}


async def test_live_host_refreshes_harness_readiness_without_reconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A setup completed after connect pushes a replacement readiness frame.

    The refresh now runs in :meth:`HostProcess._harness_readiness_loop`, off the
    receive loop, so a slow probe can never stall the tunnel keepalive.
    """
    readiness = iter(({"pi": True},))
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", lambda: {"codex": True})
    monkeypatch.setattr(
        "omnigent.host.connect.configured_harness_map",
        lambda: next(readiness),
    )
    monkeypatch.setattr(
        "omnigent.host.connect.harness_is_configured",
        lambda harness: harness == "pi",
    )
    monkeypatch.setattr(
        "omnigent.host.connect.HARNESS_READINESS_REFRESH_INTERVAL_S",
        0.01,
    )
    host = _make_host_process()
    host._configured_harnesses = {"pi": False}
    host._harness_accounts = {}
    host._gateway_inference = {"codex": True}
    ws = _RecordingWS()

    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), timeout=2.0)
    finally:
        await _cancel(task)

    assert len(ws.sent) == 1
    refresh = decode_host_frame(ws.sent[0])
    assert isinstance(refresh, HostHarnessReadinessFrame)
    assert refresh.configured_harnesses == {"pi": True}
    _cleanup_host(host)


async def test_live_host_full_refresh_detects_auth_completion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The full-refresh fallback catches readiness changes beyond binary installs."""
    readiness = iter(({"codex": True},))
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", lambda: {"codex": True})
    monkeypatch.setattr(
        "omnigent.host.connect.configured_harness_map",
        lambda: next(readiness),
    )
    monkeypatch.setattr(
        "omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S",
        0.01,
    )
    host = _make_host_process()
    host._configured_harnesses = {"codex": "needs-auth"}
    host._harness_accounts = {}
    host._gateway_inference = {"codex": True}
    ws = _RecordingWS()

    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), timeout=2.0)
    finally:
        await _cancel(task)

    assert len(ws.sent) == 1
    refresh = decode_host_frame(ws.sent[0])
    assert isinstance(refresh, HostHarnessReadinessFrame)
    assert refresh.configured_harnesses == {"codex": True}
    _cleanup_host(host)


async def test_live_host_does_not_repeat_unchanged_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A periodic full refresh sends nothing when the readiness map is unchanged."""
    calls = {"n": 0}

    def _unchanged_map() -> dict[str, str]:
        calls["n"] += 1
        return {"codex": "needs-auth"}

    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", _unchanged_map)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", lambda: {"codex": True})
    monkeypatch.setattr(
        "omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S",
        0.01,
    )
    host = _make_host_process()
    host._configured_harnesses = {"codex": "needs-auth"}
    host._harness_accounts = {}
    host._gateway_inference = {"codex": True}
    ws = _RecordingWS()

    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        # Let at least two full refreshes recompute-and-compare before stopping.
        for _ in range(400):
            if calls["n"] >= 2:
                break
            await asyncio.sleep(0.005)
    finally:
        await _cancel(task)

    assert calls["n"] >= 2
    assert ws.sent == []
    _cleanup_host(host)


async def test_live_host_repushes_when_only_gateway_inference_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gateway-inference flip alone must reach the server, readiness unchanged."""
    gateway = iter(({"codex": False}, {"codex": True}))
    monkeypatch.setattr(
        "omnigent.host.connect.configured_harness_map",
        lambda: {"codex": True},
    )
    monkeypatch.setattr(
        "omnigent.host.connect.gateway_inference_map",
        lambda: next(gateway, {"codex": True}),
    )
    monkeypatch.setattr(
        "omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S",
        0.01,
    )
    host = _make_host_process()
    host._configured_harnesses = {"codex": True}
    host._harness_accounts = {}
    host._gateway_inference = {"codex": False}
    ws = _RecordingWS()

    task = asyncio.create_task(host._harness_readiness_loop(ws))
    try:
        await asyncio.wait_for(ws.first_send.wait(), timeout=2.0)
    finally:
        await _cancel(task)

    assert len(ws.sent) == 1
    refresh = decode_host_frame(ws.sent[0])
    assert isinstance(refresh, HostHarnessReadinessFrame)
    assert refresh.configured_harnesses == {"codex": True}
    assert refresh.gateway_inference == {"codex": True}
    _cleanup_host(host)


async def test_handle_launch_immediate_exit_reports_exit_code_and_log_tail(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """An immediate runner death fails the launch with the actual cause.

    Before this, the daemon answered only "runner exited immediately
    with code N" — the real error (a traceback, a missing module)
    stayed in a log file on the host. The launch failure must now
    carry the exit code, the log path, and the log tail so the server
    can surface the cause to the user verbatim.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a process that writes to the real captured log and dies.

        Passes through the production-opened log handles so the error
        output lands exactly where the daemon will read the tail from,
        and waits for exit so ``poll()`` reports the death immediately.

        :param args: Command args (ignored — a failing sh is spawned).
        :param kwargs: Popen kwargs from production, including the log
            file handles.
        :returns: A finished subprocess handle with returncode 7.
        """
        proc = original_popen(
            ["sh", "-c", "echo 'RuntimeError: boom-traceback' >&2; exit 7"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )
        proc.wait()
        return proc

    frame = HostLaunchRunnerFrame(
        request_id="req_dead",
        binding_token="tok_dead",
        workspace=str(workspace),
    )
    with (
        caplog.at_level(logging.WARNING, logger="omnigent.host.connect"),
        patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen),
    ):
        result = await host._handle_launch(frame)

    assert result.status == "failed"
    error = result.error or ""
    # The exit code identifies the failure class without log-reading.
    assert "code 7" in error
    # The log path lets the user fetch the full log on the host.
    assert "~/.omnigent/logs/runner/runner-" in error
    # The tail carries the actual cause — the whole point of the report.
    assert "RuntimeError: boom-traceback" in error
    # Host lifecycle output names the failure and log location but must not
    # duplicate arbitrary runner output into the daemon log or foreground.
    assert "runner process exited with code 7" in caplog.text
    assert "RuntimeError: boom-traceback" not in caplog.text
    failure = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_launch_failed"
    )
    # The runner itself died, unlike a host-side spawn failure.
    assert failure.attributes["error_category"] == "runner"
    assert failure.attributes["error_impact"] == "blocking"
    assert failure.attributes["error_phase"] == "runner_launch"
    output = capsys.readouterr().out
    assert "Runner launch failed" in output
    assert "runner process exited with code 7" in output
    assert "RuntimeError: boom-traceback" not in output
    assert maintenance_reasons == ["runner_launch_failed"]


@pytest.mark.parametrize(
    "marker_state", ["connected", "not_connected", "unavailable", "unreadable"]
)
async def test_watch_runner_reports_unexpected_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    marker_state: str,
) -> None:
    """A runner that dies after launch is reported via host.runner_exited.

    This is the launch-succeeded-then-crashed path (auth rejection, bad
    env, import error) — the daemon already told the server "launched",
    so only the watcher can carry the cause. Without the report, the
    client polls its full timeout and the user is sent to a log
    directory on the host.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    from omnigent.entities.scheduled_task import ScheduledRunLogContext
    from tests.debug_log_helpers import capture_debug_rows

    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    tunnel = _FakeTunnel()
    host._ws = tunnel  # type: ignore[assignment] — duck-typed send
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a runner that lives briefly, logs a cause, then dies.

        The initial sleep keeps ``poll()`` None at launch time so the
        launch itself succeeds; the process then writes the cause to
        the production log handles and exits 3.

        :param args: Command args (ignored).
        :param kwargs: Popen kwargs from production, including the log
            file handles.
        :returns: A live subprocess handle.
        """
        return original_popen(
            ["sh", "-c", "echo 'tunnel rejected: crash-cause' >&2; sleep 0.2; exit 3"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_watch",
        binding_token="tok_watch",
        workspace=str(workspace),
        session_id="watched-session",
        scheduled_run=ScheduledRunLogContext(
            task_id="task-A",
            run_id="A",
            task_workspace_id=0,
            scheduled_at=1000,
            target="connected_host",
            session_mode="continue",
        ),
    )
    with capture_debug_rows("host") as rows:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error

        handle = host._runners[token_bound_runner_id("tok_watch")]
        assert handle.connect_marker is not None
        if marker_state == "connected":
            handle.connect_marker.touch()
        elif marker_state == "unavailable":
            handle.connect_marker = None
        elif marker_state == "unreadable":
            handle.connect_marker = SimpleNamespace(  # type: ignore[assignment]
                exists=Mock(side_effect=[OSError("marker unavailable"), False])
            )

        # Wait for the watcher to observe the death and send its report.
        await asyncio.wait_for(asyncio.gather(*host._watcher_tasks), timeout=5.0)

    # Exactly one report; a second would double-record server-side.
    assert len(tunnel.sent) == 1
    report = decode_host_frame(tunnel.sent[0])
    assert isinstance(report, HostRunnerExitedFrame)
    assert report.runner_id == token_bound_runner_id("tok_watch")
    # The report carries the exit code and the log tail with the cause.
    assert "code 3" in report.error
    assert "tunnel rejected: crash-cause" in report.error
    expected = {"connected": True, "not_connected": False}.get(marker_state)
    assert report.had_connected is expected
    assert maintenance_reasons == ["runner_exited"]

    [spawned] = [row for row in rows if row["event_name"] == "runner_spawned"]
    assert spawned["attributes"]["run_id"] == "A"
    [died] = [row for row in rows if row["event_name"] == "runner_died"]
    assert died["session_id"] == "watched-session"
    assert died["attributes"]["runner_id"] == report.runner_id
    assert died["hostname"] == spawned["hostname"]
    assert died["hostname"]
    if marker_state == "not_connected":
        assert died["attributes"]["run_id"] == "A"
        assert died["attributes"]["task_id"] == "task-A"
    else:
        assert "run_id" not in died["attributes"]
        assert "task_id" not in died["attributes"]


@pytest.mark.parametrize("connected", [False, True])
async def test_watch_runner_reports_refused_credentials_as_sign_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    connected: bool,
) -> None:
    """A runner refused on credentials before connecting asks for a new sign-in.

    The exit is a setup problem the person must fix, so it is categorized as
    config at launch; any other exit stays a runner fault. When the server also
    refuses the host's own bearer, the host drops its tunnel to go offline.
    """
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR
    from omnigent.runner.identity import RUNNER_AUTH_REJECTED_EXIT_CODE

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_SETTLE_S", 0.0)
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    checks: list[httpx.Request] = []

    def _refuse(_transport: object, request: httpx.Request) -> httpx.Response:
        checks.append(request)
        return httpx.Response(401, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    host = _make_host_process()
    host._auth_token_factory = lambda: "warm-host-token"
    host._auth_token_factory_resolved = True
    tunnel = _FakeTunnel()
    tunnel.transport = Mock()  # type: ignore[attr-defined]
    host._ws = tunnel  # type: ignore[assignment] — duck-typed send
    workspace = tmp_path / "project"
    workspace.mkdir()
    original_popen = subprocess.Popen
    script = (
        f"echo 'tunnel rejected (HTTP 401)' >&2; sleep 0.2; exit {RUNNER_AUTH_REJECTED_EXIT_CODE}"
    )

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a runner that exits with the credential-rejection code."""
        return original_popen(
            ["sh", "-c", script],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_auth", binding_token="tok_auth", workspace=str(workspace)
    )
    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(frame)
    assert result.status == "launched", result.error
    handle = host._runners[token_bound_runner_id("tok_auth")]
    assert handle.connect_marker is not None
    if connected:
        handle.connect_marker.touch()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await asyncio.wait_for(asyncio.gather(*host._watcher_tasks), timeout=5.0)

    [report] = [decode_host_frame(sent) for sent in tunnel.sent]
    assert isinstance(report, HostRunnerExitedFrame)
    died = next(
        record for record in caplog.records if getattr(record, "event_name", None) == "runner_died"
    )
    assert "tunnel rejected (HTTP 401)" in report.error
    if connected:
        assert not report.error.startswith("The server rejected")
        assert died.attributes["error_category"] == "runner"
        assert died.attributes["error_phase"] == "unknown"
        assert checks == []
        tunnel.transport.abort.assert_not_called()  # type: ignore[attr-defined]
    else:
        assert report.error.startswith("The server rejected this host's credentials")
        assert " login " in report.error
        assert died.attributes["error_category"] == "config"
        assert died.attributes["error_phase"] == "runner_launch"
        [check] = checks
        assert (check.method, check.url.path) == ("GET", "/v1/me")
        assert check.headers["Authorization"] == "Bearer warm-host-token"
        tunnel.transport.abort.assert_called_once_with()  # type: ignore[attr-defined]
        assert host._auth_token_factory is None
        assert host._auth_token_factory_resolved is False


# Response classification is covered by the _is_login_redirect_or_unauthorized matrix.
@pytest.mark.parametrize(
    ("reply", "drops_tunnel"),
    [
        (401, True),
        ("login_redirect", True),
        (200, False),
        (404, False),
        ("network_error", False),
    ],
)
async def test_host_drops_tunnel_only_when_server_refuses_its_credentials(
    monkeypatch: pytest.MonkeyPatch, reply: int | str, drops_tunnel: bool
) -> None:
    """Only an authentication refusal drops the tunnel; other outcomes keep it."""
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_SETTLE_S", 0.0)

    def _reply(_transport: object, request: httpx.Request) -> httpx.Response:
        if reply == "network_error":
            raise httpx.ConnectError("unreachable", request=request)
        if reply == "login_redirect":
            location = "/oidc/oauth2/v2.0/authorize"
            return httpx.Response(302, headers={"location": location}, request=request)
        return httpx.Response(int(reply), request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _reply)
    host = _host()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    transport = Mock()
    tunnel = SimpleNamespace(transport=transport)
    host._ws = tunnel  # type: ignore[assignment]

    await host._drop_tunnel_if_credentials_rejected()

    assert transport.abort.called is drops_tunnel
    assert host._auth_token_factory_resolved is not drops_tunnel
    assert host._credentials_rejected_ws is (tunnel if drops_tunnel else None)
    assert host._credential_check_running is False


async def test_rejected_tunnel_refuses_launches_until_starting_runners_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tunnel whose bearer the server rejects refuses launches before it drops.

    It stays up while a runner is still starting, so that runner's exit report and
    the refusal of any relaunch reach the server; a reconnected tunnel launches again.
    """
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    settle_s = 0.05
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_SETTLE_S", settle_s)
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _transport, request: httpx.Response(401, request=request),
    )
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    loop = asyncio.get_running_loop()
    aborted_at: list[float] = []
    transport = Mock()
    transport.abort.side_effect = lambda: aborted_at.append(loop.time())
    check_starting_runners = host._has_starting_runners
    last_starting_check_at = 0.0

    async def _record_starting_checks() -> bool:
        nonlocal last_starting_check_at
        checked_at = loop.time()
        starting = await check_starting_runners()
        if starting:
            last_starting_check_at = checked_at
        return starting

    monkeypatch.setattr(host, "_has_starting_runners", _record_starting_checks)
    rejected_tunnel = SimpleNamespace(transport=transport)
    host._ws = rejected_tunnel  # type: ignore[assignment]
    connected_marker = tmp_path / "connected.marker"
    connected_marker.touch()
    host._runners["runner_connected"] = _RunnerHandle(
        proc=Mock(), log_path=tmp_path / "connected.log", connect_marker=connected_marker
    )
    host._runners["runner_starting"] = _RunnerHandle(
        proc=Mock(),
        log_path=tmp_path / "starting.log",
        connect_marker=tmp_path / "starting.marker",
    )
    frame = HostLaunchRunnerFrame(
        request_id="req_relaunch",
        binding_token="tok_relaunch",
        workspace=str(tmp_path / "gone" / "workspace"),
    )

    drop = asyncio.create_task(host._drop_tunnel_if_credentials_rejected())
    await poll_until_async(
        lambda: host._credentials_rejected_ws is rejected_tunnel, timeout_s=5, interval_s=0.01
    )
    with patch("omnigent.host.connect.subprocess.Popen") as popen:
        refused = await host._handle_launch(frame)
    assert refused.status == "failed"
    assert refused.error is not None
    assert refused.error.startswith("The server rejected this host's credentials")
    assert refused.error_code is None
    popen.assert_not_called()

    await asyncio.sleep(0.2)
    transport.abort.assert_not_called()
    host._runners.pop("runner_starting")
    await asyncio.wait_for(drop, timeout=5)
    transport.abort.assert_called_once_with()
    assert aborted_at[0] - last_starting_check_at >= settle_s

    host._ws = SimpleNamespace(transport=Mock())  # type: ignore[assignment]
    relaunched = await host._handle_launch(frame)
    assert relaunched.error_code == WORKSPACE_MISSING_ERROR_CODE


@pytest.mark.parametrize(
    ("starting", "drain_cap_s", "expected_drop_s"),
    [
        # An unreadable marker counts as connected, so the quiet window ends the drain.
        ("unreadable_marker", 30.0, 0.05),
        ("pending_launch", 0.3, 0.3),
        ("never_connects", 0.3, 0.3),
    ],
)
async def test_rejected_tunnel_drain_always_drops_the_tunnel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    starting: str,
    drain_cap_s: float,
    expected_drop_s: float,
) -> None:
    """The drain drops the tunnel on time when starting work never settles or cannot be read."""
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_SETTLE_S", 0.05)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_DRAIN_CAP_S", drain_cap_s)
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _transport, request: httpx.Response(401, request=request),
    )
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    loop = asyncio.get_running_loop()
    aborted_at: list[float] = []
    transport = Mock()
    transport.abort.side_effect = lambda: aborted_at.append(loop.time())
    host._ws = SimpleNamespace(transport=transport)  # type: ignore[assignment]
    check_starting_runners = host._has_starting_runners
    checked_at: list[float] = []

    async def _record_starting_checks() -> bool:
        checked_at.append(loop.time())
        return await check_starting_runners()

    monkeypatch.setattr(host, "_has_starting_runners", _record_starting_checks)
    marker: Path | Mock = tmp_path / "starting.marker"
    if starting == "unreadable_marker":
        marker = Mock(spec=Path)
        marker.exists.side_effect = PermissionError("denied")
    if starting == "pending_launch":
        host._pending_runner_launches["runner_pending"] = set()
    else:
        host._runners["runner_starting"] = _RunnerHandle(
            proc=Mock(), log_path=tmp_path / "starting.log", connect_marker=marker
        )

    started_at = loop.time()
    await asyncio.wait_for(host._drop_tunnel_if_credentials_rejected(), timeout=5)

    transport.abort.assert_called_once_with()
    assert aborted_at[0] - started_at >= expected_drop_s
    # The drain may overrun by one poll; the slack only absorbs a loaded runner.
    assert aborted_at[0] - checked_at[0] < expected_drop_s + 0.5
    host._ws = SimpleNamespace(transport=Mock())  # type: ignore[assignment]
    frame = HostLaunchRunnerFrame(
        request_id="req_after_drop",
        binding_token="tok_after_drop",
        workspace=str(tmp_path / "gone" / "workspace"),
    )
    relaunched = await host._handle_launch(frame)
    assert relaunched.error_code == WORKSPACE_MISSING_ERROR_CODE


@pytest.mark.parametrize(
    "interruption",
    [RuntimeError("scan failed"), asyncio.CancelledError()],
    ids=["error", "cancelled"],
)
async def test_rejected_tunnel_drain_drops_the_tunnel_when_interrupted(
    monkeypatch: pytest.MonkeyPatch, interruption: BaseException
) -> None:
    """An error or cancellation during the drain still drops the rejected tunnel."""
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr(
        httpx.HTTPTransport,
        "handle_request",
        lambda _transport, request: httpx.Response(401, request=request),
    )
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    transport = Mock()
    host._ws = SimpleNamespace(transport=transport)  # type: ignore[assignment]

    async def _interrupt() -> bool:
        raise interruption

    monkeypatch.setattr(host, "_has_starting_runners", _interrupt)

    with pytest.raises(type(interruption)):
        await host._drop_tunnel_if_credentials_rejected()
    transport.abort.assert_called_once_with()


async def test_credential_check_skips_managed_hosts_overlaps_and_replaced_tunnels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Managed hosts never probe, overlapping exits share one probe, and a new tunnel survives."""
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    host = _host()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    old_transport, new_transport = Mock(), Mock()
    host._ws = SimpleNamespace(transport=old_transport)  # type: ignore[assignment]
    checks: list[httpx.Request] = []
    release = threading.Event()

    def _refuse(_transport: object, request: httpx.Request) -> httpx.Response:
        checks.append(request)
        release.wait(timeout=5)
        return httpx.Response(401, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse)
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "launch-token")
    await host._drop_tunnel_if_credentials_rejected()
    assert checks == []

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR)
    first = asyncio.create_task(host._drop_tunnel_if_credentials_rejected())
    await poll_until_async(lambda: bool(checks), timeout_s=5, interval_s=0.01)
    await host._drop_tunnel_if_credentials_rejected()
    host._ws = SimpleNamespace(transport=new_transport)  # type: ignore[assignment]
    release.set()
    await first

    assert len(checks) == 1
    old_transport.abort.assert_not_called()
    new_transport.abort.assert_not_called()
    assert host._auth_token_factory_resolved is True


@pytest.mark.parametrize(
    ("replies", "drops_tunnel"),
    [([401, 401], True), ([401, 200], False), ([200, 200], False)],
)
async def test_idle_credential_probe_drops_a_tunnel_only_on_a_confirmed_refusal(
    monkeypatch: pytest.MonkeyPatch, replies: list[int], drops_tunnel: bool
) -> None:
    """An idle host goes offline when the server keeps refusing its credentials."""
    import httpx

    from omnigent.host.identity import HOST_TOKEN_ENV_VAR

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setattr("omnigent.host.connect._REJECTED_TUNNEL_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._CREDENTIAL_PROBE_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._CREDENTIAL_PROBE_RECHECK_S", 0.0)
    pending = list(replies)
    checks: list[str] = []

    def _reply(_transport: object, request: httpx.Request) -> httpx.Response:
        checks.append(request.url.path)
        return httpx.Response(pending.pop(0) if pending else 200, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _reply)
    host = _host()
    host._auth_token_factory = lambda: "host-token"
    host._auth_token_factory_resolved = True
    transport = Mock()
    host._ws = SimpleNamespace(transport=transport)  # type: ignore[assignment]

    probe = asyncio.create_task(host._credential_probe_loop())
    try:
        await poll_until_async(lambda: len(checks) > len(replies), timeout_s=5, interval_s=0.01)
    finally:
        probe.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await probe

    assert set(checks) == {"/v1/me"}
    assert transport.abort.called is drops_tunnel


def test_runner_exit_error_redacts_credential_values(tmp_path: Path) -> None:
    """Redact credentials before exit reports reach the server or SPA."""
    log = tmp_path / "runner-x.log"
    log.write_text(
        "boot: starting\n"
        "OPENAI_API_KEY=sk-live-abc123\n"
        "authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig\n"
        "using ghp_0123456789abcdef0123456789abcdef\n"
        "tunnel rejected: bad frame\n",
        encoding="utf-8",
    )

    error = _runner_exit_error(3, log)

    assert "sk-live-abc123" not in error
    assert "eyJhbGciOiJIUzI1NiJ9" not in error
    # Standalone provider-shaped tokens are masked even without a key label.
    assert "ghp_0123456789abcdef0123456789abcdef" not in error
    assert "OPENAI_API_KEY=[REDACTED]" in error
    # Keep the diagnostic cause.
    assert "tunnel rejected: bad frame" in error
    assert "code 3" in error


@pytest.mark.parametrize("console_closed", [False, True])
async def test_watch_runner_silent_on_intentional_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    console_closed: bool,
) -> None:
    """A host.stop_runner termination is NOT reported as a crash.

    ``_handle_stop`` pops the handle before terminating; the watcher
    must read that as intentional and send nothing. A false report
    here would attach a scary "runner process exited" error to every
    cleanly stopped session.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    tunnel = _FakeTunnel()
    host._ws = tunnel  # type: ignore[assignment] — duck-typed send
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a long-lived stand-in runner.

        :param args: Command args (ignored).
        :param kwargs: Popen kwargs (ignored beyond stdio defaults).
        :returns: A live subprocess handle.
        """
        return original_popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    launch = HostLaunchRunnerFrame(
        request_id="req_stop",
        binding_token="tok_stop",
        workspace=str(workspace),
    )
    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(launch)
    assert result.status == "launched", result.error

    runner_id = token_bound_runner_id("tok_stop")
    with (
        patch("omnigent.host.connect.print", side_effect=BrokenPipeError(), create=True)
        if console_closed
        else contextlib.nullcontext()
    ):
        stop_result = await host._handle_stop(
            HostStopRunnerFrame(request_id="req_stop_2", runner_id=runner_id)
        )
    assert stop_result.status == "stopped"

    # Let the watcher observe the (intentional) death and finish.
    await asyncio.wait_for(asyncio.gather(*host._watcher_tasks), timeout=5.0)

    # No runner_exited report and nothing parked for a reconnect —
    # either would mark a clean stop as a crash.
    assert tunnel.sent == []
    assert host._unreported_exits == {}
    assert maintenance_reasons == ["runner_stopped"]


async def test_watch_runner_silent_on_clean_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runner that exits cleanly (code 0) is NOT reported as a crash.

    The runner-level idle reaper shuts an inactive runner down with a graceful
    (exit-code-0) self-exit while it is still tracked in ``self._runners``
    (unlike a ``host.stop_runner``, which pops the handle first). The watcher
    must treat a zero exit code as a clean shutdown and send nothing — a false
    ``host.runner_exited`` here would attach a scary "runner process exited"
    error to a session the user only has to message to reactivate. A non-zero
    exit is still a crash and is covered by
    ``test_watch_runner_reports_unexpected_exit``.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    tunnel = _FakeTunnel()
    host._ws = tunnel  # type: ignore[assignment] — duck-typed send
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a runner that lives briefly, then exits 0 (graceful).

        The initial sleep keeps ``poll()`` None at launch time so the launch
        succeeds; the process then exits cleanly, mimicking an idle-reaper
        shutdown while the handle is still tracked.

        :param args: Command args (ignored).
        :param kwargs: Popen kwargs from production, including log handles.
        :returns: A live subprocess handle.
        """
        return original_popen(
            ["sh", "-c", "sleep 0.2; exit 0"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_clean",
        binding_token="tok_clean",
        workspace=str(workspace),
    )
    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(frame)
    assert result.status == "launched", result.error

    # The runner connected before exiting — the graceful idle-reaper shape.
    marker = host._runners[token_bound_runner_id("tok_clean")].connect_marker
    assert marker is not None
    marker.touch()

    # Let the watcher observe the clean exit and finish.
    await asyncio.wait_for(asyncio.gather(*host._watcher_tasks), timeout=5.0)

    # A clean (code 0) exit after connecting is graceful, not a crash:
    # no report, nothing parked.
    assert tunnel.sent == []
    assert host._unreported_exits == {}
    assert maintenance_reasons == ["runner_exited"]


async def test_watch_runner_reports_clean_exit_before_connect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report a clean pre-connect exit as a failed launch."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    tunnel = _FakeTunnel()
    host._ws = tunnel  # type: ignore[assignment] — duck-typed send
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Exit cleanly before touching the connect marker."""
        return original_popen(
            ["sh", "-c", "echo 'boot aborted: nothing to do' >&2; sleep 0.2; exit 0"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_clean_preconn",
        binding_token="tok_clean_preconn",
        workspace=str(workspace),
    )
    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        result = await host._handle_launch(frame)
    assert result.status == "launched", result.error

    await asyncio.wait_for(asyncio.gather(*host._watcher_tasks), timeout=5.0)

    assert len(tunnel.sent) == 1
    report = decode_host_frame(tunnel.sent[0])
    assert isinstance(report, HostRunnerExitedFrame)
    assert report.runner_id == token_bound_runner_id("tok_clean_preconn")
    assert "code 0" in report.error
    assert "boot aborted: nothing to do" in report.error


async def _wait_for_error_record(
    caplog: pytest.LogCaptureFixture, *, timeout_s: float
) -> list[logging.LogRecord]:
    """Poll captured logs for ERROR records until timeout."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        errors = [r for r in caplog.records if r.levelno == logging.ERROR]
        if errors:
            return errors
        await asyncio.sleep(0.02)
    return [r for r in caplog.records if r.levelno == logging.ERROR]


async def test_connect_watchdog_errors_when_runner_never_connects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log a runner- and session-correlated ERROR for a hung launch."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_CONNECT_DEADLINE_S", 0.05)
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen
    spawned_env: dict[str, str] = {}

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Keep a stand-in runner alive without connecting."""
        spawned_env.update(kwargs.get("env", {}))  # type: ignore[arg-type]
        return original_popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_conn_watch",
        binding_token="tok_conn_watch",
        workspace=str(workspace),
        session_id="conv_conn_watch",
    )
    with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error
        errors = await _wait_for_error_record(caplog, timeout_s=5.0)

    runner_id = token_bound_runner_id("tok_conn_watch")
    # Check the host-to-runner marker handoff.
    handle = host._runners[runner_id]
    assert handle.connect_marker is not None
    assert spawned_env.get(RUNNER_CONNECT_MARKER_ENV_VAR) == str(handle.connect_marker)

    assert errors, "connect watchdog never emitted its ERROR"
    message = errors[0].getMessage()
    assert runner_id in message, message
    assert "conv_conn_watch" in message, message
    assert "never connected" in message, message
    _cleanup_host(host)


async def test_connect_watchdog_errors_on_silent_pre_connect_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log a clean pre-connect exit without waiting for the deadline."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_WATCH_INTERVAL_S", 0.01)
    # A long deadline distinguishes exit-triggered logging from timeout.
    monkeypatch.setattr("omnigent.host.connect._RUNNER_CONNECT_DEADLINE_S", 60.0)
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Exit cleanly before touching the connect marker."""
        return original_popen(
            ["sh", "-c", "sleep 0.2; exit 0"],
            stdin=subprocess.DEVNULL,
            stdout=kwargs["stdout"],
            stderr=kwargs["stderr"],
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_conn_exit0",
        binding_token="tok_conn_exit0",
        workspace=str(workspace),
        session_id="conv_conn_exit0",
    )
    with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error
        errors = await _wait_for_error_record(caplog, timeout_s=5.0)

    assert errors, (
        "a clean pre-connect exit must produce the never-connected ERROR "
        "without waiting out the 60s deadline"
    )
    message = errors[0].getMessage()
    assert token_bound_runner_id("tok_conn_exit0") in message, message
    assert "conv_conn_exit0" in message, message
    assert "never connected" in message, message
    _cleanup_host(host)


async def test_connect_watchdog_silent_when_runner_connects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Suppress the watchdog ERROR after a timely tunnel connect."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_CONNECT_DEADLINE_S", 0.15)
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Keep a stand-in runner alive."""
        return original_popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_conn_ok",
        binding_token="tok_conn_ok",
        workspace=str(workspace),
        session_id="conv_conn_ok",
    )
    with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error

        # Mirror the real tunnel's marker touch.
        handle = host._runners[token_bound_runner_id("tok_conn_ok")]
        assert handle.connect_marker is not None
        handle.connect_marker.touch()

        # Let the deadline pass; the watchdog must stay silent.
        await asyncio.sleep(0.4)

    assert [r for r in caplog.records if r.levelno == logging.ERROR] == []
    _cleanup_host(host)


async def test_connect_watchdog_allows_the_runner_sign_in_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A runner connecting after its allowed sign-in wait is not reported as hung."""
    from omnigent.host import connect as connect_module
    from omnigent.runner.transports.ws_tunnel.serve import _SIGN_IN_PENDING_WAIT_S

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    host = _make_host_process()
    marker = tmp_path / "connected"
    runner_id = "runner_pending_sign_in"
    host._runners[runner_id] = _RunnerHandle(
        proc=Mock(pid=1234),
        log_path=tmp_path / "runner.log",
        connect_marker=marker,
        session_id="conv_pending_sign_in",
    )
    exit_watcher = asyncio.create_task(asyncio.Event().wait())

    async def _connect_after_sign_in(tasks: set[asyncio.Task[None]], *, timeout: float) -> None:
        # Advance the host wait to a connect just after the runner's permitted wait.
        if timeout >= _SIGN_IN_PENDING_WAIT_S + 1:
            marker.touch()

    monkeypatch.setattr(
        connect_module,
        "asyncio",
        SimpleNamespace(**{**vars(asyncio), "wait": _connect_after_sign_in}),
    )
    try:
        with caplog.at_level(logging.ERROR, logger="omnigent.host.connect"):
            await host._watch_runner_connect(runner_id, exit_watcher=exit_watcher)
    finally:
        host._runners.pop(runner_id)
        exit_watcher.cancel()
        await asyncio.gather(exit_watcher, return_exceptions=True)

    assert not [
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_never_connected"
    ]


async def test_connect_watchdog_silent_on_intentional_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Suppress the watchdog ERROR after an intentional stop."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setattr("omnigent.host.connect._RUNNER_CONNECT_DEADLINE_S", 0.2)
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Keep a stand-in runner alive."""
        return original_popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    frame = HostLaunchRunnerFrame(
        request_id="req_conn_stop",
        binding_token="tok_conn_stop",
        workspace=str(workspace),
        session_id="conv_conn_stop",
    )
    with caplog.at_level(logging.INFO, logger="omnigent.host.connect"):
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            result = await host._handle_launch(frame)
        assert result.status == "launched", result.error

        stop_result = await host._handle_stop(
            HostStopRunnerFrame(
                request_id="req_conn_stop_2",
                runner_id=token_bound_runner_id("tok_conn_stop"),
            )
        )
        assert stop_result.status == "stopped"

        # Let the deadline pass; the watchdog must read the pop as intent.
        await asyncio.sleep(0.5)

    assert [r for r in caplog.records if r.levelno == logging.ERROR] == []
    _cleanup_host(host)


@pytest.mark.parametrize("had_connected", [None, False, True])
@pytest.mark.parametrize("send_fails", [False, True])
@pytest.mark.parametrize("console_error", [None, BrokenPipeError, ValueError, OSError])
async def test_unreported_exit_flushes_after_reconnect(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    had_connected: bool | None,
    send_fails: bool,
    console_error: type[Exception] | None,
) -> None:
    """An exit report that raced a disconnect is sent after the next hello.

    A runner can die while the host tunnel is down (server restart,
    network blip). The report parks in ``_unreported_exits`` and must
    flush right after the reconnect hello — otherwise the death is
    never reported and the waiting client polls to its timeout.
    """
    host = _make_host_process()
    if send_fails:
        host._ws = SimpleNamespace(  # type: ignore[assignment]
            send=AsyncMock(side_effect=ConnectionError("tunnel closed"))
        )
    await host._report_runner_exit(
        "runner_parked", "runner process exited with code 1", had_connected=had_connected
    )
    assert "runner_parked" in host._unreported_exits
    tunnel = _FakeTunnel()
    if console_error is not None:
        monkeypatch.setattr(
            "omnigent.host.connect.print", Mock(side_effect=console_error), raising=False
        )

    # _serve_frames sends hello, flushes parked reports, then hits the
    # fake recv's immediate disconnect.
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type] — duck-typed ws

    assert len(tunnel.sent) == 2
    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    report = decode_host_frame(tunnel.sent[1])
    assert isinstance(report, HostRunnerExitedFrame)
    assert report.runner_id == "runner_parked"
    assert report.error == "runner process exited with code 1"
    assert report.had_connected is had_connected
    # The queue drained — a retained entry would re-send on every
    # reconnect forever.
    assert host._unreported_exits == {}


async def test_capability_probe_timeout_preserves_unknown_registration_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The bounded discovery wait preserves the existing degraded registration."""
    host = _make_host_process()
    never = asyncio.Event()

    async def _blocked(*, startup: bool) -> None:
        del startup
        await never.wait()

    monkeypatch.setattr(host, "_probe_configured_harnesses", _blocked)
    monkeypatch.setattr(host, "_probe_gateway_inference", _blocked)
    monkeypatch.setattr("omnigent.host.connect._HOST_CAPABILITY_INIT_TIMEOUT_S", 0.01)

    tunnel = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type]
    assert host._capability_init_task is not None
    await host._capability_init_task

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses is None
    assert hello.gateway_inference is None
    assert host._capabilities_initialized
    assert host._configured_harnesses is None
    assert host._gateway_inference is None
    assert "capability discovery timed out" in capsys.readouterr().err


async def test_completed_capability_discovery_is_included_in_hello(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hello after discovery finished carries both readiness and gateway backing."""
    host = _make_host_process()

    async def _discover() -> None:
        host._configured_harnesses = {"codex-native": True}
        host._gateway_inference = {"codex-native": True}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    host._start_capability_discovery()
    assert host._capability_init_task is not None
    await host._capability_init_task
    tunnel = _BlockingTunnel()
    serve_task = asyncio.create_task(host._serve_frames(tunnel))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(tunnel.first_send.wait(), timeout=1.0)
    finally:
        await _cancel(serve_task)

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert len(tunnel.sent) == 1
    assert hello.configured_harnesses == {"codex-native": True}
    assert hello.gateway_inference == {"codex-native": True}


@pytest.mark.parametrize("serving", [True, False])
async def test_hello_advertises_the_workspace_socket_only_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, serving: bool
) -> None:
    """The server can mint direct-access tokens only for a host that bound the socket."""
    host = _make_host_process()

    async def _discover() -> None:
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    if serving:
        host._workspace_binding = SimpleNamespace(  # type: ignore[assignment]
            path=Path("/tmp/omnigent-workspace-x/workspace.sock"), token_key="key-abc"
        )
    tunnel = _BlockingTunnel()
    serve_task = asyncio.create_task(host._serve_frames(tunnel))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(tunnel.first_send.wait(), timeout=1.0)
    finally:
        await _cancel(serve_task)

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    if serving:
        assert hello.workspace_socket == "/tmp/omnigent-workspace-x/workspace.sock"
        assert hello.workspace_token_key == "key-abc"
    else:
        assert hello.workspace_socket is None
        assert hello.workspace_token_key is None


async def test_workspace_socket_without_its_extra_leaves_the_host_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without `omnigent[workspace-api]` the host binds no workspace socket."""
    monkeypatch.setattr("omnigent.host.workspace_binding.workspace_api_installed", lambda: False)

    assert _make_host_process()._bind_workspace_socket() is None


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")
async def test_installed_workspace_extra_binds_the_socket_without_a_host_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An installed `omnigent[workspace-api]` binds the socket; no host flag gates it."""
    monkeypatch.delenv("OMNIGENT_FEATURES", raising=False)

    binding = _make_host_process()._bind_workspace_socket()

    assert binding is not None
    try:
        # Listening before anything serves it, so an early caller waits instead of failing.
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(binding.path))
        finally:
            client.close()
    finally:
        binding.discard()
    assert not binding.path.parent.exists()


async def test_bound_workspace_socket_is_served_for_this_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The service takes over the socket the hello already named."""
    host = _make_host_process()
    binding = SimpleNamespace(discard=lambda: pytest.fail("a served socket was discarded"))
    host._workspace_binding = binding  # type: ignore[assignment]
    listener = object()
    started_with: list[tuple[str, object]] = []

    async def _start(_reader: object, *, host_id: str, binding: object) -> object:
        started_with.append((host_id, binding))
        return listener

    monkeypatch.setitem(
        sys.modules,
        "omnigent.host.workspace_service",
        SimpleNamespace(start_workspace_socket=_start),
    )

    await host._serve_workspace_socket(binding)  # type: ignore[arg-type]

    assert started_with == [("host_test_connect", binding)]
    assert host._workspace_socket is listener
    assert host._workspace_binding is binding


@pytest.mark.parametrize("failure", ["import", "start"])
async def test_workspace_socket_that_cannot_be_served_is_withdrawn(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A socket nothing serves is removed, and later hellos stop naming it."""
    host = _make_host_process()
    discarded: list[bool] = []
    binding = SimpleNamespace(discard=lambda: discarded.append(True))
    host._workspace_binding = binding  # type: ignore[assignment]

    async def _start(_reader: object, *, host_id: str, binding: object) -> None:
        return None

    # None in sys.modules makes the import fail as if the service could not load.
    service = None if failure == "import" else SimpleNamespace(start_workspace_socket=_start)
    monkeypatch.setitem(sys.modules, "omnigent.host.workspace_service", service)

    await host._serve_workspace_socket(binding)  # type: ignore[arg-type]

    assert discarded == [True]
    assert host._workspace_socket is None
    assert host._workspace_binding is None


async def test_slow_capability_discovery_does_not_delay_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The hello goes out at once and discovery follows as a readiness frame."""
    host = _make_host_process()
    discovery_release = asyncio.Event()
    discovery_started = asyncio.Event()

    async def _discover() -> None:
        discovery_started.set()
        await discovery_release.wait()
        host._configured_harnesses = {"claude-native": True}
        host._gateway_inference = {"claude-native": True}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    tunnel = _BlockingTunnel()
    serve_task = asyncio.create_task(host._serve_frames(tunnel))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(tunnel.first_send.wait(), timeout=1.0)
        # Discovery starts only once the hello is out, so it cannot delay it.
        await asyncio.wait_for(discovery_started.wait(), timeout=1.0)
        assert host._ws is tunnel
        hello = decode_host_frame(tunnel.sent[0])
        assert isinstance(hello, HostHelloFrame)
        assert hello.configured_harnesses is None
        assert hello.gateway_inference is None

        discovery_release.set()
        await asyncio.wait_for(tunnel.second_send.wait(), timeout=1.0)
    finally:
        await _cancel(serve_task)
        if host._capability_init_task is not None:
            await _cancel(host._capability_init_task)

    readiness = decode_host_frame(tunnel.sent[1])
    assert isinstance(readiness, HostHarnessReadinessFrame)
    assert readiness.configured_harnesses == {"claude-native": True}
    assert readiness.gateway_inference == {"claude-native": True}


async def test_connection_auth_overlaps_capability_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking credential discovery does not starve startup capability work."""
    host = _make_host_process()
    capability_started = threading.Event()
    capability_release = asyncio.Event()

    async def _discover() -> None:
        capability_started.set()
        await capability_release.wait()

    def _headers() -> dict[str, str]:
        if not capability_started.wait(timeout=1.0):
            raise AssertionError("capability discovery did not overlap authentication")
        assert host._owned_subprocess_ops == 1
        return {}

    class _RejectedConnection:
        async def __aenter__(self) -> None:
            raise ConnectionError("stop after authentication")

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    monkeypatch.setattr(host, "_build_connect_headers", _headers)
    monkeypatch.setattr(
        "omnigent.host.connect.websockets.asyncio.client.connect",
        lambda *args, **kwargs: _RejectedConnection(),
    )
    host._start_capability_discovery()

    try:
        with pytest.raises(ConnectionError, match="stop after authentication"):
            await host._connect_and_serve()
    finally:
        capability_release.set()
        if host._capability_init_task is not None:
            await host._capability_init_task

    assert host._owned_subprocess_ops == 0


async def test_cancelled_readiness_probe_keeps_orphan_reaper_paused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation cannot release subprocess ownership before its worker exits."""
    host = _make_host_process()
    probe_started = threading.Event()
    probe_release = threading.Event()

    def _configured() -> dict[str, bool]:
        probe_started.set()
        if not probe_release.wait(timeout=1.0):
            raise AssertionError("test did not release readiness probe")
        return {"claude-native": True}

    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", _configured)
    probe_task = asyncio.create_task(host._probe_configured_harnesses(startup=True))
    assert await asyncio.to_thread(probe_started.wait, 1.0)
    assert host._owned_subprocess_ops == 1

    probe_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe_task
    assert host._owned_subprocess_ops == 1
    assert len(host._host_subprocess_tasks) == 1

    probe_release.set()
    for _ in range(100):
        if host._owned_subprocess_ops == 0:
            break
        await asyncio.sleep(0.01)
    assert host._owned_subprocess_ops == 0
    assert host._host_subprocess_tasks == set()


async def test_cancelled_account_probe_request_does_not_block_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An in-flight vendor probe cannot delay Ctrl-C past event-loop shutdown."""
    probe_started = threading.Event()
    probe_release = threading.Event()
    probe_cancelled = threading.Event()
    shutdown_finished = threading.Event()
    errors: list[BaseException] = []

    def _probe(
        harness: str,
        *,
        refresh_codex: bool = False,
        timeout_s: float = 5.0,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, str] | None:
        del refresh_codex, timeout_s
        if harness != "codex":
            return None
        probe_started.set()
        if not probe_release.wait(timeout=5):
            raise AssertionError("test did not release account probe")
        if cancel_event is not None and cancel_event.is_set():
            probe_cancelled.set()
        return {"kind": "unknown"}

    monkeypatch.setattr("omnigent.host.connect.probe_harness_account", _probe)

    def _run_host_loop() -> None:
        async def _cancel_probe() -> None:
            host = _make_host_process()
            task = asyncio.create_task(
                host._handle_probe_harness_accounts(
                    HostProbeAccountsFrame(request_id="disconnect")
                )
            )
            while not probe_started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        try:
            asyncio.run(_cancel_probe())
        except BaseException as exc:
            errors.append(exc)
        finally:
            shutdown_finished.set()

    runner = threading.Thread(target=_run_host_loop)
    runner.start()
    cancellation_observed = False
    try:
        assert await asyncio.to_thread(probe_started.wait, 1)
        assert await asyncio.to_thread(shutdown_finished.wait, 1)
    finally:
        probe_release.set()
        cancellation_observed = await asyncio.to_thread(probe_cancelled.wait, 1)
        await asyncio.to_thread(runner.join, 2)

    assert not runner.is_alive()
    assert cancellation_observed
    assert errors == []


async def test_discovery_finished_during_hello_is_published_without_waiting_a_tick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery that lands before the readiness loop starts is still sent at once."""
    host = _make_host_process()

    async def _discover() -> None:
        host._configured_harnesses = {"codex-native": True}
        host._gateway_inference = {"codex-native": True}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    tunnel = _BlockingTunnel()
    serve_task = asyncio.create_task(host._serve_frames(tunnel))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(tunnel.second_send.wait(), timeout=1.0)
    finally:
        await _cancel(serve_task)

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses is None
    readiness = decode_host_frame(tunnel.sent[1])
    assert isinstance(readiness, HostHarnessReadinessFrame)
    assert readiness.configured_harnesses == {"codex-native": True}


async def test_gateway_backing_without_readiness_keeps_the_tunnel_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway-only discovery never interrupts the tunnel; the next hello carries it."""
    host = _make_host_process()
    release = asyncio.Event()

    async def _discover() -> None:
        await release.wait()
        host._gateway_inference = {"codex-native": False}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    first = _BlockingTunnel()
    serve = asyncio.create_task(host._serve_frames(first))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(first.first_send.wait(), timeout=1.0)
        release.set()
        assert host._capability_init_task is not None
        await host._capability_init_task
        # Absence check: give the readiness loop a window in which it must not close.
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- absence
        assert not serve.done()
        assert not first.disconnect.is_set()
        assert len(first.sent) == 1
    finally:
        await _cancel(serve)

    second = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(second)  # type: ignore[arg-type]
    hello = decode_host_frame(second.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses is None
    assert hello.gateway_inference == {"codex-native": False}


async def test_owner_lookup_and_capability_discovery_do_not_delay_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Owner attribution starts after the upgrade and the hello does not wait for it."""
    host = _make_host_process()
    capability_started = asyncio.Event()
    capability_release = asyncio.Event()
    owner_started = asyncio.Event()
    owner_release = asyncio.Event()
    tunnel = _BlockingTunnel()

    async def _discover() -> None:
        capability_started.set()
        await capability_release.wait()
        host._capabilities_initialized = True

    async def _owner(*, headers: dict[str, str] | None = None) -> None:
        assert headers == {"Authorization": "Bearer test"}
        assert websocket_accepted.is_set()
        owner_started.set()
        await owner_release.wait()

    websocket_accepted = asyncio.Event()

    class _Connect:
        async def __aenter__(self) -> _BlockingTunnel:
            await asyncio.wait_for(capability_started.wait(), timeout=1.0)
            assert not owner_started.is_set()
            websocket_accepted.set()
            return tunnel

        async def __aexit__(self, *exc_info: object) -> bool:
            return False

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    monkeypatch.setattr(host, "_build_connect_headers", lambda: {"Authorization": "Bearer test"})
    monkeypatch.setattr(host, "_ensure_owner_user_id", _owner)
    monkeypatch.setattr(
        "omnigent.host.connect.websockets.asyncio.client.connect",
        lambda *args, **kwargs: _Connect(),
    )
    host._start_capability_discovery()
    connect_task = asyncio.create_task(host._connect_and_serve())

    try:
        await asyncio.wait_for(websocket_accepted.wait(), timeout=1.0)
        await asyncio.wait_for(owner_started.wait(), timeout=1.0)
        await asyncio.wait_for(capability_started.wait(), timeout=1.0)
        await asyncio.wait_for(tunnel.first_send.wait(), timeout=1.0)
        assert isinstance(decode_host_frame(tunnel.sent[0]), HostHelloFrame)
        assert not owner_release.is_set()
        assert not capability_release.is_set()
    finally:
        await _cancel(connect_task)
        if host._owner_lookup_task is not None:
            await _cancel(host._owner_lookup_task)
        if host._capability_init_task is not None:
            await _cancel(host._capability_init_task)


async def test_launch_waits_for_a_pending_owner_lookup(
    tmp_path: Path,
) -> None:
    """A launch racing the background owner lookup still attributes its runner."""
    from omnigent.host.connect import USER_ID_ENV_VAR

    host = _make_host_process()
    launch_waiting = asyncio.Event()

    class _ObservedLookup(asyncio.Future[None]):
        """Pending owner lookup that reports when a launch starts waiting on it."""

        def add_done_callback(self, fn, *, context=None):  # type: ignore[no-untyped-def]
            launch_waiting.set()
            return super().add_done_callback(fn, context=context)

    owner_lookup = _ObservedLookup()
    host._owner_lookup_task = owner_lookup  # type: ignore[assignment]
    workspace = tmp_path / "project"
    workspace.mkdir()
    spawned_envs: list[dict[str, str]] = []
    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        spawned_envs.append(dict(kwargs["env"]))  # type: ignore[call-overload]
        return original_popen(
            ["sleep", "10"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )

    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            launch = asyncio.create_task(
                host._handle_launch(
                    HostLaunchRunnerFrame(
                        request_id="req_owner",
                        binding_token="token_owner",
                        workspace=str(workspace),
                    )
                )
            )
            await asyncio.wait_for(launch_waiting.wait(), timeout=2.0)
            assert spawned_envs == []
            host._owner_user_id = "owner@example.com"
            owner_lookup.set_result(None)
            result = await asyncio.wait_for(launch, timeout=2.0)
        assert result.status == "launched"
        assert spawned_envs[0][USER_ID_ENV_VAR] == "owner@example.com"
    finally:
        _cleanup_host(host)


async def test_rejected_websocket_upgrade_skips_owner_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected tunnel does not start attribution work that cannot be canceled."""
    host = _make_host_process()

    async def _owner(*, headers: dict[str, str] | None = None) -> None:
        del headers
        raise AssertionError("owner lookup must start only after an accepted upgrade")

    class _RejectedConnection:
        async def __aenter__(self) -> None:
            raise ConnectionError("test rejection")

    connect = Mock(return_value=_RejectedConnection())
    monkeypatch.setattr(host, "_ensure_owner_user_id", _owner)
    monkeypatch.setattr(host, "_build_connect_headers", dict)
    monkeypatch.setattr("omnigent.host.connect.websockets.asyncio.client.connect", connect)

    with pytest.raises(ConnectionError, match="test rejection"):
        await host._connect_and_serve()
    assert connect.call_args.kwargs["sock"] is None


@pytest.mark.parametrize(
    ("configured", "gateway"),
    [
        ({}, {}),
        (None, {"codex-native": False}),
        ({"codex-native": True}, None),
        ({"codex-native": True}, {}),
        ({"claude-native": True}, {"codex-native": True}),
    ],
)
async def test_incomplete_startup_capabilities_preserve_registration_fallback(
    monkeypatch: pytest.MonkeyPatch,
    configured: dict[str, bool] | None,
    gateway: dict[str, bool] | None,
) -> None:
    """Missing advisory fields do not introduce a new registration rejection."""
    host = _make_host_process()
    monkeypatch.setattr(
        host,
        "_probe_configured_harnesses",
        lambda *, startup: asyncio.sleep(0, result=configured),
    )
    monkeypatch.setattr(
        host,
        "_probe_gateway_inference",
        lambda *, startup: asyncio.sleep(0, result=gateway),
    )
    host._start_capability_discovery()
    assert host._capability_init_task is not None
    await host._capability_init_task
    tunnel = _FakeTunnel()

    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type]

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses == configured
    assert hello.gateway_inference == gateway
    assert host._capabilities_initialized
    assert host._configured_harnesses == configured
    assert host._gateway_inference == gateway


async def test_incomplete_startup_discovery_is_reused_across_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Handled probe failures keep periodic recovery rather than startup retries."""
    host = _make_host_process()
    gateway_calls = 0

    async def _gateway(*, startup: bool) -> dict[str, bool] | None:
        nonlocal gateway_calls
        gateway_calls += 1
        return None if gateway_calls == 1 else {"codex-native": True}

    monkeypatch.setattr(
        host,
        "_probe_configured_harnesses",
        lambda *, startup: asyncio.sleep(0, result={"codex-native": True}),
    )
    monkeypatch.setattr(host, "_probe_gateway_inference", _gateway)
    host._start_capability_discovery()
    assert host._capability_init_task is not None
    await host._capability_init_task
    first = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(first)  # type: ignore[arg-type]
    first_hello = decode_host_frame(first.sent[0])
    assert isinstance(first_hello, HostHelloFrame)
    assert first_hello.configured_harnesses == {"codex-native": True}
    assert first_hello.gateway_inference is None
    # Only a process's first hello says how long it took to come up.
    assert first_hello.process_age_ms is not None and first_hello.process_age_ms >= 0

    second = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(second)  # type: ignore[arg-type]
    hello = decode_host_frame(second.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.process_age_ms is None
    assert hello.configured_harnesses == {"codex-native": True}
    assert hello.gateway_inference is None
    assert gateway_calls == 1


@pytest.mark.parametrize(
    ("request_frame", "fresh_result"),
    [
        pytest.param(
            HostStoreSecretFrame(
                request_id="req_fresh_credential",
                harness="codex-native",
                kind="gateway",
                secret_value="not-used",
            ),
            HostStoreSecretResultFrame(
                request_id="req_fresh_credential",
                status="ok",
                configured_harnesses={"codex-native": True},
                gateway_inference={"codex-native": True},
            ),
            id="credential",
        ),
        pytest.param(
            HostInstallHarnessFrame(
                request_id="req_fresh_install",
                harness="codex-native",
            ),
            HostInstallHarnessResultFrame(
                request_id="req_fresh_install",
                status="ok",
                configured_harnesses={"codex-native": True},
                gateway_inference={"codex-native": True},
            ),
            id="install",
        ),
    ],
)
async def test_startup_discovery_cannot_publish_after_newer_capability_result(
    monkeypatch: pytest.MonkeyPatch,
    request_frame: HostStoreSecretFrame | HostInstallHarnessFrame,
    fresh_result: HostStoreSecretResultFrame | HostInstallHarnessResultFrame,
) -> None:
    """A stale startup probe never follows a fresher authoritative snapshot."""
    host = _make_host_process()
    discovery_started = asyncio.Event()
    discovery_release = asyncio.Event()

    async def _stale_configured(*, startup: bool) -> dict[str, bool]:
        assert startup is True
        discovery_started.set()
        await discovery_release.wait()
        return {"codex-native": False}

    async def _stale_gateway(*, startup: bool) -> dict[str, bool]:
        assert startup is True
        await discovery_release.wait()
        return {"codex-native": False}

    async def _accounts(*, explicit_refresh: bool) -> dict[str, object]:
        assert explicit_refresh is False
        return {}

    monkeypatch.setattr(host, "_probe_configured_harnesses", _stale_configured)
    monkeypatch.setattr(host, "_probe_gateway_inference", _stale_gateway)
    monkeypatch.setattr(host, "_probe_harness_accounts", _accounts)
    if isinstance(request_frame, HostStoreSecretFrame):
        monkeypatch.setattr(host, "_handle_store_secret", lambda frame: fresh_result)
    else:
        monkeypatch.setattr(host, "_handle_install_harness", lambda frame: fresh_result)
    tunnel = _FakeTunnel()
    host._start_capability_discovery()
    discovery_task = host._capability_init_task
    assert discovery_task is not None
    try:
        await asyncio.wait_for(discovery_started.wait(), timeout=1.0)
        await host._dispatch_host_frame(tunnel, request_frame)  # type: ignore[arg-type]
        discovery_release.set()
        await asyncio.wait_for(asyncio.shield(discovery_task), timeout=1.0)
        with pytest.raises(ConnectionError, match="test disconnect"):
            await host._serve_frames(tunnel)  # type: ignore[arg-type]
    finally:
        await _cancel(discovery_task)

    result = decode_host_frame(tunnel.sent[0])
    assert result == fresh_result
    update = decode_host_frame(tunnel.sent[1])
    assert isinstance(update, HostHelloFrame)
    assert update.configured_harnesses == {"codex-native": True}
    assert update.gateway_inference == {"codex-native": True}
    assert host._configured_harnesses == {"codex-native": True}
    assert host._gateway_inference == {"codex-native": True}


@pytest.mark.parametrize(
    ("operation", "initial_readiness"),
    [
        pytest.param("install", False, id="install"),
        pytest.param("credential", "needs-auth", id="credential"),
        pytest.param("credential", True, id="gateway-only"),
    ],
)
async def test_capability_result_publishes_without_full_refresh(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    initial_readiness: bool | str,
) -> None:
    """Known capability changes publish after startup without another full probe."""
    host = _make_host_process()
    configured_probes: list[bool] = []
    gateway_probes: list[bool] = []

    async def _configured(*, startup: bool) -> dict[str, bool | str]:
        configured_probes.append(startup)
        return {"codex-native": initial_readiness}

    async def _gateway(*, startup: bool) -> dict[str, bool]:
        gateway_probes.append(startup)
        return {"codex-native": False}

    monkeypatch.setattr(host, "_probe_configured_harnesses", _configured)
    monkeypatch.setattr(host, "_probe_gateway_inference", _gateway)
    monkeypatch.setattr(
        host,
        "_probe_harness_accounts",
        lambda *, explicit_refresh: asyncio.sleep(0, result=None),
    )
    monkeypatch.setattr(
        "omnigent.host.connect._unavailable_harness_became_ready", lambda configured: False
    )
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_REFRESH_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S", 3600.0)
    request: HostInstallHarnessFrame | HostStoreSecretFrame
    result: HostInstallHarnessResultFrame | HostStoreSecretResultFrame
    if operation == "install":
        request = HostInstallHarnessFrame(request_id="req_install", harness="codex-native")
        result = HostInstallHarnessResultFrame(
            request_id=request.request_id,
            status="ok",
            configured_harnesses={"codex-native": True},
            gateway_inference={"codex-native": True},
        )
        monkeypatch.setattr(host, "_handle_install_harness", lambda frame: result)
    else:
        request = HostStoreSecretFrame(
            request_id="req_credential",
            harness="codex-native",
            kind="gateway",
            secret_value="not-used",
        )
        result = HostStoreSecretResultFrame(
            request_id=request.request_id,
            status="ok",
            configured_harnesses={"codex-native": True},
            gateway_inference={"codex-native": True},
        )
        monkeypatch.setattr(host, "_handle_store_secret", lambda frame: result)
    ws = _RecordingWS()
    await host._initialize_capabilities()
    readiness_task = asyncio.create_task(
        host._harness_readiness_loop(ws)  # type: ignore[arg-type]
    )
    try:
        await asyncio.sleep(0)
        assert ws.sent == []
        assert host._capabilities_initialized

        await host._dispatch_host_frame(ws, request)  # type: ignore[arg-type]
        ws.first_send.clear()
        await asyncio.wait_for(ws.first_send.wait(), timeout=1.0)

        assert [decode_host_frame(frame) for frame in ws.sent] == [
            result,
            HostHarnessReadinessFrame(
                configured_harnesses={"codex-native": True},
                gateway_inference={"codex-native": True},
            ),
        ]
        assert configured_probes == [True]
        assert gateway_probes == [True]
    finally:
        await _cancel(readiness_task)
        if host._capability_init_task is not None:
            await _cancel(host._capability_init_task)


async def test_failed_startup_discovery_retries_on_the_next_connection(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected discovery failure registers as unknown and retries on reconnect."""
    host = _make_host_process()
    calls = 0

    async def _discover() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("probe exploded")
        host._configured_harnesses = {"codex-native": True}
        host._gateway_inference = {"codex-native": True}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    first = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(first)  # type: ignore[arg-type]
    first_hello = decode_host_frame(first.sent[0])
    assert isinstance(first_hello, HostHelloFrame)
    assert first_hello.configured_harnesses is None
    failed = host._capability_init_task
    assert failed is not None
    with pytest.raises(RuntimeError, match="probe exploded"):
        await failed
    assert "Host startup capability discovery failed" in caplog.text

    second = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(second)  # type: ignore[arg-type]
    assert host._capability_init_task is not failed
    assert host._capability_init_task is not None
    await host._capability_init_task
    assert host._configured_harnesses == {"codex-native": True}
    assert calls == 2


async def test_launch_preflight_remains_authoritative_while_capabilities_are_unknown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Unknown advisory metadata never bypasses the launch-time harness check."""
    host = _make_host_process()
    blocked = asyncio.Event()

    async def _blocked_discovery() -> None:
        await blocked.wait()

    capability_task = asyncio.create_task(_blocked_discovery())
    host._capability_init_task = capability_task
    monkeypatch.setattr("omnigent.host.connect.harness_is_configured", lambda harness: False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_capability_unknown",
            binding_token="binding-token",
            workspace=str(workspace),
            harness="codex-native",
        )
    )
    await _cancel(capability_task)

    assert result.status == "failed"
    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE


async def test_reconnect_does_not_cancel_or_repeat_startup_capability_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel generation can end without owning the daemon-wide probe."""
    host = _make_host_process()
    release = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    async def _discover() -> None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        host._configured_harnesses = {"codex-native": True}
        host._gateway_inference = {"codex-native": True}
        host._capabilities_initialized = True

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    first = _BlockingTunnel()
    serve_task = asyncio.create_task(host._serve_frames(first))  # type: ignore[arg-type]
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.wait_for(first.first_send.wait(), timeout=1.0)
    await _cancel(serve_task)
    first_hello = decode_host_frame(first.sent[0])
    assert isinstance(first_hello, HostHelloFrame)
    assert first_hello.configured_harnesses is None

    task = host._capability_init_task
    assert task is not None
    assert not task.cancelled()
    release.set()
    await task

    second = _FakeTunnel()
    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(second)  # type: ignore[arg-type]

    hello = decode_host_frame(second.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses == {"codex-native": True}
    assert calls == 1


async def test_run_prewarms_zygote_during_capability_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner prewarming overlaps the dial, and a dial that hangs does not hold discovery back."""
    monkeypatch.setattr("omnigent.host.connect._FIRST_DIAL_WARMUP_MAX_WAIT_S", 0.01)
    host = _make_host_process()
    host._zygote = _FakeZygote(fail_at="none", running=True)  # type: ignore[assignment]
    host._zygote_disabled = False
    discovery_started = asyncio.Event()
    connection_started = asyncio.Event()
    prewarm_started = asyncio.Event()
    loop = asyncio.get_running_loop()

    async def _discover() -> None:
        discovery_started.set()
        await asyncio.Event().wait()

    async def _connect() -> None:
        connection_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    monkeypatch.setattr(host, "_connect_and_serve", _connect)
    monkeypatch.setattr(
        host, "_ensure_zygote_started", lambda: loop.call_soon_threadsafe(prewarm_started.set)
    )
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    run_task = asyncio.create_task(host.run())
    try:
        # Discovery and connection stay pending, so the events prove overlap.
        # This hang guard allows for executor scheduling on a busy runner.
        await asyncio.wait_for(
            asyncio.gather(
                discovery_started.wait(), connection_started.wait(), prewarm_started.wait()
            ),
            timeout=budget(10.0),
        )
        assert host._capability_init_task is not None
        assert not host._capability_init_task.done()
        assert not host._capabilities_initialized
    finally:
        await _cancel(run_task)


async def test_run_dials_before_discovery_and_warm_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discovery and catalog warm-up wait for the first dial, so they cannot slow registration."""
    monkeypatch.setattr("omnigent.host.connect._FIRST_DIAL_WARMUP_MAX_WAIT_S", 30.0)
    monkeypatch.setattr("omnigent.host.connect._import_model_probe_modules", lambda: None)
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    monkeypatch.setattr(host, "_bind_workspace_socket", lambda: None)
    started: list[str] = []
    dialing = asyncio.Event()
    finish_dial = asyncio.Event()
    warmed_up = asyncio.Event()

    async def _prewarm() -> bool:
        started.append("prewarm")
        warmed_up.set()
        return True

    async def _connect_and_serve() -> None:
        dialing.set()
        await finish_dial.wait()
        # What _serve_frames does once the hello is on the wire.
        host._first_dial_settled.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(host, "_start_capability_discovery", lambda: started.append("discovery"))
    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)
    run_task = asyncio.create_task(host.run())
    try:
        await asyncio.wait_for(dialing.wait(), timeout=1.0)
        # Let any warm-up that ignored the dial run before checking it did not.
        for _ in range(5):
            await asyncio.sleep(0)
        assert started == []

        finish_dial.set()
        await asyncio.wait_for(warmed_up.wait(), timeout=1.0)
        assert started == ["discovery", "prewarm"]
    finally:
        await _cancel(run_task)


async def test_run_starts_discovery_when_the_first_dial_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable server does not hold discovery back: the next hello carries its result."""
    monkeypatch.setattr("omnigent.host.connect._FIRST_DIAL_WARMUP_MAX_WAIT_S", 30.0)
    monkeypatch.setattr("omnigent.host.connect._import_model_probe_modules", lambda: None)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    monkeypatch.setattr(host, "_bind_workspace_socket", lambda: None)
    discovery_started = asyncio.Event()

    async def _prewarm() -> bool:
        return True

    async def _connect_and_serve() -> None:
        if not discovery_started.is_set():
            raise ConnectionError("test server is down")
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "_start_capability_discovery", discovery_started.set)
    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)

    await asyncio.wait_for(host.run(), timeout=5.0)

    assert discovery_started.is_set()


async def test_run_keeps_one_model_catalog_prewarm_across_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog prewarm belongs to the host lifetime, not a tunnel generation."""
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    prewarm_started = asyncio.Event()
    prewarm_cancelled = asyncio.Event()
    prewarm_calls = 0
    connect_calls = 0
    prewarm_cancelled_while_connecting = False

    async def _prewarm() -> None:
        nonlocal prewarm_calls
        prewarm_calls += 1
        prewarm_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            prewarm_cancelled.set()

    async def _connect_and_serve() -> None:
        nonlocal connect_calls, prewarm_cancelled_while_connecting
        connect_calls += 1
        await asyncio.wait_for(prewarm_started.wait(), timeout=1.0)
        prewarm_cancelled_while_connecting |= prewarm_cancelled.is_set()
        if connect_calls < 3:
            raise ConnectionError("test disconnect")
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)

    await host.run()

    assert connect_calls == 3
    assert prewarm_calls == 1
    assert not prewarm_cancelled_while_connecting
    assert prewarm_cancelled.is_set()
    assert host._model_options_prewarm_task is None


async def test_run_does_not_retry_failed_model_catalog_prewarm_while_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection failures do not repeatedly restart native catalog probes."""
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    prewarm_calls = 0
    connect_calls = 0

    async def _prewarm() -> bool:
        nonlocal prewarm_calls
        prewarm_calls += 1
        await asyncio.sleep(0)
        return False

    async def _connect_and_serve() -> None:
        nonlocal connect_calls
        connect_calls += 1
        task = host._model_options_prewarm_task
        assert task is not None
        await task
        if connect_calls < 3:
            raise ConnectionError("test disconnect")
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)

    await host.run()

    assert connect_calls == 3
    assert prewarm_calls == 1
    assert host._model_options_prewarm_task is None


async def test_registration_retries_failed_model_catalog_prewarm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed boot probe gets another chance after host registration."""
    host = _make_host_process()
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)

    async def _failed_prewarm() -> bool:
        return False

    first_task = asyncio.create_task(_failed_prewarm())
    await first_task
    host._model_options_prewarm_task = first_task
    prewarm_calls = 0

    async def _successful_prewarm() -> bool:
        nonlocal prewarm_calls
        prewarm_calls += 1
        return True

    monkeypatch.setattr(host, "_prewarm_model_options", _successful_prewarm)

    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(_FakeTunnel())  # type: ignore[arg-type]

    retry_task = host._model_options_prewarm_task
    assert retry_task is not None
    assert retry_task is not first_task
    assert await retry_task
    assert prewarm_calls == 1


@pytest.mark.parametrize(
    ("codex_available", "claude_available", "expected"),
    [(False, True, False), (True, True, True)],
)
async def test_model_catalog_prewarm_requires_both_catalogs(
    monkeypatch: pytest.MonkeyPatch,
    codex_available: bool,
    claude_available: bool,
    expected: bool,
) -> None:
    """Only two available catalogs count as a successful prewarm."""
    host = _make_host_process()
    available = ModelOptionsResult(models=[], routable_models=[])
    monkeypatch.setattr(
        host,
        "_probed_codex_model_options",
        AsyncMock(return_value=available if codex_available else None),
    )
    monkeypatch.setattr(
        host,
        "_probed_claude_model_options",
        AsyncMock(return_value=available if claude_available else None),
    )

    assert await _REAL_PREWARM_MODEL_OPTIONS(host) is expected


async def test_model_catalog_prewarm_failure_does_not_block_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Best-effort catalog failures do not prevent connection startup."""
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    prewarm_finished = asyncio.Event()
    connection_started = asyncio.Event()

    async def _prewarm() -> None:
        prewarm_finished.set()
        raise RuntimeError("catalog unavailable")

    async def _connect_and_serve() -> None:
        connection_started.set()
        await asyncio.wait_for(prewarm_finished.wait(), timeout=1.0)
        raise KeyboardInterrupt

    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)

    await host.run()

    assert connection_started.is_set()
    assert host._model_options_prewarm_task is None


async def test_run_cleans_up_model_catalog_prewarm_after_teardown_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earlier teardown failures cannot skip host-owned prewarm cancellation."""
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    prewarm_started = asyncio.Event()
    prewarm_cancelled = asyncio.Event()

    async def _prewarm() -> bool:
        prewarm_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            prewarm_cancelled.set()

    async def _connect_and_serve() -> None:
        await asyncio.wait_for(prewarm_started.wait(), timeout=1.0)
        raise KeyboardInterrupt

    async def _fail_teardown() -> None:
        raise RuntimeError("test teardown failure")

    monkeypatch.setattr(host, "_prewarm_model_options", _prewarm)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)
    monkeypatch.setattr(host, "_quiesce_frame_tasks", _fail_teardown)

    with pytest.raises(RuntimeError, match="test teardown failure"):
        await host.run()

    assert prewarm_cancelled.is_set()
    assert host._model_options_prewarm_task is None


async def test_run_cleans_up_model_catalog_prewarm_after_startup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup failures after prewarm begins still run host-owned cleanup."""
    host = _make_host_process()
    host._zygote_disabled = True
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    prewarm_started = asyncio.Event()
    prewarm_cancelled = asyncio.Event()

    async def _prewarm() -> bool:
        prewarm_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            prewarm_cancelled.set()

    prewarm_task = asyncio.create_task(_prewarm())
    await asyncio.wait_for(prewarm_started.wait(), timeout=1.0)
    host._model_options_prewarm_task = prewarm_task
    stopped: list[str] = []

    async def _pending(name: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            # The warm-up must be gone before teardown snapshots the prewarm.
            stopped.append(f"{name} (prewarm cancelled: {prewarm_cancelled.is_set()})")

    monkeypatch.setattr(host, "_warm_up_after_first_dial", lambda: _pending("warm-up"))

    async def _fail_startup() -> None:
        host._workspace_socket_task = asyncio.create_task(_pending("workspace socket"))
        await asyncio.sleep(0)
        raise HostConnectError("test startup failure")

    monkeypatch.setattr(host, "_connect_and_serve", _fail_startup)

    with pytest.raises(HostConnectError, match="test startup failure"):
        await host.run()

    assert prewarm_cancelled.is_set()
    assert prewarm_task.cancelled()
    assert host._model_options_prewarm_task is None
    assert stopped == [
        "warm-up (prewarm cancelled: False)",
        "workspace socket (prewarm cancelled: True)",
    ]
    assert host._deferred_warmup_task is None
    assert host._workspace_socket_task is None


async def test_run_cancels_inflight_capability_discovery_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daemon shutdown awaits and clears its background capability task."""
    host = _host()
    host._zygote_disabled = True
    discovery_started = asyncio.Event()
    discovery_cancelled = asyncio.Event()

    async def _discover() -> None:
        discovery_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            discovery_cancelled.set()

    async def _connect_and_serve() -> None:
        host._start_capability_discovery()
        await asyncio.Event().wait()

    monkeypatch.setattr(host, "_initialize_capabilities", _discover)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)
    run_task = asyncio.create_task(host.run())
    await asyncio.wait_for(discovery_started.wait(), timeout=1.0)
    await _cancel(run_task)

    assert discovery_cancelled.is_set()
    assert host._capability_init_task is None


async def test_run_drains_shielded_model_catalog_probe_on_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A shared probe must finish async cleanup before the host's loop closes."""
    from omnigent.models import model_catalog_store as store

    host = _make_host_process()
    probe_started = asyncio.Event()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    cleanup_finished = asyncio.Event()

    async def _probe() -> None:
        probe_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup_started.set()
            await release_cleanup.wait()
            cleanup_finished.set()

    async def _connect_and_serve() -> None:
        await store.ensure_catalog("claude-native", "shutdown", _probe)

    monkeypatch.setattr(store, "_inflight", {})
    monkeypatch.setattr(host, "_start_capability_discovery", lambda: None)
    monkeypatch.setattr(host, "_connect_and_serve", _connect_and_serve)
    monkeypatch.setattr(host, "_reap_orphans_once", lambda _child_pids=None: 0)
    run_task = asyncio.create_task(host.run())
    try:
        await asyncio.wait_for(probe_started.wait(), timeout=1.0)
        run_task.cancel()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1.0)
        assert not run_task.done(), "host shutdown must await probe cleanup"
        release_cleanup.set()
        await asyncio.wait_for(run_task, timeout=1.0)

        assert cleanup_finished.is_set()
        assert not store._inflight
    finally:
        release_cleanup.set()
        await _cancel(run_task)
        probes = list(store._inflight.values())
        for task in probes:
            task.cancel()
        await asyncio.gather(*probes, return_exceptions=True)


async def test_capability_probe_failure_does_not_block_registration(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Optional startup discovery fails visibly but hello still reaches the server."""

    def _denied() -> dict[str, bool]:
        raise PermissionError(13, "Permission denied", "/usr/local/bin/codex")

    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", _denied)
    monkeypatch.setattr(
        "omnigent.host.connect.gateway_inference_map",
        lambda: {"codex": False},
    )
    host = _make_host_process()
    await host._initialize_capabilities()
    tunnel = _FakeTunnel()

    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type]

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.configured_harnesses is None
    assert hello.gateway_inference == {"codex": False}
    assert host._capabilities_initialized
    assert "Permission denied: '/usr/local/bin/codex'" in capsys.readouterr().err


async def test_hello_advertises_installed_version() -> None:
    """The ``host.hello`` frame reports the omnigent version, not a placeholder.

    A hard-coded placeholder would make every host look like the same
    stale build in the server's version popover. The hello must carry the
    shared resolved version this host is actually running.
    """
    from omnigent.version import VERSION

    host = _make_host_process()
    tunnel = _FakeTunnel()

    with pytest.raises(ConnectionError, match="test disconnect"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type] — duck-typed ws

    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.version == VERSION
    # Guard against the old hard-coded literal creeping back.
    assert hello.version != "0.1.0"


async def test_hello_does_not_wait_for_forkserver_control(
    tmp_path: Path,
) -> None:
    host = _make_host_process()
    manager = ZygoteManager()
    proc = ZygoteRunnerProc(os.getpid(), manager)
    host._runners["runner_alive"] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner.log")
    control_locked = threading.Event()
    release_control = threading.Event()
    hello_sent = threading.Event()
    completed_before_release: list[bool] = []

    def hold_control() -> None:
        with manager._lock:
            control_locked.set()
            release_control.wait(5.0)
            completed_before_release.append(hello_sent.is_set())

    holder = threading.Thread(target=hold_control)
    holder.start()
    tunnel = _FakeTunnel()
    try:
        assert await asyncio.to_thread(control_locked.wait, 5.0)
        with pytest.raises(ConnectionError, match="test disconnect"):
            await host._serve_frames(tunnel)  # type: ignore[arg-type]
        hello_sent.set()
        hello = decode_host_frame(tunnel.sent[0])
        assert isinstance(hello, HostHelloFrame)
        assert hello.runners == ["runner_alive"]
    finally:
        release_control.set()
        await asyncio.to_thread(holder.join, 5.0)
    assert completed_before_release == [True], "hello waited for the forkserver control lock"


async def test_handle_stop_terminates_process(tmp_path: Path) -> None:
    """
    Verify that _handle_stop terminates a tracked runner and
    returns status='stopped'.

    If the process isn't terminated, the runner keeps consuming
    resources after the server requested a stop.
    """
    host = _make_host_process()
    proc = subprocess.Popen(
        ["sleep", "60"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    host._runners["runner_aaa"] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner-a.log")

    frame = HostStopRunnerFrame(
        request_id="req_003",
        runner_id="runner_aaa",
    )
    result = await host._handle_stop(frame)

    assert isinstance(result, HostStopRunnerResultFrame)
    assert result.status == "stopped"
    # Process should be terminated.
    assert proc.poll() is not None, "Runner process should be terminated after stop"
    # Runner should be removed from tracking.
    assert "runner_aaa" not in host._runners


@pytest.mark.parametrize(
    ("launches", "stopped", "still_open"),
    [
        # A relaunch's retired runner: conv_a's latest launch is runner_new.
        ([("runner_old", "conv_a"), ("runner_new", "conv_a")], "runner_old", {"conv_a"}),
        # /clear continued conv_a as conv_fork on runner_old; conv_fork moved on since.
        ([("runner_old", "conv_a"), ("runner_new", "conv_fork")], "runner_old", {"conv_fork"}),
        # The last runner of both stops.
        ([("runner_old", "conv_a"), ("runner_new", "conv_b")], "runner_old", set()),
        # conv_a reopened on runner_new while runner_old keeps serving conv_fork,
        # then runner_new stops: conv_a ends though runner_old's launch still names it.
        ([("runner_old", "conv_a"), ("runner_new", "conv_a")], "runner_new", {"conv_fork"}),
    ],
    ids=[
        "relaunch-retires-old-runner",
        "clear-successor-moved-on",
        "last-runner-stops",
        "reopened-after-clear",
    ],
)
async def test_handle_stop_closes_chrome_tabs_only_when_the_session_ends(
    tmp_path: Path, launches: list[tuple[str, str]], stopped: str, still_open: set[str]
) -> None:
    """Stopping a runner ends the sessions it is the current runner for.

    That is the runner launched for a session last, else the one that last
    showed its tabs, as after /clear continued a session on it.
    """
    from omnigent.host.chrome_browser_host import ChromeBrowserHost
    from omnigent.runner.chrome_browser_state import (
        ChromeBrowserState,
        read_state,
        update_state,
    )

    chrome = ChromeBrowserHost(tmp_path, binary="chrome")
    chrome.prepare()

    def record(state: ChromeBrowserState) -> None:
        state.tabs.update({"conv_a": ["tab-a"], "conv_fork": ["tab-fork"]})
        # /clear continued conv_a as conv_fork on runner_old, which showed both.
        state.session_runners.update({"conv_a": "runner_old", "conv_fork": "runner_old"})

    update_state(chrome.state_file, record)
    host = _make_host_process()
    host._chrome_browser = chrome
    procs = []
    try:
        for runner_id, session_id in launches:
            proc = subprocess.Popen(
                ["sleep", "60"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            procs.append(proc)
            host._runners[runner_id] = _RunnerHandle(
                proc=proc, log_path=tmp_path / f"{runner_id}.log", session_id=session_id
            )

        result = await host._handle_stop(
            HostStopRunnerFrame(request_id="req_stop", runner_id=stopped)
        )

        assert result.status == "stopped"
        state = read_state(chrome.state_file)
        assert set(state.tabs) == still_open
        # Chrome isn't running, so the ended sessions' tabs wait, unclaimable, for a retry.
        tab_of = {"conv_a": "tab-a", "conv_fork": "tab-fork"}
        assert set(state.closing_tabs) == {tab_of[s] for s in tab_of.keys() - still_open}
    finally:
        for proc in procs:
            proc.kill()
            proc.wait()
        await chrome.stop()


async def test_handle_stop_unknown_runner() -> None:
    """
    Verify that _handle_stop returns status='failed' for an
    unknown runner_id.

    If it returns 'stopped', the stop is silently succeeding for
    a runner that doesn't exist, which could mask bugs.
    """
    host = _make_host_process()
    frame = HostStopRunnerFrame(
        request_id="req_004",
        runner_id="runner_nonexistent",
    )
    result = await host._handle_stop(frame)

    assert isinstance(result, HostStopRunnerResultFrame)
    assert result.status == "failed"
    assert "unknown runner" in (result.error or "")


async def test_stop_trigger_waits_for_termination_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation cannot run maintenance before the stop worker finishes."""
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    stop_started = threading.Event()
    release_stop = threading.Event()

    def _blocking_stop(_proc: object) -> None:
        stop_started.set()
        release_stop.wait(5.0)

    monkeypatch.setattr(host, "_stop_runner_proc", _blocking_stop)
    stop_task = asyncio.create_task(
        host._stop_runner_and_trigger(SimpleNamespace(), "runner_stopped")  # type: ignore[arg-type]
    )
    await asyncio.to_thread(stop_started.wait, 5.0)
    stop_task.cancel()
    await asyncio.sleep(0)

    assert maintenance_reasons == []

    release_stop.set()
    with pytest.raises(asyncio.CancelledError):
        await stop_task

    assert maintenance_reasons == ["runner_stopped"]


async def test_handle_runner_status_alive_for_running_process(tmp_path: Path) -> None:
    """
    Verify ``_handle_runner_status`` reports ``alive`` for a tracked
    runner whose process is still running.

    This is the still-booting / still-serving case: the server must wait
    for this runner's tunnel rather than relaunch a healthy process.
    """
    host = _make_host_process()
    proc = subprocess.Popen(
        ["sleep", "60"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        host._runners["runner_live"] = _RunnerHandle(
            proc=proc, log_path=tmp_path / "runner-live.log"
        )
        result = await host._handle_runner_status(
            HostRunnerStatusFrame(request_id="req_rs", runner_id="runner_live")
        )
        assert isinstance(result, HostRunnerStatusResultFrame)
        assert result.request_id == "req_rs"
        assert result.status == "alive"
    finally:
        proc.terminate()
        proc.wait()


async def test_handle_runner_status_dead_for_exited_process(tmp_path: Path) -> None:
    """
    Verify ``_handle_runner_status`` reports ``dead`` for a tracked
    runner whose process has exited.

    A tracked-but-exited runner will never connect its tunnel, so the
    server must relaunch immediately instead of burning the connect
    grace on it.
    """
    host = _make_host_process()
    proc = subprocess.Popen(
        ["true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    proc.wait()  # ensure the process has exited before we query
    host._runners["runner_gone"] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner-gone.log")
    result = await host._handle_runner_status(
        HostRunnerStatusFrame(request_id="req_rs", runner_id="runner_gone")
    )
    assert isinstance(result, HostRunnerStatusResultFrame)
    assert result.status == "dead"


async def test_handle_runner_status_unknown_for_untracked_runner() -> None:
    """
    Verify ``_handle_runner_status`` reports ``unknown`` for a runner
    this host has no record of.

    Covers a runner that was stopped (``_handle_stop`` popped it) and a
    fresh post-restart host that never spawned it — the exact
    host-restart case that used to strand the server on a full connect
    grace. Both must read ``unknown`` so the server relaunches at once.
    """
    host = _make_host_process()
    result = await host._handle_runner_status(
        HostRunnerStatusFrame(request_id="req_rs", runner_id="runner_never_seen")
    )
    assert isinstance(result, HostRunnerStatusResultFrame)
    assert result.status == "unknown"


@pytest.mark.parametrize("forked", [False, True])
async def test_alive_runner_ids_preserves_exit_reporting(tmp_path: Path, forked: bool) -> None:
    """Inventory omits observed exits without taking ownership from the watcher."""
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]

    alive_proc = subprocess.Popen(
        ["sleep", "60"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dead_proc = subprocess.Popen(
        [sys.executable, "-c", "raise SystemExit(7)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    dead_proc.wait()
    dead_handle: subprocess.Popen[bytes] | ZygoteRunnerProc = dead_proc
    if forked:
        dead_handle = ZygoteRunnerProc(dead_proc.pid, ZygoteManager())
        dead_handle.returncode = dead_proc.returncode

    host._runners["runner_alive"] = _RunnerHandle(
        proc=alive_proc, log_path=tmp_path / "runner-alive.log"
    )
    host._runners["runner_dead"] = _RunnerHandle(
        proc=dead_handle, log_path=tmp_path / "runner-dead.log"
    )

    try:
        alive_ids = host._alive_runner_ids()
        assert alive_ids == ["runner_alive"]
        assert "runner_dead" in host._runners
        assert maintenance_reasons == []
        tunnel = _FakeTunnel()
        host._ws = tunnel  # type: ignore[assignment]
        await host._watch_runner("runner_dead")
        await host._watch_runner("runner_dead")
        [report] = [decode_host_frame(raw) for raw in tunnel.sent]
        assert isinstance(report, HostRunnerExitedFrame)
        assert report.runner_id == "runner_dead"
        assert "code 7" in report.error
        assert "runner_dead" not in host._runners
        assert maintenance_reasons == ["runner_exited"]
    finally:
        alive_proc.terminate()
        alive_proc.wait()


def test_cleanup_runners_terminates_all(tmp_path: Path) -> None:
    """
    Verify that _cleanup_runners terminates every tracked runner.

    This is the graceful shutdown path (Ctrl-C / finally block).
    If any runner survives, the host leaves orphaned processes.
    """
    host = _make_host_process()
    procs = []
    for name in ("runner_a", "runner_b", "runner_c"):
        proc = subprocess.Popen(
            ["sleep", "60"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        host._runners[name] = _RunnerHandle(proc=proc, log_path=tmp_path / f"{name}.log")
        procs.append(proc)

    host._cleanup_runners()

    # All processes should be terminated.
    for proc in procs:
        assert proc.poll() is not None, f"Runner pid={proc.pid} should be dead after cleanup"
    # Tracking dict should be empty.
    assert host._runners == {}


def test_reap_orphans_reaps_orphaned_children(tmp_path: Path) -> None:
    """Regression for #1782: orphaned children are reaped, not leaked.

    In production the leak is a harness tool subprocess (node/chromium/tmux)
    whose runner parent died: it is orphaned and reparented to the host
    (PID 1 in a container, or a subreaper). Once reparented it is a *direct*
    child of the host that nothing ``wait()``s — so it lingers as a
    ``<defunct>`` zombie forever. This test models that end state directly by
    forking a child the host does not track and never waits: ``os.fork`` is
    portable (no ``PR_SET_CHILD_SUBREAPER``, which macOS lacks), and a
    reparented orphan is indistinguishable from a plain unwaited child to the
    reaper. ``_reap_orphans_once`` must drain it.
    """
    import errno
    import os

    host = _make_host_process()

    # Fork a bare child (NOT a tracked runner, NOT wrapped in Popen) that
    # exits immediately — the faithful model of an orphan reparented to us.
    pid = os.fork()
    if pid == 0:  # pragma: no cover — child leg never returns to pytest
        os._exit(0)

    # Let it exit and become a zombie parented to this process.
    deadline = time.monotonic() + 5.0
    reaped_total = 0
    while time.monotonic() < deadline:
        reaped_total += host._reap_orphans_once()
        if reaped_total >= 1:
            break
        time.sleep(0.05)

    assert reaped_total >= 1, "orphaned child was not reaped (zombie leak — #1782)"
    # It is truly reaped: a direct waitpid now raises ECHILD (no such child).
    with pytest.raises(OSError) as exc_info:
        os.waitpid(pid, 0)
    assert exc_info.value.errno == errno.ECHILD
    # A second sweep with no orphans left is a clean no-op.
    assert host._reap_orphans_once() == 0


@pytest.mark.skipif(
    not os.path.exists(f"/proc/{os.getpid()}/task/{os.getpid()}/children"),
    reason="needs Linux per-thread children lists",
)
def test_reap_orphans_lists_children_without_a_machine_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each 2 s sweep reads only the host's own children, not every process's stat."""
    import psutil

    def _machine_wide_scan(*_args: object, **_kwargs: object) -> list[psutil.Process]:
        raise AssertionError("orphan sweep scanned every process on the machine")

    host = _make_host_process()
    pid = os.fork()
    if pid == 0:  # pragma: no cover — child leg never returns to pytest
        os._exit(0)
    monkeypatch.setattr(psutil.Process, "children", _machine_wide_scan)

    deadline = time.monotonic() + 5.0
    while host._reap_orphans_once() == 0:
        assert time.monotonic() < deadline, "orphaned child was not reaped"
        time.sleep(0.05)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, 0)


def test_reap_orphans_never_steals_tracked_runner_exit_code(tmp_path: Path) -> None:
    """The reaper collects tracked exits through Popen, preserving crash codes."""
    host = _make_host_process()

    # A tracked runner that exits non-zero (a "crash").
    runner = subprocess.Popen(["python3", "-c", "import sys; sys.exit(42)"])
    host._runners["runner_crash"] = _RunnerHandle(
        proc=runner, log_path=tmp_path / "runner-crash.log"
    )
    # Exercise cleanup while the runner is exiting.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and runner.poll() is None:
        host._reap_orphans_once()
        time.sleep(0.05)

    # The reaper ran while the crashed runner was reapable; it must NOT have
    # stolen it. Popen must still see the true exit code.
    assert runner.poll() == 42, "reaper corrupted the tracked runner's exit code"

    runner.wait()


@pytest.mark.parametrize("owner", ["_chrome_browser", "_chrome_profile_setup"])
def test_reap_orphans_never_steals_the_host_owned_chrome_exit_code(owner: str) -> None:
    """The headless Chrome's supervisor and the setup window read their Chrome's exit code."""

    class _Chrome:
        child_pid: int | None = None

    host = _make_host_process()
    chrome = subprocess.Popen(["python3", "-c", "import sys; sys.exit(42)"])
    chrome_owner = _Chrome()
    chrome_owner.child_pid = chrome.pid
    setattr(host, owner, chrome_owner)
    import psutil

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and psutil.Process(chrome.pid).status() != "zombie":
        host._reap_orphans_once()
        time.sleep(0.05)
    # Chrome has exited and is reapable; the reaper must still leave it.
    host._reap_orphans_once()

    assert chrome.wait(timeout=5) == 42


def test_reaper_does_not_steal_host_owned_subprocess_exit_code(tmp_path: Path) -> None:
    """The reaper must not reap a host-owned subprocess's child (#1782).

    Regression for the Polly-flagged race: the host also spawns *direct*
    children that are not tracked runners — the ``git`` commands in
    :mod:`omnigent.host.git_worktree`, run via ``subprocess.run`` under
    ``asyncio.to_thread`` from the worktree handlers. If the 2s reaper sweep
    fires after such a git child has exited but before ``subprocess``'s own
    ``wait()`` collects it, a blind reaper would ``waitpid`` it — and CPython
    then swallows the resulting ``ECHILD`` and reports ``returncode == 0``,
    silently turning a *failed* ``git worktree`` op into a success.

    ``_host_subprocess_op`` pauses the reaper for exactly that window. Here a
    ``sh -c 'exit 42'`` stands in for a failing git command: while the op is
    marked in flight, ``_reap_orphans_once`` must be a no-op and must NOT
    consume the child, so the owner still reads the true exit code 42.
    """
    host = _make_host_process()

    # A host-owned subprocess (git stand-in) that FAILS with a distinctive
    # code. NOT a tracked runner — indistinguishable from an orphan to a naive
    # reaper.
    proc = subprocess.Popen(["sh", "-c", "exit 42"])
    # Let it exit so it is reapable (the dangerous window subprocess.run has
    # between the child exiting and its internal wait()).
    time.sleep(0.3)

    with host._host_subprocess_op():
        # Every sweep during the op must be a no-op — the reaper is paused.
        for _ in range(5):
            assert host._reap_orphans_once() == 0, "reaper ran during a host-owned op"
            time.sleep(0.02)

    # The owner still collects its child's TRUE exit code — not corrupted to 0.
    assert proc.poll() == 42, "reaper stole the host-owned subprocess's exit code (#1782)"
    proc.wait()


def test_host_subprocess_op_guard_is_reentrant_and_balanced(tmp_path: Path) -> None:
    """``_host_subprocess_op`` nests correctly and always rebalances (#1782).

    The reaper resumes only when the counter returns to 0, and the decrement
    must survive an exception in the guarded body (``finally``), or a raising
    worktree op would wedge the reaper off permanently.
    """
    host = _make_host_process()
    assert host._owned_subprocess_ops == 0

    with host._host_subprocess_op():
        assert host._owned_subprocess_ops == 1
        with host._host_subprocess_op():  # re-entrant
            assert host._owned_subprocess_ops == 2
        assert host._owned_subprocess_ops == 1
    assert host._owned_subprocess_ops == 0

    # An exception inside the guarded body must still rebalance the counter.
    with pytest.raises(RuntimeError):
        with host._host_subprocess_op():
            assert host._owned_subprocess_ops == 1
            raise RuntimeError("worktree op blew up")
    assert host._owned_subprocess_ops == 0, "guard leaked a ref on exception — reaper wedged"


@pytest.mark.parametrize(
    ("frame_timeout_s", "expected_timeout_s"),
    [(1234.0, 1234.0), (None, 140.0)],
    ids=["server-budget", "legacy-server"],
)
async def test_handle_create_worktree_uses_server_budget_or_legacy_bound(
    monkeypatch: pytest.MonkeyPatch, frame_timeout_s: float | None, expected_timeout_s: float
) -> None:
    """The host spends the budget the server sent, or stays within an older server's deadline."""
    host = _make_host_process()
    captured: dict[str, object] = {}

    def _fake_create_worktree(**kwargs: object) -> CreatedWorktree:
        captured.update(kwargs)
        return CreatedWorktree(worktree_path="/wt", branch="feature/login", workspace="/wt")

    monkeypatch.setattr("omnigent.host.connect.create_worktree", _fake_create_worktree)

    result = await host._handle_create_worktree(
        HostCreateWorktreeFrame(
            request_id="r1",
            repo_path="/repo",
            branch_name="feature/login",
            timeout_s=frame_timeout_s,
        )
    )

    assert isinstance(result, HostCreateWorktreeResultFrame)
    assert result.status == "ok"
    assert captured["timeout_s"] == expected_timeout_s
    # The server outwaits the budget only for hosts that advertise honouring it.
    assert CAP_WORKTREE_CREATE_BUDGET in HOST_CAPABILITIES


@pytest.mark.parametrize(
    ("raised", "expected_detail"),
    [
        (PermissionError(13, "Permission denied", "/repo-worktrees"), "Permission denied"),
        (ValueError("embedded null byte"), "ValueError"),
    ],
    ids=["filesystem-error", "unexpected-error"],
)
async def test_handle_create_worktree_replies_when_create_raises(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, expected_detail: str
) -> None:
    """A failed create answers at once instead of leaving the server waiting out its bound."""
    host = _make_host_process()

    def _fail_create_worktree(**kwargs: object) -> CreatedWorktree:
        raise raised

    monkeypatch.setattr("omnigent.host.connect.create_worktree", _fail_create_worktree)

    result = await host._handle_create_worktree(
        HostCreateWorktreeFrame(request_id="r1", repo_path="/repo", branch_name="feature/login")
    )

    assert isinstance(result, HostCreateWorktreeResultFrame)
    assert result.request_id == "r1"
    assert result.status == "failed"
    assert result.error is not None
    assert expected_detail in result.error


def test_reap_orphans_is_noop_without_wnohang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows (no ``os.WNOHANG``) the reaper is a clean no-op, not a crash.

    Windows has no child reparenting to a subreaper and no
    ``waitpid(-1, WNOHANG)``; touching ``os.WNOHANG`` there raises
    ``AttributeError``. The final drain runs unguarded in ``run``'s
    ``finally``, so an unguarded sweep would crash shutdown. Simulate the
    platform by deleting ``os.WNOHANG`` and assert a quiet ``0``.
    """
    import os

    monkeypatch.delattr(os, "WNOHANG", raising=False)

    host = _make_host_process()
    assert host._reap_orphans_once() == 0


def test_install_child_subreaper_is_safe_to_call() -> None:
    """``_install_child_subreaper`` never raises and reports a bool.

    ``True`` on Linux where ``prctl`` set the bit; ``False`` on non-Linux or
    when ``prctl`` is unavailable — both are acceptable, non-fatal outcomes.
    """
    import sys

    from omnigent.host.connect import _install_child_subreaper

    result = _install_child_subreaper()
    assert isinstance(result, bool)
    if sys.platform != "linux":
        assert result is False


def test_host_spawned_runner_has_parent_pid_env(
    tmp_path: Path,
) -> None:
    """
    Verify that runners spawned by the host have
    OMNIGENT_RUNNER_PARENT_PID set to the host's PID.

    The runner's parent-PID watchdog uses this to auto-exit when
    the host dies. If the env var is missing or wrong, runners
    would become orphans on hard kill.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()

    frame = HostLaunchRunnerFrame(
        request_id="req_pid",
        binding_token="token_for_pid_test",
        workspace=str(workspace),
    )

    import os

    spawned_env: dict[str, str] = {}
    original_popen = subprocess.Popen

    def _capture_env(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Capture env vars from the subprocess spawn.

        :param args: Command args.
        :param kwargs: Popen kwargs including env.
        :returns: A real subprocess.
        """
        env = kwargs.get("env", {})
        spawned_env.update(env)
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_capture_env):
        import asyncio

        result = asyncio.run(host._handle_launch(frame))

    assert result.status == "launched"
    # RUNNER_PARENT_PID should be the host's own PID.
    parent_pid = spawned_env.get("OMNIGENT_RUNNER_PARENT_PID")
    assert parent_pid == str(os.getpid()), (
        f"Expected RUNNER_PARENT_PID={os.getpid()}, got {parent_pid}. "
        "Without this, the runner watchdog can't detect host death."
    )

    # Clean up.
    _cleanup_host(host)


# ── host.stat handler ───────────────────────────────────


def test_handle_stat_returns_directory_for_existing_dir(
    tmp_path: Path,
) -> None:
    """
    Verify that ``_handle_stat`` reports ``exists: true,
    type: "directory"`` for an existing directory and returns its
    realpath as ``canonical_path``.

    These three fields drive the server-side validation contract
    (path exists, is a directory, canonical_path is what gets
    stored). If any one is wrong, every host-launched session
    would either be rejected or land in the wrong directory.
    """
    host = _make_host_process()
    target = tmp_path / "project"
    target.mkdir()

    result = host._handle_stat(HostStatFrame(request_id="r_dir", path=str(target)))

    assert isinstance(result, HostStatResultFrame)
    assert result.status == "ok"
    assert result.exists is True
    assert result.type == "directory"
    # Compare via os.path.realpath because tmp_path on macOS goes
    # through /var → /private/var symlinks; the design says the
    # stored canonical_path is the realpath.
    import os

    assert result.canonical_path == os.path.realpath(target)
    assert result.error is None


def test_handle_stat_returns_file_for_existing_file(
    tmp_path: Path,
) -> None:
    """
    Verify that ``_handle_stat`` reports ``type: "file"`` for a
    regular file. The validator rejects non-directories at session
    create — without ``type``, it would happily store a file path
    as the workspace and the runner would fail on ``os.chdir``.
    """
    host = _make_host_process()
    target = tmp_path / "README.md"
    target.write_text("hi")

    result = host._handle_stat(HostStatFrame(request_id="r_file", path=str(target)))

    assert result.exists is True
    assert result.type == "file"


def test_handle_stat_follows_symlink_to_directory(
    tmp_path: Path,
) -> None:
    """
    Verify symlinks are followed: symlink to a directory returns
    ``type: "directory"`` and ``canonical_path`` is the target's
    realpath (not the symlink itself).

    This is the load-bearing case for the "symlinks cannot smuggle
    a workspace out of the agent's boundary" guarantee. If the
    canonical_path were the symlink path (not the target), a
    ``cwd: ~/foo`` boundary check would pass for ``~/foo/link →
    /etc``, and the runner would end up in /etc.
    """
    host = _make_host_process()
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real_dir)

    result = host._handle_stat(HostStatFrame(request_id="r_sym", path=str(link)))

    assert result.exists is True
    assert result.type == "directory"
    import os

    assert result.canonical_path == os.path.realpath(real_dir)


def test_handle_stat_dangling_symlink_returns_not_exists(
    tmp_path: Path,
) -> None:
    """
    Verify a symlink pointing at a non-existent target returns
    ``exists: false``.

    Without this collapse, the runner would later fail on chdir
    with a confusing error and no useful surface for the user.
    The design defines this as part of the "exists/not exists"
    contract — see HostStatResultFrame docstring.
    """
    host = _make_host_process()
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "does_not_exist")

    result = host._handle_stat(HostStatFrame(request_id="r_dangling", path=str(dangling)))

    assert result.status == "ok"
    assert result.exists is False
    assert result.canonical_path is None


def test_handle_stat_missing_path_returns_not_exists(
    tmp_path: Path,
) -> None:
    """
    Verify a missing path returns ``exists: false`` (not status
    "failed"). The design treats non-existence as a normal answer,
    not an error — so the route can return a 400 with a clean
    "doesn't exist" message instead of a 500.
    """
    host = _make_host_process()
    missing = tmp_path / "does_not_exist"

    result = host._handle_stat(HostStatFrame(request_id="r_missing", path=str(missing)))

    assert result.status == "ok"
    assert result.exists is False
    assert result.canonical_path is None
    assert result.error is None


def test_handle_stat_permission_denied_returns_not_exists(
    tmp_path: Path,
) -> None:
    """
    Verify a path the host process can't access (EACCES) collapses
    to ``exists: false`` rather than surfacing the EACCES.

    Per the design: v1 collapses ENOENT and EACCES into
    a single answer for simplicity. If we ever distinguish them,
    the wire shape changes (a ``readable`` field gets added);
    this test pins the v1 contract and would fail loud on a
    silent regression.
    """
    host = _make_host_process()
    locked = tmp_path / "locked"
    locked.mkdir()
    # Set permissions to 0 — even the owner cannot stat children.
    # We then ask for a child path to force EACCES rather than
    # ENOENT (the directory itself is still stat-able by its owner).
    import stat as stat_mod

    locked.chmod(0)
    try:
        child = locked / "child"
        result = host._handle_stat(HostStatFrame(request_id="r_eacces", path=str(child)))
        # Many filesystems / kernels return EACCES from stat
        # on the child of a 0-permission dir; some ultra-permissive
        # setups (e.g. macOS as root, certain CI sandboxes) may
        # short-circuit and return ENOENT. Both collapse to
        # exists:false per the design — so we accept either route.
        assert result.status == "ok"
        assert result.exists is False
    finally:
        # Restore so tmp_path cleanup doesn't fail.
        locked.chmod(stat_mod.S_IRWXU)


def test_handle_stat_expands_tilde(tmp_path: Path, monkeypatch) -> None:
    """
    Verify that ``~`` in the input path is expanded to the host
    process owner's home directory.

    The host (not the server) is the source of truth for ``~`` —
    designs/SESSION_WORKSPACE_SELECTION.md. If the host
    handler skipped expansion, agent specs with ``cwd: ~/foo``
    would never resolve and validation would fail on every host.
    """
    # Point HOME at our tmp_path so ~ resolves predictably.
    monkeypatch.setenv("HOME", str(tmp_path))
    target = tmp_path / "subdir"
    target.mkdir()

    host = _make_host_process()
    result = host._handle_stat(HostStatFrame(request_id="r_tilde", path="~/subdir"))

    import os

    assert result.exists is True
    assert result.type == "directory"
    assert result.canonical_path == os.path.realpath(target)


def test_build_runner_env_allowlists_host_env_and_strips_secrets(tmp_path: Path) -> None:
    """
    A spawned runner inherits only allowlisted host env vars — process
    essentials pass through, the host owner's NON-HARNESS secrets do
    not — plus the runner wiring vars. Harness credentials
    (HARNESS_CREDENTIAL_ENV_VARS) are the deliberate exception: the
    host owner provisions those precisely so runners can use them.
    Guards against unrelated host secrets (cloud creds, workspace
    tokens) leaking into every runner subprocess.
    """
    base = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/home/alice",
        "TMPDIR": "/tmp/alice",
        "TEMP": r"C:\Users\alice\temp",
        "TMP": r"C:\Users\alice\temp",
        "LANG": "en_US.UTF-8",
        "LC_CTYPE": "UTF-8",
        "DATABRICKS_CONFIG_PROFILE": "ambient",
        "DATABRICKS_CONFIG_FILE": "/tmp/databrickscfg",
        "DATABRICKS_AUTH_STORAGE": "plaintext",
        "GENIE_HOME": "/home/alice/.genie-work",
        "ANTHROPIC_API_KEY": "sk-harness",
        "IS_SANDBOX": "1",
        "DATABRICKS_TOKEN": "dapi-secret",
        "AWS_SECRET_ACCESS_KEY": "aws-secret",
        "SOME_RANDOM_VAR": "x",
        "OMNIGENT_CLAUDE_SDK_NO_SANDBOX": "1",
        "OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED": "0",
        "OMNIGENT_GOOSE_APPROVAL_GUARD": "0",
        "OMNIGENT_CLAUDE_CODE_ENTRYPOINT": "gateway-client",
        "KUBECONFIG": "/home/alice/.kube/config",
        "SSH_AUTH_SOCK": "/private/tmp/com.apple.launchd.7Qk/Listeners",
        "BROWSER": "www-browser",
        "GIT_SSL_CAINFO": "/etc/openshell-tls/ca-bundle.pem",
        "GIT_SSL_CAPATH": "/etc/openshell-tls/certs",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH": "1",
        "OMNIGENT_BACKGROUND_TITLE_CLAUDE_MODEL": "sonnet",
        "OMNIGENT_DATABRICKS_EXTRA_HEADERS": '{"x-databricks-route-hint": "instance-abc"}',
        "OMNIGENT_LOG_LEVEL": "DEBUG",
        "OMNIGENT_LOG_TO_STDERR": "1",
        "OMNIGENT_LOG_TTY_FD": "9",
        "OMNIGENT_WRAPPER_COMMAND": "isaac omni",
        "OMNIGENT_DEBUG_LOG_CLIENT_SECRET_COMMAND": "credential-helper --format raw",
        "OMNIGENT_MCP_AUTH_STATUS_FILE": "/srv/omnigent/mcp-auth-status.json",
        "OMNIGENT_CHROME_BROWSER_CDP_URL": "http://127.0.0.1:9222",
        "OMNIGENT_CHROME_BROWSER_STATE_FILE": "/srv/omnigent/chrome-browser/state.json",
    }

    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
        initial_auth_token="host-bootstrap-bearer",
        interactive_shells=["zsh", "bash"],
        host_owns_global_cleanup=True,
        harness_tmp_parent=tmp_path / "harness-sockets",
    )

    assert env[RUNNER_INTERACTIVE_SHELLS_ENV_VAR] == '["zsh", "bash"]'

    # Process essentials + the locale family pass through.
    assert env["PATH"] == "/usr/bin:/bin"
    assert env["HOME"] == "/home/alice"
    # The temp dirs pass on every platform, so a runner's terminal dirs sit
    # where its host's orphan sweep looks.
    assert env["TMPDIR"] == "/tmp/alice"
    assert env["TEMP"] == env["TMP"] == r"C:\Users\alice\temp"
    assert env["LANG"] == "en_US.UTF-8"
    assert env["LC_CTYPE"] == "UTF-8"
    # Databricks config selectors are allowlisted ambient passthrough —
    # the ambient value reaches the runner unmodified (no flag override).
    assert env["DATABRICKS_CONFIG_PROFILE"] == "ambient"
    assert env["DATABRICKS_CONFIG_FILE"] == "/tmp/databrickscfg"
    # The token-storage backend selector forwards too — without it the runner
    # falls back to the ~/.databrickscfg default and can read a different token
    # store than the host/daemon, failing to mint a token (runner tunnel 401).
    assert env["DATABRICKS_AUTH_STORAGE"] == "plaintext"
    # Genie reads its sign-in from this home; the runner must copy the same one.
    assert env["GENIE_HOME"] == "/home/alice/.genie-work"
    assert env["OMNIGENT_DEBUG_LOG_CLIENT_SECRET_COMMAND"] == "credential-helper --format raw"
    # Harness credentials forward — they exist FOR the runner's
    # harnesses (laptop: exported keys; managed sandbox: the
    # deployment's injected provider secrets).
    assert env["ANTHROPIC_API_KEY"] == "sk-harness"
    # The sandbox-image environment descriptor forwards: Claude Code
    # needs it to allow --dangerously-skip-permissions under root in
    # sandbox containers. Only the baked host image ever sets it.
    assert env["IS_SANDBOX"] == "1"
    # The claude-sdk sandbox bypass flag forwards — it is read inside the
    # harness, so a bare ``OMNIGENT_CLAUDE_SDK_NO_SANDBOX=1 omnigent run …``
    # must reach the runner without also forcing
    # ``OMNIGENT_RUNNER_ENV_PASSTHROUGH=OMNIGENT_CLAUDE_SDK_NO_SANDBOX``.
    assert env["OMNIGENT_CLAUDE_SDK_NO_SANDBOX"] == "1"
    assert env["OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED"] == "0"
    assert env["OMNIGENT_GOOSE_APPROVAL_GUARD"] == "0"
    # The claude-sdk harness sends this as the Claude CLI entrypoint.
    assert env["OMNIGENT_CLAUDE_CODE_ENTRYPOINT"] == "gateway-client"
    # The executor must read the same MCP sign-in status file the host lists.
    assert env["OMNIGENT_MCP_AUTH_STATUS_FILE"] == "/srv/omnigent/mcp-auth-status.json"
    # The runner's Chrome browser bridge attaches to this loopback DevTools address.
    assert env["OMNIGENT_CHROME_BROWSER_CDP_URL"] == "http://127.0.0.1:9222"
    # ...and records which session owns which tab in the host's state file.
    assert env["OMNIGENT_CHROME_BROWSER_STATE_FILE"] == "/srv/omnigent/chrome-browser/state.json"
    # KUBECONFIG is a filesystem path (not a secret) — kubectl, helm, k9s
    # need it to resolve the user's cluster contexts and namespaces.
    assert env["KUBECONFIG"] == "/home/alice/.kube/config"
    # SSH_AUTH_SOCK is a socket path on the same footing. Dropping it leaves
    # every runner-spawned context without ssh-agent auth, so git-over-SSH and
    # SSH-cert tooling fail with "dial unix: missing address".
    assert env["SSH_AUTH_SOCK"] == "/private/tmp/com.apple.launchd.7Qk/Listeners"
    # BROWSER names the user's URL opener; dropping it sends CLI logins in the
    # runner to a local browser instead of the one the user configured.
    assert env["BROWSER"] == "www-browser"
    # git's CA paths are trust stores, not secrets; git ignores SSL_CERT_FILE.
    assert env["GIT_SSL_CAINFO"] == "/etc/openshell-tls/ca-bundle.pem"
    assert env["GIT_SSL_CAPATH"] == "/etc/openshell-tls/certs"
    # CLAUDE_CODE_SKIP_BEDROCK_AUTH disables AWS SigV4 auth for LiteLLM
    # proxies — a non-secret boolean, same rationale as CLAUDE_CODE_USE_BEDROCK.
    assert env["CLAUDE_CODE_SKIP_BEDROCK_AUTH"] == "1"
    # The runner's background-title service reads this model override.
    assert env["OMNIGENT_BACKGROUND_TITLE_CLAUDE_MODEL"] == "sonnet"
    # Opaque request-routing headers forward host→runner so the runner's tunnel
    # and server callbacks reach the same server instance the host registered on
    # (without the operator also listing it in OMNIGENT_RUNNER_ENV_PASSTHROUGH).
    assert (
        env["OMNIGENT_DATABRICKS_EXTRA_HEADERS"] == '{"x-databricks-route-hint": "instance-abc"}'
    )
    # Process logging controls forward so host-spawned runners honor --debug
    # and --log-to-stderr.
    assert env["OMNIGENT_LOG_LEVEL"] == "DEBUG"
    assert env["OMNIGENT_LOG_TO_STDERR"] == "1"
    assert env["OMNIGENT_LOG_TTY_FD"] == "9"
    # Runner-side CLI hints name the wrapper the user runs.
    assert env["OMNIGENT_WRAPPER_COMMAND"] == "isaac omni"
    # Non-harness secrets are stripped — the point of the allowlist.
    assert "DATABRICKS_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    # Non-allowlisted vars are dropped (allowlist, not denylist).
    assert "SOME_RANDOM_VAR" not in env
    # Runner wiring is layered on.
    assert env["RUNNER_SERVER_URL"] == "http://server"
    assert env[RUNNER_ID_ENV_VAR] == "runner_abc"
    assert env[RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR] == "tok"
    assert env[RUNNER_DELEGATED_AUTH_ENV_VAR] == "1"
    assert env[RUNNER_INITIAL_AUTH_TOKEN_ENV_VAR] == "host-bootstrap-bearer"
    assert env[RUNNER_WORKSPACE_ENV_VAR] == "/ws"
    assert env[RUNNER_PARENT_PID_ENV_VAR] == "42"
    assert env[HARNESS_TMP_PARENT_ENV_VAR] == str((tmp_path / "harness-sockets").resolve())
    assert env[RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR] == "1"


def test_build_runner_env_omits_cleanup_owner_without_active_janitor() -> None:
    env = _build_runner_env(
        {},
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    assert RUNNER_HOST_OWNS_GLOBAL_CLEANUP_ENV_VAR not in env


def test_build_runner_env_resolves_relative_auth_status_file_in_host_cwd(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The runner starts in the session workspace, so a relative override is anchored here."""
    host_cwd = tmp_path / "host"
    host_cwd.mkdir()
    monkeypatch.chdir(host_cwd)
    env = _build_runner_env(
        {"OMNIGENT_MCP_AUTH_STATUS_FILE": "status.json"},
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace=str(tmp_path / "workspace"),
        parent_pid=42,
    )

    assert env["OMNIGENT_MCP_AUTH_STATUS_FILE"] == str(Path.cwd() / "status.json")


@pytest.mark.skipif(sys.platform == "win32", reason="Symlink path is POSIX-only.")
async def test_build_runner_env_preserves_short_symlink_spelling(tmp_path: Path) -> None:
    target = tmp_path / "private" / "tmp"
    target.mkdir(parents=True)
    short_root = tmp_path / "tmp"
    short_root.symlink_to(target, target_is_directory=True)

    env = _build_runner_env(
        {},
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
        harness_tmp_parent=short_root,
    )

    assert env[HARNESS_TMP_PARENT_ENV_VAR] == str(short_root)
    assert env[HARNESS_TMP_PARENT_ENV_VAR] != str(target.resolve())


def test_build_runner_env_forwards_harness_credentials_and_endpoints() -> None:
    """
    Every var in HARNESS_CREDENTIAL_ENV_VARS forwards when present —
    keys AND endpoint wiring (base URLs travel with their credentials
    or gateway setups break in confusing ways). Absent vars are simply
    not set rather than defaulted.
    """
    from omnigent.host.connect import HARNESS_CREDENTIAL_ENV_VARS

    base = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "ANTHROPIC_API_KEY": "sk-a",
        "ANTHROPIC_BASE_URL": "https://gateway.example.com/anthropic",
        "ANTHROPIC_MODEL": "gateway-served-claude",
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-sub",
        "CODEX_ACCESS_TOKEN": "codex-workspace-token",
        "OPENAI_API_KEY": "sk-o",
        "OPENAI_BASE_URL": "https://gateway.example.com/openai",
        "GEMINI_API_KEY": "g-key",
        "AWS_BEARER_TOKEN_BEDROCK": "absk-fwd",
        "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock-runtime.us-east-1.amazonaws.com",
        # An unrelated secret must never ride the credential set.
        "MY_UNRELATED_SECRET": "leak-me-not",
    }

    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        # The gateway model pin travels with the key/endpoint — without it a
        # LiteLLM-style gateway session launches Claude Code model-less and
        # the gateway rejects Claude Code's own default model.
        "ANTHROPIC_MODEL",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_ACCESS_TOKEN",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "GEMINI_API_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "ANTHROPIC_BEDROCK_BASE_URL",
    ):
        # Pins each conventional name into the default set — dropping
        # one breaks that harness's credentials on managed sandboxes.
        assert name in HARNESS_CREDENTIAL_ENV_VARS
        assert env[name] == base[name]
    # ANTHROPIC_AUTH_TOKEN wasn't in base: present in the default set
    # but never invented into the env.
    assert "ANTHROPIC_AUTH_TOKEN" in HARNESS_CREDENTIAL_ENV_VARS
    assert "ANTHROPIC_AUTH_TOKEN" not in env
    # A secret not on the credential set / allowlist is not forwarded.
    assert "MY_UNRELATED_SECRET" not in env


def test_build_runner_env_forwards_omnigent_prefixed_harness_credentials() -> None:
    """Prefixed harness credential aliases forward without creating raw names."""
    from omnigent.host.connect import HARNESS_CREDENTIAL_ENV_VARS

    base = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "OMNIGENT_ANTHROPIC_API_KEY": "sk-prefixed",
    }

    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    assert "OMNIGENT_ANTHROPIC_API_KEY" in HARNESS_CREDENTIAL_ENV_VARS
    assert env["OMNIGENT_ANTHROPIC_API_KEY"] == "sk-prefixed"
    assert "ANTHROPIC_API_KEY" not in env


def test_build_runner_env_passthrough_extends_forwarded_set() -> None:
    """
    OMNIGENT_RUNNER_ENV_PASSTHROUGH names EXTRA vars to forward (for
    `providers:`-config `env:` refs and custom gateway wiring) without
    opening the allowlist to anything unnamed.
    """
    base = {
        "PATH": "/usr/bin",
        "HOME": "/root",
        "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "MY_GATEWAY_TOKEN, MY_GATEWAY_URL",
        "MY_GATEWAY_TOKEN": "tok-123",
        "MY_GATEWAY_URL": "https://llm.internal.example.com",
        "UNLISTED_SECRET": "nope",
    }

    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    # Named extras forward (whitespace around commas tolerated).
    assert env["MY_GATEWAY_TOKEN"] == "tok-123"
    assert env["MY_GATEWAY_URL"] == "https://llm.internal.example.com"
    # Anything unnamed stays behind the allowlist.
    assert "UNLISTED_SECRET" not in env


def test_build_runner_env_session_env_bypasses_allowlist_and_overrides_daemon_values() -> None:
    """Forwarded values bypass the allowlist and replace the daemon's own copies."""
    env = _build_runner_env(
        {"PATH": "/usr/bin", "SSH_AUTH_SOCK": "/tmp/daemon-agent.sock"},
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
        session_env={
            "SSH_AUTH_SOCK": "/tmp/pane-agent.sock",
            "ARCATERM_CAPABILITY": "capability-for-pane-1",
        },
    )

    assert env["SSH_AUTH_SOCK"] == "/tmp/pane-agent.sock"
    assert env["ARCATERM_CAPABILITY"] == "capability-for-pane-1"
    assert env["RUNNER_SERVER_URL"] == "http://server"
    assert env["OMNIGENT_RUNNER_SESSION_ENV_NAMES"] == "ARCATERM_CAPABILITY,SSH_AUTH_SOCK"


def test_dispatch_trace_context_reaches_runner_but_not_daemon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The dispatch-blessed caller trace context must reach runner (and thus
    harness) subprocesses via the OMNIGENT_OTEL_ allowlist prefix, but a
    long-lived host daemon must NOT inherit it: the daemon outlives the
    dispatch and is reused, so a stale caller context stuck to it would
    funnel every later run into the first caller's dead trace.
    """
    from omnigent.cli import _build_host_daemon_env
    from omnigent.runtime.telemetry import (
        DISPATCH_TRACEPARENT_ENV_VAR,
        DISPATCH_TRACESTATE_ENV_VAR,
    )

    traceparent = "00-9fb2e1cf8fbe9c5ecb7742f04c351500-662a3348b2576ccf-01"

    runner_env = _build_runner_env(
        {
            "PATH": "/usr/bin:/bin",
            DISPATCH_TRACEPARENT_ENV_VAR: traceparent,
            DISPATCH_TRACESTATE_ENV_VAR: "vendor=abc",
        },
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )
    assert runner_env[DISPATCH_TRACEPARENT_ENV_VAR] == traceparent
    assert runner_env[DISPATCH_TRACESTATE_ENV_VAR] == "vendor=abc"

    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv(DISPATCH_TRACEPARENT_ENV_VAR, traceparent)
    monkeypatch.setenv(DISPATCH_TRACESTATE_ENV_VAR, "vendor=abc")
    for server_url in (None, "https://example.databricksapps.com"):
        daemon_env = _build_host_daemon_env(server_url=server_url)
        assert DISPATCH_TRACEPARENT_ENV_VAR not in daemon_env
        assert DISPATCH_TRACESTATE_ENV_VAR not in daemon_env


@pytest.mark.parametrize("server", [None, "https://server.example.test"])
@pytest.mark.parametrize(
    "credential_name", ["DATABRICKS_LINEAR_API_KEY", "GITLAB_TOKEN", "GLAB_TOKEN"]
)
def test_build_runner_env_passthrough_survives_daemon_hop(
    monkeypatch: pytest.MonkeyPatch,
    server: str | None,
    credential_name: str,
) -> None:
    """OMNIGENT_RUNNER_ENV_PASSTHROUGH forwards a named var through BOTH hops.

    The env crosses two strips: CLI→daemon
    (``_build_host_daemon_env``) then daemon→runner (``_build_runner_env``). The
    control var must survive the first hop or the second never sees the names it
    lists. Only a named credential must reach the runner.
    """
    from omnigent.cli import _build_host_daemon_env

    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", credential_name)
    monkeypatch.setenv(credential_name, "test-secret")
    monkeypatch.setenv("DATABRICKS_UNNAMED", "should-not-forward")

    daemon_env = _build_host_daemon_env(server_url=server)
    # The first hop must keep the control var (regression guard for the remote no-op).
    assert daemon_env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] == credential_name

    runner_env = _build_runner_env(
        daemon_env,
        server_url=server or "http://localhost:8000",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    # The named var reaches the runner; an unnamed one does not.
    assert runner_env[credential_name] == "test-secret"
    assert "DATABRICKS_UNNAMED" not in runner_env


@pytest.mark.parametrize("server_url", [None, "https://example.databricksapps.com"])
def test_host_settings_survive_daemon_and_runner_hops(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, server_url: str | None
) -> None:
    from omnigent.cli import _build_host_daemon_env

    selectors = {
        "OMNIGENT_HOST_SANDBOX_BACKEND": "phoenix-kubernetes",
        "GLAB_CONFIG_DIR": str(tmp_path / "glab"),
        "GITLAB_HOST": "git.example.test:8443",
        "GLAB_HOST": "git.example.test:8443",
        "GH_CONFIG_DIR": str(tmp_path / "gh"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_CONFIG_DIRS": str(tmp_path / "system-config"),
    }
    for name, value in selectors.items():
        monkeypatch.setenv(name, value)
    for name in ("GITLAB_TOKEN", "GLAB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.setenv(name, "must-not-forward")
    monkeypatch.delenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", raising=False)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    daemon_env = _build_host_daemon_env(server_url=server_url)
    runner_env = _build_runner_env(
        daemon_env,
        server_url=server_url or "http://localhost:8000",
        runner_id="runner_abc",
        binding_token="tok",
        workspace=str(tmp_path),
        parent_pid=42,
    )
    for env in (daemon_env, runner_env):
        for name, value in selectors.items():
            assert env[name] == value
        for name in ("GITLAB_TOKEN", "GLAB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
            assert name not in env


@pytest.mark.parametrize("server_url", [None, "https://example.databricksapps.com"])
@pytest.mark.parametrize("setting", [None, "1", "0"])
async def test_harness_stderr_opt_in_survives_daemon_and_runner_hops(
    monkeypatch: pytest.MonkeyPatch,
    server_url: str | None,
    setting: str | None,
) -> None:
    """Forward an explicit capture setting without enabling capture by default."""
    from omnigent.cli import _build_host_daemon_env

    flag_name = "OMNIGENT_HARNESS_STDERR_ENABLED"
    sibling_name = "OMNIGENT_HARNESS_STDERR_UNRELATED"
    monkeypatch.delenv(flag_name, raising=False)
    monkeypatch.delenv("OMNIGENT_RUNNER_ENV_PASSTHROUGH", raising=False)
    monkeypatch.setenv(sibling_name, "must-not-forward")
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    if setting is not None:
        monkeypatch.setenv(flag_name, setting)

    daemon_env = _build_host_daemon_env(server_url=server_url)
    runner_env = _build_runner_env(
        daemon_env,
        server_url=server_url or "http://localhost:8000",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    for env in (daemon_env, runner_env):
        if setting is None:
            assert flag_name not in env
        else:
            assert env[flag_name] == setting
    assert sibling_name not in runner_env


def test_build_runner_env_preserves_ambient_databricks_profile() -> None:
    """
    Ambient Databricks profile/config-file selectors reach host runners.

    Databricks SDK resolution honors ``DATABRICKS_CONFIG_PROFILE`` and
    ``DATABRICKS_CONFIG_FILE``. If the host strips either selector, a
    native Codex runner can fail to resolve a profile that works in the
    user's shell.
    """
    env = _build_runner_env(
        {
            "PATH": "/usr/bin:/bin",
            "DATABRICKS_CONFIG_PROFILE": "oss",
            "DATABRICKS_CONFIG_FILE": "/tmp/databrickscfg",
        },
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    assert env["DATABRICKS_CONFIG_PROFILE"] == "oss"
    assert env["DATABRICKS_CONFIG_FILE"] == "/tmp/databrickscfg"


def test_build_runner_env_propagates_data_dir_paths_not_db_uri() -> None:
    """
    The runtime data/config-dir PATH vars propagate to runners so the whole
    local chain agrees on where config + data live, but the DB URI (which may
    embed a password) does not.

    Regression guard: ``OMNIGENT_CONFIG_HOME`` was absent from the
    allowlist, so the daemon/runner used ``~/.omnigent`` while a CLI run
    under an isolated config home read the local-server pidfile elsewhere —
    discovery then timed out (the e2e ``OMNIGENT_CONFIG_HOME`` isolation
    case). A failure of the first two asserts means that regression is back;
    a failure of the third means a DB secret can now leak into a (possibly
    hosted) runner.
    """
    base = {
        "PATH": "/usr/bin:/bin",
        "OMNIGENT_CONFIG_HOME": "/tmp/iso-home",
        "OMNIGENT_DATA_DIR": "/tmp/iso-data",
        "OMNIGENT_DATABASE_URI": "postgresql://user:pw@host/db",
    }

    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )

    # Path vars propagate — they're how the runner finds the same config/data
    # dir the CLI + daemon + local server use.
    assert env["OMNIGENT_CONFIG_HOME"] == "/tmp/iso-home"
    assert env["OMNIGENT_DATA_DIR"] == "/tmp/iso-data"
    # The DB URI is NOT propagated — it may carry credentials and a runner
    # (hosted or local) has no business holding the server's DB connection.
    assert "OMNIGENT_DATABASE_URI" not in env


def test_build_runner_env_propagates_disable_keyring() -> None:
    """``OMNIGENT_DISABLE_KEYRING`` propagates so the runner resolves
    ``keychain:`` secret refs against the SAME backend the CLI configured.

    Regression guard: with the flag set, ``configure harnesses`` stores pasted
    API keys via the FILE backend (``secrets.json``) and writes
    ``keychain:<name>`` refs. If the flag didn't reach the runner it would fall
    back to the OS keyring and fail with "no stored secret named …" for a key
    the CLI just saved — the headless / file-backend deploy case (and the exact
    failure hit while trying the first-run flow).
    """
    base = {"PATH": "/usr/bin:/bin", "OMNIGENT_DISABLE_KEYRING": "1"}
    env = _build_runner_env(
        base,
        server_url="http://server",
        runner_id="runner_abc",
        binding_token="tok",
        workspace="/ws",
        parent_pid=42,
    )
    assert env["OMNIGENT_DISABLE_KEYRING"] == "1"


# ── host.list_dir handler ───────────────────────────────


def test_handle_list_dir_returns_sorted_entries(tmp_path: Path) -> None:
    """
    Verify ``_handle_list_dir`` returns entries sorted by name with
    correct types and sizes.

    Sorted order matters for the Web UI tree (stable rendering)
    and for cursor-based pagination across pages.
    """
    host = _make_host_process()
    (tmp_path / "src").mkdir()
    (tmp_path / "README.md").write_text("hello")
    (tmp_path / "build").mkdir()

    result = host._handle_list_dir(HostListDirFrame(request_id="r1", path=str(tmp_path)))

    assert isinstance(result, HostListDirResultFrame)
    assert result.status == "ok"
    assert result.error is None
    names = [e.name for e in result.entries]
    # Sorted by name — order pinned so cursor pagination is stable.
    assert names == ["README.md", "build", "src"]

    # Type classification.
    by_name = {e.name: e for e in result.entries}
    assert by_name["src"].type == "directory"
    assert by_name["build"].type == "directory"
    assert by_name["README.md"].type == "file"

    # Size only set for files.
    assert by_name["README.md"].bytes == 5  # len("hello")
    assert by_name["src"].bytes is None
    assert by_name["build"].bytes is None


def test_handle_list_dir_missing_path_returns_error(tmp_path: Path) -> None:
    """
    Verify a missing path returns ``status: "ok"`` with an error
    message rather than ``status: "failed"``.

    The design treats missing as a normal answer (so the route
    layer maps it to a 404 with the descriptive error). If we
    surfaced ``status: "failed"`` instead, every missing-directory
    browse would 500.
    """
    host = _make_host_process()
    missing = tmp_path / "does_not_exist"

    result = host._handle_list_dir(HostListDirFrame(request_id="r2", path=str(missing)))

    assert result.status == "ok"
    assert result.error == "path does not exist"
    assert result.entries == []


def test_handle_list_dir_on_file_returns_error(tmp_path: Path) -> None:
    """
    Verify list_dir on a regular file returns "not a directory"
    rather than crashing.

    Without this guard, a user clicking on a file in the picker
    would get a 500 instead of a clear "not a directory" message.
    """
    host = _make_host_process()
    target = tmp_path / "file.txt"
    target.write_text("hi")

    result = host._handle_list_dir(HostListDirFrame(request_id="r3", path=str(target)))

    assert result.status == "ok"
    assert "not a directory" in (result.error or "")
    assert result.entries == []


def test_handle_list_dir_follows_symlink_to_directory(tmp_path: Path) -> None:
    """
    Verify list_dir on a symlinked directory follows the link.

    Same posture as host.stat: symlinks are followed, type
    classification reflects the target. Without this, the picker
    would silently fail to enter symlinked directories.
    """
    host = _make_host_process()
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    (real_dir / "child.txt").write_text("data")
    link = tmp_path / "link"
    link.symlink_to(real_dir)

    result = host._handle_list_dir(HostListDirFrame(request_id="r4", path=str(link)))

    assert result.status == "ok"
    assert len(result.entries) == 1
    assert result.entries[0].name == "child.txt"


def test_handle_list_dir_skips_dangling_symlink_per_entry(
    tmp_path: Path,
) -> None:
    """
    Verify per-entry ``OSError`` (e.g. dangling symlink) is silently
    skipped rather than failing the whole listing.

    Matches the runner's ``list_dir`` posture: a single broken
    symlink in a large directory shouldn't prevent the user from
    seeing the rest. Without the per-entry try/except in the
    handler, a dangling symlink in a project's tree would 500
    every browse of that directory.
    """
    host = _make_host_process()
    good_file = tmp_path / "good.txt"
    good_file.write_text("ok")
    dangling = tmp_path / "dangling"
    dangling.symlink_to(tmp_path / "missing_target")

    result = host._handle_list_dir(HostListDirFrame(request_id="r5", path=str(tmp_path)))

    assert result.status == "ok"
    names = [e.name for e in result.entries]
    # Good entry survived; dangling was silently skipped.
    assert "good.txt" in names
    assert "dangling" not in names


@pytest.mark.skipif(sys.platform == "darwin", reason="APFS rejects non-UTF-8 file names")
def test_handle_list_dir_skips_a_name_that_is_not_utf8(tmp_path: Path) -> None:
    """
    A file name with invalid UTF-8 bytes doesn't fail the whole listing.

    ``os.scandir`` surrogate-escapes such a name, which the server can't
    encode into its JSON response, so every browse of the directory 500'd.
    """
    host = _make_host_process()
    (tmp_path / "good.txt").write_text("ok")
    (tmp_path / os.fsdecode(b"report-\xb2.txt")).write_text("latin-1 name")

    result = host._handle_list_dir(HostListDirFrame(request_id="r6", path=str(tmp_path)))

    assert result.status == "ok"
    assert [e.name for e in result.entries] == ["good.txt"]
    encode_host_frame(result).encode("utf-8")


def test_handle_list_dir_expands_tilde(tmp_path: Path, monkeypatch) -> None:
    """
    Verify ``~`` in the input path is expanded against the host
    process owner's home.

    The host owns ``~`` resolution; the server passes tildes
    through unchanged (designs/SESSION_WORKSPACE_SELECTION.md).
    Without expansion, ``~/projects`` would become a
    literal subdir named ``~`` and fail with ENOENT.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "subdir").mkdir()
    (tmp_path / "subdir" / "x.txt").write_text("data")

    host = _make_host_process()
    result = host._handle_list_dir(HostListDirFrame(request_id="r6", path="~/subdir"))

    assert result.status == "ok"
    assert len(result.entries) == 1
    assert result.entries[0].name == "x.txt"


def test_handle_list_dir_pagination_after_cursor(tmp_path: Path) -> None:
    """
    Verify that ``after`` cursor returns entries strictly after
    the cursor.

    Cursors are entry paths so they survive concurrent directory
    mutations between calls. Without this, the Web UI's "next
    page" button would silently return the same page or skip
    entries.
    """
    host = _make_host_process()
    for name in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt"):
        (tmp_path / name).write_text("x")

    result = host._handle_list_dir(
        HostListDirFrame(
            request_id="r7",
            path=str(tmp_path),
            limit=2,
            after=str(tmp_path / "b.txt"),
        )
    )

    assert result.status == "ok"
    names = [e.name for e in result.entries]
    # After "b.txt", next two are "c.txt" and "d.txt".
    assert names == ["c.txt", "d.txt"]
    assert result.has_more is True  # "e.txt" still remains


def test_handle_list_dir_pagination_before_cursor_returns_previous_page(
    tmp_path: Path,
) -> None:
    """
    Verify that ``before`` returns the page immediately before the cursor.

    Backward pagination should take the tail of the bounded slice, not the
    first entries in the directory. Otherwise a request for the page before
    "e.txt" returns "a.txt", "b.txt" instead of "c.txt", "d.txt".
    """
    host = _make_host_process()
    for name in ("a.txt", "b.txt", "c.txt", "d.txt", "e.txt"):
        (tmp_path / name).write_text("x")

    middle = host._handle_list_dir(
        HostListDirFrame(
            request_id="r_before_middle",
            path=str(tmp_path),
            limit=2,
            before=str(tmp_path / "e.txt"),
        )
    )

    assert middle.status == "ok"
    assert [e.name for e in middle.entries] == ["c.txt", "d.txt"]
    assert middle.has_more is True

    first = host._handle_list_dir(
        HostListDirFrame(
            request_id="r_before_first",
            path=str(tmp_path),
            limit=2,
            before=str(tmp_path / "c.txt"),
        )
    )

    assert first.status == "ok"
    assert [e.name for e in first.entries] == ["a.txt", "b.txt"]
    assert first.has_more is False


def test_handle_list_dir_pagination_last_page_has_more_false(
    tmp_path: Path,
) -> None:
    """
    Verify ``has_more=False`` on the last page.

    The Web UI uses ``has_more`` to decide whether to render the
    "next page" button. If we always returned ``True``, the user
    would click forever past the end of the listing.
    """
    host = _make_host_process()
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("x")

    result = host._handle_list_dir(HostListDirFrame(request_id="r8", path=str(tmp_path), limit=10))

    assert result.status == "ok"
    assert len(result.entries) == 2
    assert result.has_more is False


async def test_dispatch_clone_repository_keeps_orphan_reaper_paused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The clone worker owns its git exit status until it finishes."""
    host = _make_host_process()
    started = threading.Event()
    release = threading.Event()
    destination = str(tmp_path / "app")

    def _clone(frame: HostCloneRepositoryFrame) -> HostCloneRepositoryResultFrame:
        started.set()
        if not release.wait(timeout=1.0):
            raise AssertionError("test did not release the clone worker")
        return HostCloneRepositoryResultFrame(
            request_id=frame.request_id, status="ok", path=frame.path
        )

    monkeypatch.setattr("omnigent.host.connect.clone_repository", _clone)
    tunnel = _FakeTunnel()
    request = HostCloneRepositoryFrame(
        request_id="clone-1", url="https://git.example.com/team/app.git", path=destination
    )
    dispatch = asyncio.create_task(host._dispatch_host_frame(tunnel, request))  # type: ignore[arg-type]
    assert await asyncio.to_thread(started.wait, 1.0)
    assert host._owned_subprocess_ops == 1

    release.set()
    await dispatch
    assert host._owned_subprocess_ops == 0
    assert decode_host_frame(tunnel.sent[0]) == HostCloneRepositoryResultFrame(
        request_id="clone-1", status="ok", path=destination
    )


# ── host.create_dir handler ─────────────────────────────


def test_handle_create_dir_creates_directory(tmp_path: Path) -> None:
    """
    Verify ``_handle_create_dir`` makes the directory and returns its
    absolute path.

    This is the picker's "New folder" happy path — the returned path
    is what the picker navigates into afterward.
    """
    host = _make_host_process()
    target = tmp_path / "new-app"

    result = host._handle_create_dir(HostCreateDirFrame(request_id="m1", path=str(target)))

    assert isinstance(result, HostCreateDirResultFrame)
    assert result.status == "ok"
    assert result.error is None
    assert result.path == str(target)
    assert target.is_dir()


def test_handle_create_dir_creates_missing_parents(tmp_path: Path) -> None:
    """
    Verify missing parent directories are created (``os.makedirs``).

    Lets the picker accept a nested name like ``a/b/c`` in one go
    rather than forcing the user to create each level.
    """
    host = _make_host_process()
    target = tmp_path / "a" / "b" / "c"

    result = host._handle_create_dir(HostCreateDirFrame(request_id="m2", path=str(target)))

    assert result.status == "ok"
    assert target.is_dir()


def test_handle_create_dir_existing_returns_error_not_failed(tmp_path: Path) -> None:
    """
    Verify creating an existing directory returns ``status: "ok"`` with
    an "already exists" error rather than ``status: "failed"``.

    The route maps a non-empty ``error`` to a 409 so the picker shows
    "directory already exists" inline; surfacing ``failed`` would 502
    instead.
    """
    host = _make_host_process()
    existing = tmp_path / "dup"
    existing.mkdir()

    result = host._handle_create_dir(HostCreateDirFrame(request_id="m3", path=str(existing)))

    assert result.status == "ok"
    assert result.error == "directory already exists"
    assert result.path is None


def test_handle_create_dir_leaf_is_file_reports_file_not_directory(tmp_path: Path) -> None:
    """
    Verify a regular file at the target path reports a file, not a
    directory.

    ``os.makedirs`` raises ``FileExistsError`` for both an existing
    directory and an existing file; the handler must distinguish them
    so the picker doesn't mislabel "a file is in the way" as
    "directory already exists".
    """
    host = _make_host_process()
    a_file = tmp_path / "taken"
    a_file.write_text("hi")

    result = host._handle_create_dir(HostCreateDirFrame(request_id="m3b", path=str(a_file)))

    assert result.status == "ok"
    assert result.error == "a file already exists at that path"
    assert result.path is None


def test_handle_create_dir_parent_is_file_returns_error(tmp_path: Path) -> None:
    """
    Verify creating under a path whose parent is a regular file returns
    a clean error rather than crashing.
    """
    host = _make_host_process()
    a_file = tmp_path / "file.txt"
    a_file.write_text("hi")
    target = a_file / "child"

    result = host._handle_create_dir(HostCreateDirFrame(request_id="m4", path=str(target)))

    assert result.status == "ok"
    assert "not a directory" in (result.error or "")
    assert result.path is None


def test_handle_create_dir_expands_tilde(tmp_path: Path, monkeypatch) -> None:
    """
    Verify ``~`` expands against the host process owner's home.

    The host owns ``~`` resolution; without expansion ``~/scratch``
    would become a literal ``~`` subdir of the process cwd.
    """
    monkeypatch.setenv("HOME", str(tmp_path))

    host = _make_host_process()
    result = host._handle_create_dir(HostCreateDirFrame(request_id="m5", path="~/scratch"))

    assert result.status == "ok"
    assert (tmp_path / "scratch").is_dir()
    assert result.path == str(tmp_path / "scratch")


# ── host.install_harness handler ────────────────────────


async def test_handle_refresh_harnesses_bypasses_cache_and_returns_fresh_maps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A forced refresh invalidates CLI probe caches before the full re-probe."""
    import omnigent.host.connect as connect

    calls: list[str] = []

    def _invalidate() -> None:
        calls.append("invalidate")

    async def _configured(*, startup: bool) -> dict[str, bool]:
        calls.append("configured")
        return {"codex-native": True}

    async def _gateway(*, startup: bool) -> dict[str, bool]:
        calls.append("gateway")
        return {"codex-native": False}

    async def _accounts(*, explicit_refresh: bool) -> dict[str, object]:
        assert explicit_refresh is True
        calls.append("accounts")
        return {}

    monkeypatch.setattr(connect, "invalidate_harness_probe_caches", _invalidate)
    host = _make_host_process()
    monkeypatch.setattr(host, "_probe_configured_harnesses", _configured)
    monkeypatch.setattr(host, "_probe_gateway_inference", _gateway)
    monkeypatch.setattr(host, "_probe_harness_accounts", _accounts)

    result = await host._handle_refresh_harnesses(
        HostRefreshHarnessesFrame(request_id="refresh-1")
    )

    assert isinstance(result, HostRefreshHarnessesResultFrame)
    assert result.status == "ok"
    assert result.configured_harnesses == {"codex-native": True}
    assert result.gateway_inference == {"codex-native": False}
    assert calls[0] == "invalidate"
    assert set(calls[1:]) == {"accounts", "configured", "gateway"}


async def test_handle_refresh_harnesses_fails_when_readiness_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()
    monkeypatch.setattr(
        host,
        "_probe_configured_harnesses",
        lambda *, startup: asyncio.sleep(0, result=None),
    )
    monkeypatch.setattr(
        host,
        "_probe_gateway_inference",
        lambda *, startup: asyncio.sleep(0, result={}),
    )
    monkeypatch.setattr(
        host,
        "_probe_harness_accounts",
        lambda *, explicit_refresh: asyncio.sleep(0, result={}),
    )

    result = await host._handle_refresh_harnesses(
        HostRefreshHarnessesFrame(request_id="refresh-failed")
    )

    assert result.status == "failed"
    assert result.configured_harnesses is None


async def test_dispatch_refresh_harnesses_updates_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refresh dispatch publishes the result and updates readiness."""
    host = _make_host_process()
    request = HostRefreshHarnessesFrame(request_id="refresh-dispatch-1")
    result = HostRefreshHarnessesResultFrame(
        request_id=request.request_id,
        status="ok",
        configured_harnesses={"codex-native": True},
        gateway_inference={"codex-native": False},
    )

    async def _refresh(frame: HostRefreshHarnessesFrame) -> HostRefreshHarnessesResultFrame:
        return result

    monkeypatch.setattr(host, "_handle_refresh_harnesses", _refresh)
    tunnel = _FakeTunnel()

    await host._dispatch_host_frame(tunnel, request)  # type: ignore[arg-type]

    assert decode_host_frame(tunnel.sent[0]) == result
    assert host._configured_harnesses == {"codex-native": True}
    assert host._gateway_inference == {"codex-native": False}


async def test_startup_capability_discovery_does_not_probe_accounts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()

    async def _configured(*, startup: bool) -> dict[str, bool]:
        return {"codex": True}

    async def _gateway(*, startup: bool) -> dict[str, bool]:
        return {"codex": False}

    async def _accounts(*, explicit_refresh: bool) -> dict[str, object]:
        raise AssertionError("account probes must not run during startup discovery")

    monkeypatch.setattr(host, "_probe_configured_harnesses", _configured)
    monkeypatch.setattr(host, "_probe_gateway_inference", _gateway)
    monkeypatch.setattr(host, "_probe_harness_accounts", _accounts)

    await host._initialize_capabilities()

    assert host._configured_harnesses == {"codex": True}
    assert host._harness_accounts is None


async def test_connected_host_never_probes_accounts_without_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()
    host._capabilities_initialized = True
    host._configured_harnesses = {"codex": True}
    probe = AsyncMock(side_effect=AssertionError("unexpected account probe"))
    monkeypatch.setattr(host, "_probe_harness_accounts", probe)
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_REFRESH_INTERVAL_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect.HARNESS_READINESS_FULL_REFRESH_INTERVAL_S", 3600.0)
    tunnel = _BlockingTunnel()

    serve_task = asyncio.create_task(host._serve_frames(tunnel))  # type: ignore[arg-type]
    try:
        await asyncio.wait_for(tunnel.first_send.wait(), timeout=1)
        await asyncio.sleep(0.05)
    finally:
        await _cancel(serve_task)

    probe.assert_not_called()
    hello = decode_host_frame(tunnel.sent[0])
    assert isinstance(hello, HostHelloFrame)
    assert hello.harness_accounts is None


async def test_probe_accounts_frame_runs_once_and_returns_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()
    probe = AsyncMock(return_value={"codex": {"kind": "chatgpt"}})
    monkeypatch.setattr(host, "_probe_harness_accounts", probe)
    tunnel = _FakeTunnel()

    await host._dispatch_host_frame(  # type: ignore[arg-type]
        tunnel,
        HostProbeAccountsFrame(request_id="accounts-1"),
    )

    probe.assert_awaited_once_with(explicit_refresh=False)
    result = decode_host_frame(tunnel.sent[0])
    assert result == HostProbeAccountsResultFrame(
        request_id="accounts-1",
        status="ok",
        harness_accounts={"codex": {"kind": "chatgpt"}},
    )
    assert host._harness_accounts == {"codex": {"kind": "chatgpt"}}


async def test_dispatch_codex_login_start_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dispatch path retains one app-server and cancels it by login id."""
    import omnigent.host.connect as connect

    completed = asyncio.Event()

    class _FakeLoginSession:
        cancelled: list[str] = []

        async def start(self) -> CodexDeviceLogin:
            return CodexDeviceLogin("login-1", "https://example.test/device", "ABCD-EFGH")

        async def wait_completed(self, login_id: str) -> tuple[bool, str | None]:
            assert login_id == "login-1"
            await completed.wait()
            return True, None

        async def cancel(self, login_id: str) -> None:
            self.cancelled.append(login_id)

        async def close(self) -> None:
            return None

    monkeypatch.setattr(connect, "CodexLoginSession", _FakeLoginSession)
    host = _make_host_process()
    tunnel = _FakeTunnel()

    await host._dispatch_host_frame(  # type: ignore[arg-type]
        tunnel,
        HostHarnessLoginFrame(request_id="start-1", harness="codex-native", login_id="login-1"),
    )
    started = decode_host_frame(tunnel.sent.pop())
    assert isinstance(started, HostHarnessLoginResultFrame)
    assert started.status == "ok"
    assert started.login_id == "login-1"
    assert host._owned_subprocess_ops == 0

    await host._dispatch_host_frame(  # type: ignore[arg-type]
        tunnel,
        HostHarnessLoginCancelFrame(request_id="cancel-1", login_id="login-1"),
    )
    cancelled = decode_host_frame(tunnel.sent.pop())
    assert isinstance(cancelled, HostHarnessLoginCancelResultFrame)
    assert cancelled.status == "ok"
    assert _FakeLoginSession.cancelled == ["login-1"]
    assert host._active_harness_logins == {}


async def test_failed_codex_login_cancel_still_closes_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.host.connect as connect

    watcher_cancelled = asyncio.Event()
    closed = asyncio.Event()

    class _FakeLoginSession:
        pid = None

        async def start(self) -> CodexDeviceLogin:
            return CodexDeviceLogin("vendor-login", "https://example.test/device", "CODE")

        async def wait_completed(self, login_id: str) -> tuple[bool, str | None]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                watcher_cancelled.set()
                raise
            raise AssertionError("unreachable")

        async def cancel(self, login_id: str) -> None:
            raise RuntimeError("vendor cancel failed")

        async def close(self) -> None:
            closed.set()

    monkeypatch.setattr(connect, "CodexLoginSession", _FakeLoginSession)
    host = _make_host_process()
    tunnel = _FakeTunnel()
    started = await host._handle_harness_login(  # type: ignore[arg-type]
        tunnel,
        HostHarnessLoginFrame(request_id="start", harness="codex", login_id="server-login"),
    )
    assert started.status == "ok"
    await asyncio.sleep(0)

    result = await host._handle_harness_login_cancel(
        HostHarnessLoginCancelFrame(request_id="cancel", login_id="server-login")
    )

    assert result.status == "ok"
    assert "vendor cancel failed" in (result.error or "")
    assert watcher_cancelled.is_set()
    assert closed.is_set()
    assert host._active_harness_logins == {}


async def test_cancel_during_codex_login_start_returns_cancelled_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling startup settles both host requests without waiting for timeout."""
    import omnigent.host.connect as connect

    start_entered = asyncio.Event()
    start_cancelled = asyncio.Event()
    closed = asyncio.Event()

    class _StartingLoginSession:
        pid = None

        async def start(self) -> CodexDeviceLogin:
            start_entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                start_cancelled.set()
                raise
            raise AssertionError("unreachable")

        async def cancel(self, login_id: str) -> None:
            raise AssertionError("vendor login id is unavailable during startup")

        async def close(self) -> None:
            closed.set()

    monkeypatch.setattr(connect, "CodexLoginSession", _StartingLoginSession)
    host = _make_host_process()
    tunnel = _FakeTunnel()
    start_task = asyncio.create_task(
        host._handle_harness_login(  # type: ignore[arg-type]
            tunnel,
            HostHarnessLoginFrame(
                request_id="start",
                harness="codex",
                login_id="server-login",
            ),
        )
    )
    await start_entered.wait()

    cancel_result = await host._handle_harness_login_cancel(
        HostHarnessLoginCancelFrame(request_id="cancel", login_id="server-login")
    )
    start_result = await asyncio.wait_for(start_task, timeout=1)

    assert cancel_result.status == "ok"
    assert start_result.status == "cancelled"
    assert start_cancelled.is_set()
    assert closed.is_set()
    assert host._active_harness_logins == {}


@pytest.mark.parametrize("start_outcome", ["failure", "timeout"])
async def test_failed_codex_login_start_closes_app_server(
    monkeypatch: pytest.MonkeyPatch,
    start_outcome: str,
) -> None:
    """A failed or timed-out start always terminates its spawned app-server."""
    import omnigent.host.connect as connect

    class _FailingLoginSession(connect.CodexLoginSession):
        def __init__(self) -> None:
            super().__init__()
            self.child: asyncio.subprocess.Process | None = None
            sessions.append(self)

        async def start(self) -> CodexDeviceLogin:
            self.child = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(60)",
            )
            self._process = self.child
            if start_outcome == "failure":
                raise RuntimeError("start failed")
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    sessions: list[_FailingLoginSession] = []
    monkeypatch.setattr(connect, "CodexLoginSession", _FailingLoginSession)
    monkeypatch.setattr(connect, "HARNESS_LOGIN_START_TIMEOUT_S", 0.01)
    host = _make_host_process()

    result = await host._handle_harness_login(  # type: ignore[arg-type]
        _FakeTunnel(),
        HostHarnessLoginFrame(
            request_id=f"start-{start_outcome}",
            harness="codex",
            login_id=f"login-{start_outcome}",
        ),
    )

    assert result.status == "failed"
    assert len(sessions) == 1
    child = sessions[0].child
    assert child is not None
    try:
        assert child.returncode is not None
        assert child.pid not in host._tracked_runner_pids()
        assert host._active_harness_logins == {}
        assert host._owned_subprocess_ops == 0
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()


async def test_disconnect_mid_login_start_closes_session_and_clears_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel drop cancels a login even before Codex returns device details."""
    import omnigent.host.connect as connect

    start_entered = asyncio.Event()
    closed = asyncio.Event()

    class _BlockedLoginSession:
        pid = None

        async def start(self) -> CodexDeviceLogin:
            start_entered.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        async def cancel(self, login_id: str) -> None:
            raise AssertionError("vendor login id does not exist while start is blocked")

        async def close(self) -> None:
            closed.set()

    monkeypatch.setattr(connect, "CodexLoginSession", _BlockedLoginSession)
    host = _make_host_process()
    tunnel = _FakeTunnel()
    start_task = asyncio.create_task(
        host._dispatch_host_frame(  # type: ignore[arg-type]
            tunnel,
            HostHarnessLoginFrame(
                request_id="start-blocked",
                harness="codex",
                login_id="server-login-id",
            ),
        )
    )
    await asyncio.wait_for(start_entered.wait(), timeout=1)

    busy = await host._handle_harness_login(  # type: ignore[arg-type]
        tunnel,
        HostHarnessLoginFrame(
            request_id="start-again",
            harness="codex",
            login_id="other-login-id",
        ),
    )
    assert busy.status == "busy"
    assert busy.login_id == "server-login-id"

    await host._cancel_all_harness_logins()

    assert start_task.cancelled()
    assert closed.is_set()
    assert host._owned_subprocess_ops == 0
    assert host._active_harness_logins == {}


async def test_dispatch_store_secret_uses_orphan_reaper_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Credential writes run inside the subprocess guard."""
    host = _make_host_process()
    guarded: list[Callable[[], HostStoreSecretResultFrame]] = []
    expected = HostStoreSecretResultFrame(request_id="secret-guard", status="ok")

    async def _guard(
        operation: Callable[[], HostStoreSecretResultFrame],
    ) -> HostStoreSecretResultFrame:
        guarded.append(operation)
        return operation()

    monkeypatch.setattr(host, "_run_host_subprocess_in_thread", _guard)
    monkeypatch.setattr(host, "_handle_store_secret", lambda frame: expected)
    tunnel = _FakeTunnel()

    await host._dispatch_host_frame(  # type: ignore[arg-type]
        tunnel,
        HostStoreSecretFrame(
            request_id="secret-guard",
            harness="codex",
            kind="key",
            secret_value="not-used",
        ),
    )

    assert len(guarded) == 1
    assert decode_host_frame(tunnel.sent[0]) == expected


@pytest.mark.parametrize("operation", ["install", "credential"])
async def test_successful_write_does_not_implicitly_probe_accounts(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    host = _make_host_process()
    if operation == "install":
        frame: HostInstallHarnessFrame | HostStoreSecretFrame = HostInstallHarnessFrame(
            request_id="install", harness="codex"
        )
        result: HostInstallHarnessResultFrame | HostStoreSecretResultFrame = (
            HostInstallHarnessResultFrame(
                request_id="install", status="ok", configured_harnesses={"codex": True}
            )
        )
        monkeypatch.setattr(host, "_handle_install_harness", lambda _frame: result)
    else:
        frame = HostStoreSecretFrame(
            request_id="credential", harness="codex", kind="key", secret_value="unused"
        )
        result = HostStoreSecretResultFrame(
            request_id="credential", status="ok", configured_harnesses={"codex": True}
        )
        monkeypatch.setattr(host, "_handle_store_secret", lambda _frame: result)
    probe = AsyncMock(side_effect=AssertionError("write must not probe accounts"))
    monkeypatch.setattr(host, "_probe_harness_accounts", probe)
    tunnel = _FakeTunnel()

    await host._dispatch_host_frame(tunnel, frame)  # type: ignore[arg-type]

    decoded = decode_host_frame(tunnel.sent[0])
    assert decoded.status == "ok"
    assert decoded.configured_harnesses == {"codex": True}
    probe.assert_not_called()


def test_account_only_update_does_not_invalidate_readiness_generation() -> None:
    host = _make_host_process()
    generation = host._capability_generation

    host._replace_capabilities(None, None, {"codex": {"kind": "none"}})

    assert host._capability_generation == generation
    assert host._account_generation == 1


async def test_stale_account_probe_cannot_overwrite_newer_login_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()
    host._configured_harnesses = {"codex": True}
    host._harness_accounts = {"codex": {"kind": "chatgpt", "email": "before@example.test"}}
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def _stale_probe(*, explicit_refresh: bool) -> dict[str, object]:
        assert explicit_refresh is False
        probe_started.set()
        await probe_release.wait()
        return {"codex": {"kind": "chatgpt", "email": "before@example.test"}}

    monkeypatch.setattr(host, "_probe_harness_accounts", _stale_probe)
    task = asyncio.create_task(
        host._handle_probe_harness_accounts(HostProbeAccountsFrame(request_id="stale"))
    )
    await asyncio.wait_for(probe_started.wait(), timeout=1)
    host._replace_capabilities(
        {"codex": True},
        None,
        {"codex": {"kind": "none"}},
    )
    probe_release.set()
    result = await task

    assert host._harness_accounts == {"codex": {"kind": "none"}}
    assert result.harness_accounts == {"codex": {"kind": "none"}}


async def test_stale_full_refresh_accounts_cannot_overwrite_newer_login_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = _make_host_process()
    host._harness_accounts = {"codex": {"kind": "chatgpt", "email": "before@example.test"}}
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def _configured(*, startup: bool) -> dict[str, bool]:
        return {"codex": True}

    async def _gateway(*, startup: bool) -> dict[str, bool]:
        return {"codex": False}

    async def _stale_accounts(*, explicit_refresh: bool) -> dict[str, object]:
        assert explicit_refresh is True
        probe_started.set()
        await probe_release.wait()
        return {"codex": {"kind": "chatgpt", "email": "before@example.test"}}

    monkeypatch.setattr(host, "_probe_configured_harnesses", _configured)
    monkeypatch.setattr(host, "_probe_gateway_inference", _gateway)
    monkeypatch.setattr(host, "_probe_harness_accounts", _stale_accounts)
    task = asyncio.create_task(
        host._handle_refresh_harnesses(HostRefreshHarnessesFrame(request_id="refresh"))
    )
    await asyncio.wait_for(probe_started.wait(), timeout=1)
    host._replace_capabilities(None, None, {"codex": {"kind": "none"}})
    probe_release.set()

    result = await task

    assert host._harness_accounts == {"codex": {"kind": "none"}}
    assert result.harness_accounts == {"codex": {"kind": "none"}}


def test_handle_install_harness_success_returns_refreshed_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A successful install returns ``ok`` and the recomputed readiness map.

    The server flips the UI badge off this map, so the handler must run the
    installer and then re-probe readiness, returning the fresh result.
    """
    import omnigent.host.connect as connect

    # Not yet installed, so the handler runs the installer.
    monkeypatch.setattr(connect, "harness_cli_installed", lambda key: False)
    monkeypatch.setattr(connect, "try_install_harness_cli", lambda key: (True, None))
    monkeypatch.setattr(connect, "harness_cli_version", lambda key: ("2.1.295", ">=2.1.161"))
    monkeypatch.setattr(
        connect,
        "configured_harness_map",
        lambda: {"claude-native": True, "codex-native": "needs-auth"},
    )

    host = _make_host_process()
    result = host._handle_install_harness(
        HostInstallHarnessFrame(request_id="i1", harness="claude")
    )

    assert isinstance(result, HostInstallHarnessResultFrame)
    assert result.status == "ok"
    assert result.error is None
    assert result.configured_harnesses == {"claude-native": True, "codex-native": "needs-auth"}
    assert result.version == "2.1.295"


def test_handle_install_harness_already_installed_skips_installer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An already-installed harness returns fresh readiness without running npm.

    ``npm install -g`` re-resolves over the network and can take minutes even
    when the binary is already present, so a re-request must short-circuit —
    otherwise a user clicking Install on an installed harness waits pointlessly
    (and can hit the request timeout).
    """
    import omnigent.host.connect as connect

    monkeypatch.setattr(connect, "harness_cli_installed", lambda key: True)
    monkeypatch.setattr(
        connect, "harness_cli_version", lambda key: ("1.18.4", ">=1.17.7, <1.19.0")
    )

    def _must_not_install(key: str) -> tuple[bool, str | None]:
        raise AssertionError("installer ran despite the harness already being installed")

    monkeypatch.setattr(connect, "try_install_harness_cli", _must_not_install)
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"opencode-native": True})

    host = _make_host_process()
    result = host._handle_install_harness(
        HostInstallHarnessFrame(request_id="i0", harness="opencode")
    )

    assert result.status == "ok"
    assert result.configured_harnesses == {"opencode-native": True}
    assert result.version == "1.18.4"


def test_handle_install_harness_upgrades_outdated_cli_in_place(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A present but unsupported CLI runs the installer and reports its new version."""
    import omnigent.host.connect as connect

    installed: list[str] = []
    monkeypatch.setattr(connect, "harness_cli_installed", lambda key: False)

    def _upgrade(key: str) -> tuple[bool, str | None]:
        installed.append(key)
        return True, None

    monkeypatch.setattr(connect, "try_install_harness_cli", _upgrade)
    monkeypatch.setattr(
        connect, "harness_cli_version", lambda key: ("1.18.4", ">=1.17.7, <1.19.0")
    )
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"opencode-native": True})

    host = _make_host_process()
    result = host._handle_install_harness(
        HostInstallHarnessFrame(request_id="upgrade-1", harness="opencode")
    )

    assert installed == ["opencode"]
    assert result.status == "ok"
    assert result.version == "1.18.4"
    assert result.configured_harnesses == {"opencode-native": True}


def test_handle_install_harness_failure_surfaces_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A failed install returns ``failed`` with the installer's reason and no
    readiness map (the server keeps its prior view).
    """
    import omnigent.host.connect as connect

    monkeypatch.setattr(connect, "harness_cli_installed", lambda key: False)
    monkeypatch.setattr(
        connect,
        "try_install_harness_cli",
        lambda key: (False, "npm is not available on the host"),
    )

    host = _make_host_process()
    result = host._handle_install_harness(
        HostInstallHarnessFrame(request_id="i2", harness="codex")
    )

    assert result.status == "failed"
    assert result.error == "npm is not available on the host"
    assert result.configured_harnesses is None


def test_handle_install_harness_rejects_non_allowlisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A non-UI-installable harness is refused without invoking the installer.

    Defence in depth: even if a stray frame reaches the daemon, a harness
    whose installer is a ``curl | bash`` (e.g. hermes) must never run.
    """
    import omnigent.host.connect as connect

    def _must_not_install(key: str) -> tuple[bool, str | None]:
        raise AssertionError("installer reached for a non-allowlisted harness")

    monkeypatch.setattr(connect, "try_install_harness_cli", _must_not_install)

    host = _make_host_process()
    result = host._handle_install_harness(
        HostInstallHarnessFrame(request_id="i3", harness="hermes")
    )

    assert result.status == "failed"
    assert result.error is not None and "hermes" in result.error
    assert result.configured_harnesses is None


def test_handle_store_secret_key_writes_and_returns_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key store-secret request calls the core and returns fresh readiness.

    The handler is a thin wrapper: resolve family, call the non-interactive
    core, then recompute readiness so the server flips the badge (yellow →
    green) without a reconnect.
    """
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import StoreCredentialResult

    calls: list[dict[str, object]] = []

    def _store(**kwargs: object) -> StoreCredentialResult:
        calls.append(kwargs)
        return StoreCredentialResult(True, "anthropic", None)

    monkeypatch.setattr(connect, "store_harness_credential", _store)
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"claude-native": True})

    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(
            request_id="c1",
            harness="claude",
            kind="key",
            secret_value="sk-ant-x",
            default_model="claude-sonnet-4-6",
        )
    )
    assert isinstance(result, HostStoreSecretResultFrame)
    assert result.status == "ok"
    assert result.configured_harnesses == {"claude-native": True}
    # The core was called with the resolved family + the frame's fields.
    assert calls == [
        {
            "family": "anthropic",
            "kind": "key",
            "secret": "sk-ant-x",
            "base_url": None,
            "default_model": "claude-sonnet-4-6",
            "wire_api": None,
        }
    ]


def test_handle_store_secret_pi_maps_to_anthropic_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi (which consumes both families) writes to its preferred anthropic family."""
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import StoreCredentialResult

    seen: dict[str, object] = {}

    def _store(**kwargs: object) -> StoreCredentialResult:
        seen.update(kwargs)
        return StoreCredentialResult(True, "anthropic", None)

    monkeypatch.setattr(connect, "store_harness_credential", _store)
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"pi": True})

    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(request_id="c2", harness="pi", kind="key", secret_value="sk-x")
    )
    assert result.status == "ok"
    assert seen["family"] == "anthropic"


def test_handle_store_secret_adopt_calls_adopt_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An adopt request references an env var via the adopt core."""
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import DetectedCredential, StoreCredentialResult

    seen: dict[str, object] = {}

    def _adopt(**kwargs: object) -> StoreCredentialResult:
        seen.update(kwargs)
        return StoreCredentialResult(True, "openai", None)

    monkeypatch.setattr(connect, "adopt_env_credential", _adopt)
    monkeypatch.setattr(
        connect,
        "detect_adoptable_credentials",
        lambda: [
            DetectedCredential(family="openai", source="$OPENAI_API_KEY", env_var="OPENAI_API_KEY")
        ],
    )
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"codex-native": True})

    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(
            request_id="c3", harness="codex", kind="adopt", env_var="OPENAI_API_KEY"
        )
    )
    assert result.status == "ok"
    assert seen == {"family": "openai", "env_var": "OPENAI_API_KEY"}


def test_handle_store_secret_pi_adopt_uses_detected_family_not_harness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adopting an OpenAI env var for pi writes it under the OPENAI family.

    pi consumes both anthropic + openai, so the UI can offer $OPENAI_API_KEY as
    adoptable for pi. The harness-derived family for pi is anthropic; adopting
    under it would write an anthropic provider pointing at an OpenAI key
    (mis-routed, fails at run time). The daemon must use the env var's OWN
    detected family instead.
    """
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import DetectedCredential, StoreCredentialResult

    seen: dict[str, object] = {}

    def _adopt(**kwargs: object) -> StoreCredentialResult:
        seen.update(kwargs)
        return StoreCredentialResult(True, "openai", None)

    monkeypatch.setattr(connect, "adopt_env_credential", _adopt)
    monkeypatch.setattr(
        connect,
        "detect_adoptable_credentials",
        lambda: [
            DetectedCredential(family="openai", source="$OPENAI_API_KEY", env_var="OPENAI_API_KEY")
        ],
    )
    monkeypatch.setattr(connect, "configured_harness_map", lambda: {"pi": True})

    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(request_id="c4", harness="pi", kind="adopt", env_var="OPENAI_API_KEY")
    )
    assert result.status == "ok"
    # openai (the env var's family), NOT anthropic (pi's harness-derived default).
    assert seen == {"family": "openai", "env_var": "OPENAI_API_KEY"}


def test_handle_store_secret_adopt_refuses_undetected_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Adopt refuses an env var the host didn't detect, without writing.

    The server is owner-authz'd but doesn't otherwise validate env_var, so the
    handler must enforce the adopt boundary: only a var present in
    detect_adoptable_credentials() may be adopted. Otherwise a caller could name
    an arbitrary set env var (a DB password, an unrelated secret) and have it
    persisted as a provider credential and sent to the vendor endpoint as auth.
    """
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import DetectedCredential

    def _must_not_write(**kwargs: object) -> object:
        raise AssertionError("adopt core reached for an undetected env var")

    monkeypatch.setattr(connect, "adopt_env_credential", _must_not_write)
    # Detect surfaces only ANTHROPIC_API_KEY; the request names a different var.
    monkeypatch.setattr(
        connect,
        "detect_adoptable_credentials",
        lambda: [
            DetectedCredential(
                family="anthropic", source="$ANTHROPIC_API_KEY", env_var="ANTHROPIC_API_KEY"
            )
        ],
    )

    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(
            request_id="c6", harness="pi", kind="adopt", env_var="DATABASE_PASSWORD"
        )
    )
    assert result.status == "failed"
    assert result.error is not None and "DATABASE_PASSWORD" in result.error
    assert result.configured_harnesses is None


def test_handle_store_secret_rejects_non_ui_harness(monkeypatch: pytest.MonkeyPatch) -> None:
    """A harness outside the UI-auth families is refused without a write."""
    import omnigent.host.connect as connect

    def _must_not_write(**kwargs: object) -> object:
        raise AssertionError("credential core reached for a non-UI-auth harness")

    monkeypatch.setattr(connect, "store_harness_credential", _must_not_write)
    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(request_id="c4", harness="cursor", kind="key", secret_value="x")
    )
    assert result.status == "failed"
    assert result.error is not None and "cursor" in result.error


def test_handle_store_secret_surfaces_core_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A core write failure surfaces its non-secret reason as ``failed``."""
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import StoreCredentialResult

    monkeypatch.setattr(
        connect,
        "store_harness_credential",
        lambda **k: StoreCredentialResult(False, None, "a gateway requires a base_url"),
    )
    host = _make_host_process()
    result = host._handle_store_secret(
        HostStoreSecretFrame(request_id="c5", harness="codex", kind="gateway", secret_value="x")
    )
    assert result.status == "failed"
    assert result.error == "a gateway requires a base_url"
    assert result.configured_harnesses is None


def test_handle_detect_credentials_returns_non_secret_descriptors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The detect handler returns the core's descriptors as plain dicts."""
    import omnigent.host.connect as connect
    from omnigent.onboarding.harness_auth import DetectedCredential

    monkeypatch.setattr(
        connect,
        "detect_adoptable_credentials",
        lambda: [DetectedCredential("anthropic", "$ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY")],
    )
    host = _make_host_process()
    result = host._handle_detect_credentials(HostDetectCredentialsFrame(request_id="d1"))
    assert isinstance(result, HostDetectCredentialsResultFrame)
    assert result.credentials == [
        {"family": "anthropic", "source": "$ANTHROPIC_API_KEY", "env_var": "ANTHROPIC_API_KEY"}
    ]


# --- Fail-loud on permanent tunnel failures ----------------------------
#
# Before the fix, HostProcess.run() caught every connection exception and
# reconnected forever, so an auth/authorization/outdated-server failure
# looked like a silent hang. These tests drive the public run() /
# run_host_process entry points with a stubbed websockets connect whose
# handshake (__aenter__) raises the upgrade rejection, and assert that
# permanent failures fail loud while transient ones still reconnect.


class _HandshakeFailingConnect:
    """Async-CM stand-in for ``websockets.asyncio.client.connect`` whose
    handshake raises a preset exception.

    Models the real library: ``connect(...)`` returns an async context
    manager and the upgrade rejection surfaces from ``__aenter__``.

    :param exc: Exception to raise from ``__aenter__``, e.g. an
        :class:`~websockets.exceptions.InvalidStatus` carrying a 403.
    """

    def __init__(self, exc: BaseException) -> None:
        """Store the exception the handshake will raise.

        :param exc: Exception raised on ``__aenter__``.
        """
        self._exc = exc

    async def __aenter__(self) -> object:
        """Raise the preset handshake exception.

        :returns: Never returns — always raises.
        :raises BaseException: The exception passed at construction.
        """
        raise self._exc

    async def __aexit__(self, *exc_info: object) -> bool:
        """No-op async-CM exit.

        :param exc_info: Standard ``__aexit__`` triple (unused).
        :returns: ``False`` so any exception propagates.
        """
        return False


class _DroppedTunnel:
    """Fake accepted tunnel that drops after *frames_before_drop* frames.

    Lets ``_serve_frames`` send the ``host.hello`` frame (proving the
    upgrade was accepted), serves the scripted number of inbound frames
    (undecodable junk the dispatcher ignores), then fails ``recv()`` like
    an abruptly closed connection, returning control to the reconnect
    loop.

    :param frames_before_drop: Inbound frames to deliver before dropping;
        ``0`` (the default) models an accepted-but-silent connection.
    """

    def __init__(self, frames_before_drop: int = 0) -> None:
        """Store the inbound-frame script."""
        self._frames_left = frames_before_drop

    async def send(self, data: str | bytes) -> None:
        """Accept any outbound frame (the ``host.hello``) silently.

        :param data: Encoded frame payload (ignored).
        :returns: None.
        """

    async def recv(self) -> str:
        """Serve scripted frames, then drop."""
        if self._frames_left > 0:
            self._frames_left -= 1
            return "not-a-decodable-frame"
        raise ConnectionClosedError(None, None)


class _AcceptingConnect:
    """Async-CM stand-in for a *successful* WS upgrade.

    ``__aenter__`` hands back a :class:`_DroppedTunnel`, so the host
    marks the connection authenticated and then loses it after the
    scripted number of inbound frames — the minimal "connected once"
    event, silent by default.

    :param frames_before_drop: Passed through to :class:`_DroppedTunnel`.
    """

    def __init__(self, frames_before_drop: int = 0) -> None:
        """Store the tunnel's inbound-frame script.

        :param frames_before_drop: Frames the tunnel serves before dropping.
        """
        self._frames_before_drop = frames_before_drop

    async def __aenter__(self) -> _DroppedTunnel:
        """Complete the handshake with a tunnel that later drops.

        :returns: A :class:`_DroppedTunnel`.
        """
        return _DroppedTunnel(self._frames_before_drop)

    async def __aexit__(self, *exc_info: object) -> bool:
        """No-op async-CM exit.

        :param exc_info: Standard ``__aexit__`` triple (unused).
        :returns: ``False`` so any exception propagates.
        """
        return False


class _RefusedBeforeHello:
    """Accepted tunnel whose server refused the host and closed before reading its hello.

    The server's admission error is queued unread; sending the hello fails on the close.
    """

    def __init__(self) -> None:
        close = Close(4004, "Execution is temporarily disabled by an administrator.")
        self._closed = ConnectionClosedError(close, close, True)
        error = HostConnectionErrorFrame(
            stage="admission",
            error="Execution is temporarily disabled by an administrator.",
            retryable=False,
        )
        self._queued = [encode_host_frame(error)]

    async def __aenter__(self) -> _RefusedBeforeHello:
        return self

    async def __aexit__(self, *exc_info: object) -> bool:
        return False

    async def send(self, data: str | bytes) -> None:
        raise self._closed

    async def recv(self) -> str:
        if self._queued:
            return self._queued.pop(0)
        raise self._closed


class _ConnectSpy:
    """Stub for ``websockets.asyncio.client.connect`` that records calls
    and scripts each handshake with the next queued entry.

    An exception entry fails that handshake; a ``None`` entry accepts it
    with a tunnel that drops on first ``recv()`` (so the reconnect loop
    regains control); an int entry accepts it with a tunnel that serves
    that many inbound frames before dropping. The last queued entry
    repeats for any further calls, so a single fatal exception covers
    the "fails on first attempt" case and a ``[transient,
    CancelledError]`` pair covers "retried once, then stop".

    :param exceptions: Per-call handshake script, e.g.
        ``[None, InvalidStatus(resp_503), asyncio.CancelledError()]``.
    """

    def __init__(self, exceptions: list[BaseException | int | None]) -> None:
        """Initialize the spy with a handshake script.

        :param exceptions: Exception to raise (``None`` or an int frame
            count to accept) on each successive call; the final entry
            repeats.
        """
        self._exceptions = exceptions
        self.call_count = 0
        self.calls: list[dict[str, object]] = []

    def __call__(self, url: str, **kwargs: object) -> _HandshakeFailingConnect | _AcceptingConnect:
        """Return an async-CM scripting the handshake for this call.

        :param url: Tunnel URL passed by production (ignored).
        :param kwargs: Connect kwargs passed by production (recorded).
        :returns: A context manager whose ``__aenter__`` raises the
            queued exception, or completes the handshake for a ``None``
            entry.
        """
        self.calls.append(kwargs)
        exc = self._exceptions[min(self.call_count, len(self._exceptions) - 1)]
        self.call_count += 1
        if exc is None or isinstance(exc, int):
            return _AcceptingConnect(exc or 0)
        return _HandshakeFailingConnect(exc)


def _invalid_status(
    status_code: int, body: bytes = b"", *, retry_after: str | None = None
) -> InvalidStatus:
    """Build a real :class:`InvalidStatus` for a rejected WS upgrade.

    Matches what ``websockets`` raises when the server answers the
    upgrade with a non-101 status.

    :param status_code: HTTP status on the upgrade response, e.g.
        ``403``.
    :param body: Optional response body the server sent with the refusal
        (what ``_refuse_upgrade`` emits), so a test can assert it is
        surfaced to the operator.
    :param retry_after: Optional ``Retry-After`` header value, e.g. ``"7"``.
    :returns: An ``InvalidStatus`` whose ``response.status_code`` is
        *status_code*.
    """
    headers = Headers() if retry_after is None else Headers({"Retry-After": retry_after})
    return InvalidStatus(Response(status_code, "", headers, body))


def _patch_connect(monkeypatch: pytest.MonkeyPatch, spy: _ConnectSpy) -> None:
    """Stub the WS connect and silence the auth-token factory.

    Patches ``websockets.asyncio.client.connect`` (the module attribute
    production resolves at call time) with *spy*, and forces
    ``_make_auth_token_factory`` to return ``None`` so no real Databricks
    credentials/network are touched.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param spy: Connect stub to install.
    :returns: None.
    """
    import websockets.asyncio.client as ws_client

    import omnigent.runner._entry as entry_mod

    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda *, server_url=None: None)
    monkeypatch.setattr(ws_client, "connect", spy)


def _host(
    server_url: str = "https://app.example.databricks.com",
) -> HostProcess:
    """Build a HostProcess for the fail-loud tests.

    :param server_url: Server URL the host connects to, e.g.
        ``"https://app.example.databricks.com"``.
    :returns: A configured :class:`HostProcess`.
    """
    identity = HostIdentity(host_id="host_test_connect", name="test-laptop")
    return HostProcess(identity, server_url)


def test_build_connect_headers_adds_org_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recorded ?o= selector rides the tunnel handshake.

    The WS upgrade must name the workspace via ``X-Databricks-Org-Id`` or it
    routes to the account. The header rides alongside the Origin sentinel,
    independent of the bearer/managed-token branch.

    :param monkeypatch: The pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.runner._entry as entry_mod

    # No managed token + no real Databricks creds: isolate the bearer
    # branch so only the routing header is under test.
    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda *, server_url=None: None)
    monkeypatch.setattr(
        "omnigent.cli_auth.load_databricks_org_id", lambda _url: "2850744067564480"
    )

    headers = _host("https://acme.databricks.com/api/2.0/omnigent")._build_connect_headers()

    assert headers["X-Databricks-Org-Id"] == "2850744067564480"


def test_build_connect_headers_retains_auth_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host reconnects and runner launches share one warm auth factory."""
    import omnigent.runner._entry as entry_mod

    factory_builds: list[str | None] = []
    token_calls: list[int] = []

    def _factory() -> str:
        token_calls.append(1)
        return "warm-host-token"

    def _make_factory(*, server_url: str | None = None) -> object:
        factory_builds.append(server_url)
        return _factory

    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", _make_factory)

    host = _host("https://app.example.databricksapps.com")
    first = host._build_connect_headers()
    second = host._build_connect_headers()
    launch_token = host._current_auth_token(initialize=False)

    assert first["Authorization"] == "Bearer warm-host-token"
    assert second["Authorization"] == "Bearer warm-host-token"
    assert launch_token == "warm-host-token"
    assert factory_builds == ["https://app.example.databricksapps.com"]
    assert token_calls == [1, 1, 1]


@pytest.mark.parametrize("status", [401, 403, "redirect", 503])
@pytest.mark.parametrize("login_repaired", [False, True])
async def test_rejected_host_bearer_rediscovers_repaired_credentials(
    monkeypatch: pytest.MonkeyPatch, status: int | str, login_repaired: bool
) -> None:
    """Auth refusals discard the resolver; an outage keeps its warm cache."""
    import omnigent.runner._entry as entry_mod

    credential = "rejected-token"
    resolved: list[str] = []

    def make_factory(*, server_url: str | None = None) -> Callable[[], str]:
        with pytest.raises(RuntimeError, match="no running event loop"):
            asyncio.get_running_loop()
        resolved.append(credential)
        cached = credential
        return lambda: cached

    rejection = (
        InvalidURI("https://example.test/oidc/authorize", "scheme isn't ws or wss")
        if status == "redirect"
        else _invalid_status(status)
    )
    spy = _ConnectSpy([rejection, rejection])
    _patch_connect(monkeypatch, spy)
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", make_factory)
    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    host = _host()
    host._ever_connected = True
    with pytest.raises(type(rejection)):
        await host._connect_and_serve()

    if login_repaired:
        credential = "repaired-token"
    with pytest.raises(type(rejection)):
        await host._connect_and_serve()

    auth_rejected = status != 503
    expected_token = credential if auth_rejected else "rejected-token"
    assert [call["additional_headers"]["Authorization"] for call in spy.calls] == [
        "Bearer rejected-token",
        f"Bearer {expected_token}",
    ]
    assert resolved == (["rejected-token", credential] if auth_rejected else ["rejected-token"])


def test_build_connect_headers_slice_key_only_on_workspace_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The slice key rides the handshake only on a host-sharded mount.

    A host-sharded server (``/api/2.0/omnigent``) routes through the
    sharding layer, so the host pins its tunnel with the slice key (its host_id).
    An unsharded / local server has no sharding layer, so the key is omitted to
    keep that server's logs clean.

    :param monkeypatch: The pytest monkeypatch fixture.
    :returns: None.
    """
    import omnigent.runner._entry as entry_mod

    # Isolate the slice-key branch from the bearer/managed-token paths.
    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda *, server_url=None: None)

    workspace = _host("https://acme.databricks.com/api/2.0/omnigent")._build_connect_headers()
    assert workspace["X-Databricks-Omnigent-Slice-Key"] == "host_test_connect"

    self_hosted = _host("http://127.0.0.1:6767")._build_connect_headers()
    assert "X-Databricks-Omnigent-Slice-Key" not in self_hosted


def test_build_runner_env_carries_host_id() -> None:
    """The runner is told its host id so its tunnel co-locates with the host's.

    The env var carries the host_id whenever one is present, regardless of the
    server — the runner forwards it to ``databricks_request_headers``, which
    emits the routing header only on a host-sharded deployment (see
    ``test_cli_auth.test_databricks_request_headers_slice_key``). With no
    host_id (a CLI-local runner), the env var is omitted.
    """
    from omnigent.runner.identity import RUNNER_SLICE_KEY_ENV_VAR

    def _env(*, server_url: str, host_id: str | None) -> dict[str, str]:
        return _build_runner_env(
            {},
            server_url=server_url,
            runner_id="runner_abc",
            binding_token="tok",
            workspace="/ws",
            parent_pid=123,
            host_id=host_id,
        )

    # Set from host_id on any server (gating lives in the header builder).
    for server_url in (
        "https://acme.databricks.com/api/2.0/omnigent",
        "http://127.0.0.1:6767",
    ):
        assert _env(server_url=server_url, host_id="host_x")[RUNNER_SLICE_KEY_ENV_VAR] == "host_x"

    # No host (CLI-local runner) → omitted.
    assert RUNNER_SLICE_KEY_ENV_VAR not in _env(
        server_url="https://acme.databricks.com/api/2.0/omnigent", host_id=None
    )


def test_build_runner_env_carries_launch_harness() -> None:
    """The runner is told its session's harness so it can prewarm at boot.

    claude-native runners use the stamp to start ambient provider detection
    (a ~0.6-0.9s ``claude auth status`` subprocess on macOS) during boot
    instead of inside terminal auto-create. With no harness (an older server
    that doesn't resolve one), the env var is omitted.
    """

    def _env(*, harness: str | None) -> dict[str, str]:
        return _build_runner_env(
            {},
            server_url="http://127.0.0.1:6767",
            runner_id="runner_abc",
            binding_token="tok",
            workspace="/ws",
            parent_pid=123,
            harness=harness,
        )

    assert _env(harness="claude-native")[RUNNER_LAUNCH_HARNESS_ENV_VAR] == "claude-native"
    assert RUNNER_LAUNCH_HARNESS_ENV_VAR not in _env(harness=None)


async def test_run_retries_on_login_redirect(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A login-redirect upgrade failure retries with a warning.

    The Databricks Apps OAuth proxy bounces an unauthenticated ``wss://``
    upgrade to an ``https://.../authorize`` URL; ``websockets`` then raises
    ``InvalidURI`` because the redirect scheme isn't ws/wss. This can
    happen transiently during server restarts, so the host must retry
    with backoff rather than dying. The warning still surfaces the single
    ``omnigent login`` remediation so the operator can act if the cause
    is persistent.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy(
        [
            InvalidURI("https://w/oidc/authorize", "scheme isn't ws or wss"),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)
    host = _host()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await host.run()

    # 2 = redirect attempt + cancel attempt → it genuinely reconnected.
    assert spy.call_count == 2
    # The warning surfaces the login-page cause and the credentials hint —
    # the single remediation message recommending `omnigent login <url>`.
    assert any("login page" in r.message for r in caplog.records)
    assert any(
        "omnigent login https://app.example.databricks.com" in r.message for r in caplog.records
    )


async def test_login_redirect_prints_warning_to_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first login redirect of a streak warns on stderr, not just the log.

    ``_logger.warning`` goes to the CLI log file, so before this fix a
    not-logged-in ``omnigent host`` sat completely silent on the terminal
    while retrying (the user's only signal was Ctrl-C and reading the log).
    The terminal warning must name the cause and the copy-pasteable
    ``omnigent login <url>`` remedy.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy(
        [
            InvalidURI("https://w/oidc/authorize", "scheme isn't ws or wss"),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    err = capsys.readouterr().err
    # The cause reached the terminal — if missing, the silent-hang
    # regression is back (warning only in the log file).
    assert "login page" in err
    # The exact remedy command, URL included, so the user can copy-paste.
    assert "omnigent login https://app.example.databricks.com" in err


async def test_fresh_host_fails_loud_after_persistent_login_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Persistent login redirects on a never-connected host fail loud.

    A host that has never completed an upgrade and keeps getting bounced
    to the login page is unauthenticated, not watching a server restart —
    it must raise HostConnectError (→ exit 1 with the fix printed) instead
    of retrying forever with the terminal silent (the silent-hang regression
    could resurface once the redirect was made retryable).
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    # A single queued redirect repeats forever — the streak only ends
    # because the host gives up.
    spy = _ConnectSpy([InvalidURI("https://w/oidc/authorize", "scheme isn't ws or wss")])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with pytest.raises(HostConnectError) as excinfo:
        await host.run()

    message = str(excinfo.value)
    # The fatal message identifies the auth cause and the exact remedy.
    assert "login page" in message
    assert "omnigent login https://app.example.databricks.com" in message
    # 3 = _LOGIN_REDIRECT_FATAL_ATTEMPTS: enough retries to absorb a
    # one-off proxy blip, then fail. 1 would mean the blip
    # tolerance regressed; more (or no raise at all) would mean the
    # fail-loud threshold is broken and the host loops silently again.
    assert spy.call_count == 3


async def test_login_redirect_streak_resets_on_other_transient_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only CONSECUTIVE login redirects count toward the fatal threshold.

    A messy server restart can interleave login redirects with other
    transient failures (5xx bounces). Those must reset the streak —
    otherwise a fresh host riding out a restart would die from redirects
    accumulated across unrelated errors instead of three in a row.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    redirect = InvalidURI("https://w/oidc/authorize", "scheme isn't ws or wss")
    # Two redirects, then a 503 (must reset the streak), then redirects
    # repeating forever until the host gives up.
    spy = _ConnectSpy([redirect, redirect, _invalid_status(503), redirect])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with pytest.raises(HostConnectError):
        await host.run()

    # 6 = 2 redirects + the streak-resetting 503 + 3 consecutive
    # redirects that hit the fatal threshold. 5 would mean the 503 did
    # NOT reset the streak (the pre-restart redirects were counted),
    # killing fresh hosts during messy restarts.
    assert spy.call_count == 6


async def test_connected_host_retries_login_redirects_indefinitely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Login redirects after a successful connect never turn fatal.

    A host that already authenticated and then gets login redirects is
    watching a server restart behind the Apps OAuth proxy —
    killing it would drop its live runners. It must keep retrying past
    the fresh-host fatal threshold.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    redirect = InvalidURI("https://w/oidc/authorize", "scheme isn't ws or wss")
    # Accepted upgrade first (None), then MORE redirects than the
    # fresh-host fatal threshold of 3, then a cancel to end the test.
    spy = _ConnectSpy([None, redirect, redirect, redirect, redirect, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    # Returns normally: if the post-connect redirects were misclassified
    # as fatal this would raise HostConnectError after the 3rd redirect
    # (call_count 4) instead.
    await host.run()

    # 6 = accepted connect + 4 retried redirects + the ending cancel.
    # Fewer means the host died mid-streak (restart killed a live host).
    assert spy.call_count == 6


@pytest.mark.parametrize("status", [401, 403])
async def test_connected_host_retries_auth_rejection_indefinitely(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """401/403 after a successful connect never turns fatal.

    A host that already completed an upgrade proved its credentials and
    authorization are valid. A later 401/403 is almost always a dropped
    VPN whose proxy answers the upgrade before it reaches the
    server — killing the host would drop its live runners and force a
    manual ``omnigent host`` restart once the VPN reconnects. It must keep
    retrying past the fresh-host fatal threshold instead.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setenv(TUNNEL_AUTH_RETRY_BASE_ENV_VAR, "0.001")
    rejection = _invalid_status(status)
    # Accepted upgrade first (None), then several rejections (more than the
    # fresh-host login-redirect fatal threshold of 3 to prove there is no
    # cap), then a cancel to end the test.
    spy = _ConnectSpy([None, rejection, rejection, rejection, rejection, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    # Returns normally: if the post-connect rejections were still treated as
    # fatal this would raise HostConnectError on the first one (call_count 2).
    await host.run()

    # 6 = accepted connect + 4 retried rejections + the ending cancel.
    assert spy.call_count == 6


@pytest.mark.parametrize("status", [401, 403])
async def test_connected_host_auth_rejection_prints_notice_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
) -> None:
    """The first auth rejection of an outage warns on stderr once; backed-off ones say why.

    ``_logger.warning`` goes to the CLI log file, so a foreground
    ``omnigent host`` would sit silent while it retried a dropped VPN. The
    terminal notice must name the cause and mention VPN/network, and must
    print only once per outage (not on every retry). Each later refusal waits
    the auth backoff and says a new sign-in is needed and when it retries.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setenv(TUNNEL_AUTH_RETRY_BASE_ENV_VAR, "0.001")
    rejection = _invalid_status(status)
    spy = _ConnectSpy([None, rejection, rejection, rejection, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    err = capsys.readouterr().err
    # The cause reached the terminal, naming the transient network hint.
    assert f"HTTP {status}" in err
    assert "VPN" in err
    # The network notice printed once for the whole outage, not once per retry.
    assert err.count("network dropped") == 1
    # The two backed-off refusals each name the remedy and the next retry.
    assert err.count("Sign-in required: the server has refused the host tunnel") == 2
    assert err.count("Retrying in 0s, backing off to about every 5 minutes") == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_fresh_host_retries_auth_rejection_before_failing_loud(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    """A never-connected host retries auth errors before failing loud.

    Databricks OAuth can refresh after daemon start but before a later
    tunnel upgrade. The host gets a few attempts, then still raises a
    clear credential failure instead of looping forever.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy([_invalid_status(status)])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with pytest.raises(HostConnectError):
        await host.run()

    assert spy.call_count == 3


async def test_connected_host_rides_out_404_restart_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that already connected retries 404s indefinitely.

    A reverse proxy in front of the server answers 404 for the tunnel
    route while the backend container restarts (deploy, config change,
    nightly backup window). A host that has already completed an upgrade
    is watching a routine restart — killing it would drop its live
    runners — so it must ride the 404 window out and reconnect when the
    backend returns, rather than exiting 1 and tearing down its sessions.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    not_found = _invalid_status(404)
    # Accepted upgrade first (None), then a burst of 404s (the restart
    # window), then another accepted upgrade, then a cancel to end.
    spy = _ConnectSpy([None, not_found, not_found, not_found, None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    # Returns normally: if the post-connect 404s were misclassified as
    # fatal this would raise HostConnectError after the first 404 instead
    # of reconnecting.
    await host.run()

    # 6 = accepted connect + 3 ridden-out 404s + reconnect + ending
    # cancel. Fewer means the host died mid-restart (the transient-404 bug).
    assert spy.call_count == 6


async def test_never_connected_host_fails_loud_on_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that has NEVER connected fails loud on 404, first attempt.

    The narrow transient-404 fix rescues only already-connected hosts. A host
    that never authenticated treats a 404 as a permanent client error — a
    wrong server URL, or a server too old to expose the tunnel route — and
    must fail loud immediately (no grace window, no silent looping) so the
    operator gets instant feedback, exactly as before the fix.
    """
    spy = _ConnectSpy([_invalid_status(404)])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with pytest.raises(HostConnectError) as excinfo:
        await host.run()

    message = str(excinfo.value)
    assert "HTTP 404" in message
    assert "host tunnel route" in message
    # A 404 is not an auth failure, so no `omnigent login` remedy.
    assert "omnigent login" not in message
    # Exactly one attempt — fails loud immediately, unlike the
    # already-connected ride-out path above.
    assert spy.call_count == 1


async def test_connected_host_404_rideout_prints_notice_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first 404 of a restart window warns on stderr, exactly once.

    ``_logger.warning`` goes to the CLI log file, so a foreground
    ``omnigent host`` would sit silent while riding out a proxy's 404
    window. The terminal notice must name the cause and print only once
    per window (not on every retry) so it doesn't spam stderr while the
    server restarts.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    not_found = _invalid_status(404)
    spy = _ConnectSpy([None, not_found, not_found, not_found, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    err = capsys.readouterr().err
    # The cause reached the terminal, framed as a restart, not an error.
    assert "HTTP 404" in err
    assert "restarting" in err
    # Printed once for the whole window, not once per retry — three
    # consecutive 404s must yield a single notice line.
    assert err.count("HTTP 404") == 1


def test_connected_host_404_streak_escalates_without_going_fatal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A sustained 404 streak escalates the operator message, never fatally.

    A brief restart window stays quiet after the one-time notice, but a
    route that answers 404 for minutes is likely not a restart (rollback,
    changed URL). The classifier escalates the terminal message so the
    operator learns the retry may not self-heal — while still returning
    ``None`` so live runner sessions are never torn down.
    """
    from omnigent.host.connect import _AUTH_REJECT_ESCALATE_ATTEMPTS

    host = _make_host_process()
    host._ever_connected = True

    # First 404: retryable (None), framed as a server restart.
    assert host._classify_http_status(404) is None
    first = capsys.readouterr().err
    assert "restarting" in first
    assert "no longer" not in first

    # Streak climbs toward — but not to — the escalation threshold: stays
    # quiet so a routine restart never raises a false alarm.
    for _ in range(2, _AUTH_REJECT_ESCALATE_ATTEMPTS):
        assert host._classify_http_status(404) is None
    assert "no longer" not in capsys.readouterr().err

    # Crossing the threshold escalates — and is STILL retryable (no fatal
    # error, so a host with live sessions is never killed by a long outage).
    assert host._classify_http_status(404) is None
    escalated = capsys.readouterr().err
    assert "no longer a brief restart window" in escalated
    assert host._transient_404_streak == _AUTH_REJECT_ESCALATE_ATTEMPTS


async def test_404_streak_resets_on_other_error_between_windows(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A non-404 failure between 404s starts a NEW restart window.

    The 404 streak counts CONSECUTIVE rejections of one outage. A 5xx in
    between means the previous window ended, so the next 404 is the first
    of a fresh window: the streak restarts at 1 and the one-time stderr
    notice prints again rather than being swallowed as a continuation.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy(
        [
            None,
            _invalid_status(404),
            _invalid_status(503),
            _invalid_status(404),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    err = capsys.readouterr().err
    # Two distinct windows => the once-per-window notice printed twice.
    assert err.count("HTTP 404") == 2


async def test_404_streak_resets_on_accepted_upgrade_between_windows(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A successful reconnect between 404 bursts resets the streak.

    Riding out a restart, reconnecting, then hitting a second restart is
    two separate outages: the accepted upgrade must clear the streak so
    the second window re-prints the notice and escalation counts only the
    new outage's consecutive 404s.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy(
        [
            None,
            _invalid_status(404),
            None,
            _invalid_status(404),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    err = capsys.readouterr().err
    # Each window's first 404 printed its own notice.
    assert err.count("HTTP 404") == 2


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_rejection_suggests_omnigent_login(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """401/403 rejections point the user at ``omnigent login``.

    Both statuses are auth failures the user can resolve by logging in to
    an accounts/OIDC-mode server (a Databricks profile token may
    authenticate at the proxy yet be rejected by the server itself). The
    fatal message must name the exact remedy command, including the
    server URL, so the user can copy-paste it.
    """
    server_url = "https://app.example.databricks.com"
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy([_invalid_status(status)])
    _patch_connect(monkeypatch, spy)
    host = _host(server_url=server_url)

    with pytest.raises(HostConnectError) as excinfo:
        await host.run()

    # The exact, copy-pasteable command — URL included — must be present,
    # not just the bare word "login".
    assert f"omnigent login {server_url}" in str(excinfo.value)


async def test_409_rejection_names_the_self_service_reset_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 409 refusal points at `omnigent host reset-id`, not just an admin.

    The 409 means the machine's host id is owned by another identity (e.g.
    an M2M service principal that won credential resolution earlier). The
    user must get a copy-pasteable self-service recovery command instead of
    being told only to find an administrator.
    """
    spy = _ConnectSpy([_invalid_status(409)])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with pytest.raises(HostConnectError) as excinfo:
        await host.run()

    message = str(excinfo.value)
    assert "HTTP 409" in message
    assert "host reset-id" in message


@pytest.mark.parametrize("status", [408, 429, 500, 503])
async def test_run_reconnects_on_transient_upgrade_failure(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Transient upgrade failures reconnect instead of failing loud.

    Retryable 4xx (408/429) and any 5xx are transient (server bounce,
    rate limit) and must stay on the reconnect path. A clean
    ``CancelledError`` on the second attempt ends the loop so the test
    terminates; with backoff zeroed the retry is immediate.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    spy = _ConnectSpy([_invalid_status(status), asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    # Returns normally (no HostConnectError): the transient failure was
    # retried, and the 2nd-attempt CancelledError broke the loop. If the
    # transient status had been treated as fatal, this would raise
    # HostConnectError instead and call_count would be 1.
    await host.run()

    # 2 = transient attempt + cancel attempt → it genuinely reconnected.
    assert spy.call_count == 2


async def test_reconnect_uses_shorter_handshake_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only reconnects use the shorter open timeout; cold startup stays tolerant."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    spy = _ConnectSpy([None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    assert [call["open_timeout"] for call in spy.calls] == [10.0, 3.0]


async def test_handshake_timeout_grows_until_an_upgrade_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server slow to accept gets longer handshakes, up to a cap, on first connect too."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    handshake_timeout = TimeoutError("timed out during handshake")
    spy = _ConnectSpy(
        [
            *[handshake_timeout] * 2,
            None,
            *[handshake_timeout] * 5,
            None,
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    assert [call["open_timeout"] for call in spy.calls] == [
        # A fresh host that never connected backs off from the tolerant default.
        10.0,
        20.0,
        30.0,
        # After an accepted upgrade, reconnects start short and grow again.
        3.0,
        6.0,
        12.0,
        24.0,
        30.0,
        30.0,
        3.0,
    ]


@pytest.mark.parametrize("sent_close", [None, Close(1011, "keepalive ping timeout")])
async def test_host_records_accepted_connection_and_disconnect(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    sent_close: Close | None,
) -> None:
    """The host reports lifecycle metrics only after an accepted upgrade."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    spy = _ConnectSpy([None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    caplog.set_level(logging.INFO, logger="omnigent.host.connect")

    async def close_tunnel(_ws: _DroppedTunnel) -> str:
        raise ConnectionClosedError(None, sent_close)

    monkeypatch.setattr(_DroppedTunnel, "recv", close_tunnel)
    connected: list[tuple[str, bool]] = []
    disconnected: list[tuple[str, BaseException | None]] = []
    monkeypatch.setattr(
        "omnigent.host.connect.record_websocket_connected",
        lambda kind, *, reconnect: connected.append((kind, reconnect)),
    )
    monkeypatch.setattr(
        "omnigent.host.connect.record_websocket_disconnected",
        lambda kind, error, **_kwargs: disconnected.append((kind, error)),
    )

    await _host().run()

    assert connected == [("host", False)]
    assert len(disconnected) == 1
    assert disconnected[0][0] == "host"
    assert isinstance(disconnected[0][1], ConnectionClosedError)
    (end,) = [
        r.attributes
        for r in caplog.records
        if getattr(r, "event_name", None) == "host_tunnel"
        and r.attributes.get("phase") == "disconnected"
    ]
    assert end["close_rcvd_code"] is None
    assert end["close_sent_code"] == (1011 if sent_close else None)
    assert end["close_sent_reason"] == ("keepalive ping timeout" if sent_close else None)
    assert end["disconnect_reason"] == ("ping_timeout" if sent_close else "transport_error")


@pytest.mark.parametrize("abrupt", [False, True])
async def test_host_diagnostics_correlate_real_socket_closes_and_reset_on_reconnect(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    abrupt: bool,
) -> None:
    """Wire heartbeats and actual close frames reach the connection's snapshot."""
    from websockets.asyncio.server import serve
    from websockets.exceptions import ConnectionClosed

    from omnigent.runner.transports.ws_tunnel.frames import (
        PingFrame,
        PongFrame,
        decode_frame,
        encode_frame,
    )

    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    caplog.set_level(logging.INFO, logger="omnigent.host.connect")
    hellos: list[HostHelloFrame] = []

    async def peer(ws):
        hello = decode_host_frame(await ws.recv())
        assert isinstance(hello, HostHelloFrame)
        hellos.append(hello)
        await ws.send(encode_frame(PingFrame(ts=123)))
        assert decode_frame(await ws.recv()) == PongFrame(ts=123)
        if abrupt:
            ws.transport.abort()
        else:
            await ws.close(code=1000, reason="finished")

    async with serve(peer, "127.0.0.1", 0) as server:
        host = _host(f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        host._owner_user_id = "test-owner"
        monkeypatch.setattr(host, "_build_connect_headers", dict)
        host._start_capability_discovery()
        assert host._capability_init_task is not None
        await host._capability_init_task
        try:
            for _ in range(2):
                with pytest.raises(ConnectionClosed):
                    await asyncio.wait_for(host._connect_and_serve(), timeout=budget(5.0))
        finally:
            await host._quiesce_frame_tasks()

    rows = [
        r.attributes for r in caplog.records if getattr(r, "event_name", None) == "host_tunnel"
    ]
    assert [r["phase"] for r in rows] == ["connected", "disconnected"] * 2
    assert len(hellos) == 2
    assert hellos[0].connection_id != hellos[1].connection_id
    for hello, (start, end) in zip(hellos, (rows[:2], rows[2:]), strict=True):
        assert hello.connection_id
        assert start["connection_id"] == end["connection_id"] == hello.connection_id
        assert start["last_app_ping_received_age_s"] is None
        assert start["last_app_pong_sent_age_s"] is None
        assert end["tunnel_side"] == "host"
        assert end["last_app_ping_received_age_s"] is not None
        assert end["last_app_pong_sent_age_s"] is not None
        assert end["protocol_ping_interval_s"] == 30.0
        assert end["protocol_ping_timeout_s"] == 90.0
        assert end["transport_close_code"] == (1006 if abrupt else 1000)
        assert end["close_rcvd_code"] == (None if abrupt else 1000)
        assert end["close_rcvd_reason"] == (None if abrupt else "finished")
        assert end["close_sent_code"] == (None if abrupt else 1000)
        assert end["sends_in_flight"] == 0
    assert not any(getattr(r, "event_name", None) == "host_tunnel_health" for r in caplog.records)


def _refused_exc() -> ConnectionRefusedError:
    """A single-stack connection-refused, as asyncio raises it.

    :returns: ``ConnectionRefusedError`` with the platform's errno set.
    """
    return ConnectionRefusedError(errno.ECONNREFUSED, "Connect call failed ('127.0.0.1', 5566)")


def _dual_stack_refused_exc() -> OSError:
    """The combined dual-stack refusal asyncio raises for ``localhost``.

    ``create_connection`` folds the per-address failures into one
    ``OSError`` whose errno is lost — only the per-address ``[Errno N]``
    texts survive in the message.

    :returns: ``OSError`` shaped like asyncio's combined failure.
    """
    e = errno.ECONNREFUSED
    return OSError(
        f"Multiple exceptions: [Errno {e}] Connect call failed ('::1', 5566, 0, 0), "
        f"[Errno {e}] Connect call failed ('127.0.0.1', 5566)"
    )


@pytest.mark.parametrize(
    ("refused_exc", "server_url"),
    [
        (_refused_exc(), "http://127.0.0.1:5566"),
        (_dual_stack_refused_exc(), "http://localhost:5566"),
    ],
    ids=["single-stack", "dual-stack-combined"],
)
async def test_loopback_host_exits_after_sustained_connection_refused(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    refused_exc: OSError,
    server_url: str,
) -> None:
    """Persistent connection-refused against a loopback server exits the host.

    A dead local server never comes back on its own, yet the reconnect
    loop retried forever at the backoff cap — zombie hosts looped for
    days against dead loopback ports. After a bounded refused streak the
    host must log one clear ERROR and exit via the permanent-failure
    path. Dual-stack refusals arrive as asyncio's combined ``OSError``
    (errno lost) and must count exactly the same.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._LOOPBACK_REFUSED_FATAL_ATTEMPTS", 3)
    spy = _ConnectSpy([refused_exc])
    _patch_connect(monkeypatch, spy)
    host = _host(server_url)

    with caplog.at_level(logging.ERROR, logger="omnigent.host.connect"):
        with pytest.raises(HostConnectError) as excinfo:
            await host.run()

    # Exactly the threshold — no premature death, no infinite loop.
    assert spy.call_count == 3
    # The fatal message names the dead address (printed by run_host_process).
    assert server_url in str(excinfo.value)
    # ONE clear ERROR explaining the exit, not one per retry.
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert server_url in errors[0].message
    assert "no server is listening" in errors[0].message


async def test_remote_host_retries_connection_refused_past_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Connection-refused against a REMOTE server never turns fatal.

    A refusal from a remote endpoint can be an outage or a rolling
    deploy — it recovers, so the host must keep retrying past the
    loopback fatal threshold. Only loopback refusals prove the server
    is gone for good.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._LOOPBACK_REFUSED_FATAL_ATTEMPTS", 3)
    refused = _refused_exc()
    # More refusals than the threshold, then a cancel to end the test.
    spy = _ConnectSpy([refused, refused, refused, refused, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    # Returns normally: a fatal misfire would raise HostConnectError on
    # the 3rd refusal (call_count 3) instead of reaching the cancel.
    await host.run()

    # 5 = 4 retried refusals (past the threshold of 3) + the ending cancel.
    assert spy.call_count == 5


def _reconnect_waits(caplog: pytest.LogCaptureFixture) -> list[tuple[int, float]]:
    """Each logged reconnect as ``(log level, seconds waited)``, in order."""
    return [
        (record.levelno, float(record.args[1]))  # type: ignore[index, arg-type]
        for record in caplog.records
        if record.msg.startswith("Host tunnel disconnected: %s. Reconnecting in")
    ]


@pytest.mark.parametrize(
    ("server_url", "window"),
    [
        ("http://127.0.0.1:5566", "_REFUSED_PROMPT_WINDOW_LOOPBACK_S"),
        ("https://omnigent.example.com", "_REFUSED_PROMPT_WINDOW_REMOTE_S"),
    ],
)
async def test_refused_connections_are_retried_promptly_while_a_server_restarts(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    server_url: str,
    window: str,
) -> None:
    """A restarting server refuses connections; the host must find it soon after it listens.

    The backoff ladder would leave the host up to its cap behind a server
    that is already back. Only the first refusal of the outage is a warning.
    """
    monkeypatch.setattr("omnigent.host.connect._REFUSED_RETRY_S", 0.001)
    monkeypatch.setattr(f"omnigent.host.connect.{window}", 60.0)
    refused = _refused_exc()
    spy = _ConnectSpy([refused, refused, refused, refused, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.DEBUG, logger="omnigent.host.connect"):
        await _host(server_url).run()

    waits = _reconnect_waits(caplog)
    assert len(waits) == 4
    # The ladder starts at 0.5s and doubles; every wait here is the prompt cadence.
    assert all(wait_s <= 0.002 for _level, wait_s in waits)
    assert [level for level, _wait_s in waits] == [logging.WARNING] + [logging.DEBUG] * 3


async def test_refused_retries_cross_the_window_and_restart_after_a_connect(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Prompt retries last for the window, then back off, and an accepted connect rearms them."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.02)
    monkeypatch.setattr("omnigent.host.connect._REFUSED_RETRY_S", 0.001)
    monkeypatch.setattr("omnigent.host.connect._REFUSED_PROMPT_WINDOW_LOOPBACK_S", 25.0)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    clock_offset_s = 0.0

    class _SteppedClock:
        """The real ``time`` module with a monotonic clock the test advances."""

        def __getattr__(self, name: str) -> object:
            return getattr(time, name)

        def monotonic(self) -> float:
            return time.monotonic() + clock_offset_s

    monkeypatch.setattr("omnigent.host.connect.time", _SteppedClock())
    refused = _refused_exc()
    spy = _ConnectSpy(
        [refused, refused, refused, refused, None, refused, asyncio.CancelledError()]
    )

    def _connect_ten_seconds_later(url: str, **kwargs: object) -> object:
        nonlocal clock_offset_s
        clock_offset_s += 10.0
        return spy(url, **kwargs)

    _patch_connect(monkeypatch, spy)
    monkeypatch.setattr("websockets.asyncio.client.connect", _connect_ten_seconds_later)
    host = _host("http://127.0.0.1:5566")
    serve_frames = host._serve_frames
    refused_since_when_serving: list[float | None] = []

    async def _serve_frames_recording_outage(*args: object, **kwargs: object) -> object:
        # Read before the tunnel drops: the drop clears the outage on its own.
        refused_since_when_serving.append(host._refused_since)
        return await serve_frames(*args, **kwargs)

    monkeypatch.setattr(host, "_serve_frames", _serve_frames_recording_outage)

    with caplog.at_level(logging.DEBUG, logger="omnigent.host.connect"):
        await host.run()

    assert refused_since_when_serving == [None]
    levels = [level for level, _wait_s in _reconnect_waits(caplog)]
    # One warning per outage while retrying promptly; the backoff ladder warns again.
    assert levels[:4] == [logging.WARNING, logging.DEBUG, logging.DEBUG, logging.WARNING]
    assert levels[-1] == logging.WARNING
    waits = [wait_s for _level, wait_s in _reconnect_waits(caplog)]
    # Refusals at 0s, 10s and 20s into the outage are inside the 25s window.
    assert all(wait_s <= 0.002 for wait_s in waits[:3])
    # The refusal at 30s is past it and backs off.
    assert waits[3] >= 0.01
    # The refusal after the accepted connect starts a new window.
    assert waits[-1] <= 0.002


async def test_other_connection_failures_keep_the_backoff_ladder(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a refusal proves nothing is listening; other failures still back off."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.02)
    monkeypatch.setattr("omnigent.host.connect._REFUSED_RETRY_S", 0.0)
    reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    spy = _ConnectSpy([reset, reset, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.DEBUG, logger="omnigent.host.connect"):
        await _host("http://127.0.0.1:5566").run()

    waits = _reconnect_waits(caplog)
    assert len(waits) == 2
    assert all(wait_s >= 0.01 for _level, wait_s in waits)


async def test_accepted_connect_resets_loopback_refused_streak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful connect resets the loopback refused streak.

    Only CONSECUTIVE refusals may kill the host: a streak interrupted by
    a real connection (server came back, then died again) must start
    counting from zero, not inherit pre-recovery refusals.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._LOOPBACK_REFUSED_FATAL_ATTEMPTS", 3)
    # The accepted connect sends a real hello; skip its slow CLI probes —
    # only the streak accounting is under test here.
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    refused = _refused_exc()
    # 2 refusals (one short of fatal), an accepted upgrade (its tunnel
    # drops on first recv), then refusals repeating until fatal.
    spy = _ConnectSpy([refused, refused, None, refused])
    _patch_connect(monkeypatch, spy)
    host = _host("http://localhost:5566")

    with pytest.raises(HostConnectError):
        await host.run()

    # 6 = 2 refusals + accepted connect + 3 FRESH refusals to reach the
    # threshold. 5 would mean the accepted connect did not reset the
    # streak (pre-recovery refusals were counted toward the exit).
    assert spy.call_count == 6


@pytest.mark.parametrize("console_error", [None, BrokenPipeError(), ValueError("closed")])
def test_run_host_process_exits_nonzero_on_fatal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    console_error: Exception | None,
) -> None:
    """run_host_process surfaces a fatal tunnel failure as its own exit code.

    The CLI entry point must print the cause + fix and exit non-zero, not
    hang silently. The code is the dedicated fatal one rather than a bare
    1, so an in-sandbox supervisor can tell "this can never succeed" from
    "this crashed" and stand down instead of restarting a bad credential
    forever. Driven through the real ``asyncio.run`` path, so this is a
    sync test.
    """
    _patch_connect(monkeypatch, _ConnectSpy([_invalid_status(403)]))

    with (
        patch("omnigent.host.connect.print", side_effect=console_error, create=True)
        if console_error is not None
        else contextlib.nullcontext(),
        pytest.raises(SystemExit) as excinfo,
    ):
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    # Non-zero exit so callers/CI see the failure, and distinguishable
    # from a crash so supervision doesn't retry it.
    assert excinfo.value.code == HOST_FATAL_EXIT_CODE
    assert HOST_FATAL_EXIT_CODE != 1
    assert _host_exit_reasons(caplog) == ["fatal_connect"]
    assert isinstance(excinfo.value.__cause__, HostConnectError)
    assert "HTTP 403" in str(excinfo.value.__cause__)
    if console_error is None:
        err = capsys.readouterr().err
        # The actionable message reached stderr (banner + the 403 cause).
        assert "Could not connect" in err
        assert "HTTP 403" in err


def _host_exit_reasons(caplog: pytest.LogCaptureFixture) -> list[object]:
    return [
        r.attributes["reason"]  # type: ignore[attr-defined]
        for r in caplog.records
        if getattr(r, "event_name", None) == "host_exiting"
    ]


def test_run_host_process_logs_fatal_exit_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A fatal tunnel failure is logged, not only printed, so the sink sees it."""
    caplog.set_level(logging.INFO, logger="omnigent.host.crash_reporting")
    _patch_connect(monkeypatch, _ConnectSpy([_invalid_status(403)]))

    with pytest.raises(SystemExit):
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    assert _host_exit_reasons(caplog) == ["fatal_connect"]
    assert any(getattr(r, "event_name", None) == "host_started" for r in caplog.records)


def test_run_host_process_logs_clean_exit_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.host.crash_reporting")
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))

    run_host_process(
        server_url="https://app.example.databricks.com",
        config_path=tmp_path / "config.yaml",
    )

    assert _host_exit_reasons(caplog) == ["clean"]


def test_run_host_process_logs_crash_during_setup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A setup crash is reported even when the caller catches it before excepthook."""
    caplog.set_level(logging.INFO, logger="omnigent.host.crash_reporting")

    def _boom(*_args: object) -> None:
        raise RuntimeError("setup exploded")

    monkeypatch.setattr("omnigent.git_credential_github.begin_host_github_setup", _boom)

    with pytest.raises(RuntimeError, match="setup exploded"):
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    assert _host_exit_reasons(caplog) == ["uncaught"]


async def test_run_host_process_invalid_host_id_exits_actionably(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed configured identity is a user error, not a CLI crash."""
    monkeypatch.setenv("OMNIGENT_HOST_ID", "not-a-uuid")
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-test")

    with pytest.raises(SystemExit) as excinfo:
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    assert excinfo.value.code == HOST_FATAL_EXIT_CODE
    err = capsys.readouterr().err
    assert "Could not start host" in err
    assert "OMNIGENT_HOST_ID" in err
    assert "not-a-uuid" in err


def test_run_host_process_mirrors_structured_logs_on_foreground_tty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Foreground ``omnigent host`` mirrors logs like ``omnigent server``."""
    monkeypatch.delenv("OMNIGENT_LOG_TO_STDERR", raising=False)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))

    with patch(
        "omnigent.host.connect.configure_process_logging",
        return_value=tmp_path / "host.log",
    ) as configure_logging:
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    configure_logging.assert_called_once_with("host", log_to_stderr=True)


@pytest.mark.parametrize("failing_step", [None, "startup", "serve", "exit"])
def test_run_host_process_prints_to_its_terminal_through_a_writer_thread(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failing_step: str | None,
) -> None:
    """The host prints through terminal writers and restores its streams, even if a step fails."""
    from omnigent import process_logging
    from omnigent.host import connect as connect_mod
    from omnigent.host import crash_reporting
    from omnigent.process_logging import TerminalWriter

    monkeypatch.setattr(process_logging, "_shared_terminal_writers", {})
    monkeypatch.setattr(process_logging, "_live_terminal_writers", weakref.WeakSet())
    monkeypatch.setattr(process_logging, "_threaded_terminal_mirrors", 0)
    original_streams = (sys.stdout, sys.stderr)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    streams_while_serving: list[tuple[object, object]] = []

    def serve(*_args: object, **_kwargs: object) -> bool:
        streams_while_serving.append((sys.stdout, sys.stderr))
        print("✓ Connected as 'test-host'")
        if failing_step == "serve":
            raise KeyboardInterrupt
        return False

    def fail(message: str) -> None:
        raise RuntimeError(message)

    monkeypatch.setattr(connect_mod, "_serve_host_until_exit", serve)
    configure_logging = patch(
        "omnigent.host.connect.configure_process_logging", return_value=tmp_path / "host.log"
    )
    expected_error: contextlib.AbstractContextManager[object] = contextlib.nullcontext()
    if failing_step == "startup":
        configure_logging = patch(
            "omnigent.host.connect.configure_process_logging",
            side_effect=lambda *_a, **_k: fail("logging setup failed"),
        )
        expected_error = pytest.raises(RuntimeError, match="logging setup failed")
    elif failing_step == "serve":
        expected_error = pytest.raises(KeyboardInterrupt)
    elif failing_step == "exit":

        def fail_restore() -> None:
            fail("signal handler restore failed")

        monkeypatch.setattr(crash_reporting, "install_host_signal_handlers", lambda: fail_restore)
        expected_error = pytest.raises(RuntimeError, match="signal handler restore failed")
    with configure_logging, expected_error:
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    assert (sys.stdout, sys.stderr) == original_streams
    if failing_step != "startup":
        [(stdout, stderr)] = streams_while_serving
        assert isinstance(stdout, TerminalWriter)
        assert isinstance(stderr, TerminalWriter)
        assert "✓ Connected as 'test-host'\n" in capsys.readouterr().out


def test_run_host_process_keys_its_tunnel_from_the_launch_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed launch's ``host.slice_key_enabled`` keys the very first tunnel handshake."""
    host_id = "0123456789abcdef0123456789abcdef"
    config = tmp_path / "config.yaml"
    config.write_text("host:\n  slice_key_enabled: true\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))
    monkeypatch.setenv("OMNIGENT_HOST_ID", host_id)
    monkeypatch.setenv("OMNIGENT_HOST_NAME", "managed-01234567")
    monkeypatch.delenv("OMNIGENT_RUNNER_SLICE_KEY", raising=False)
    # Set first so teardown restores the variable the startup export writes.
    monkeypatch.setenv("OMNIGENT_HOST_SLICE_KEY_ENABLED", "")
    monkeypatch.delenv("OMNIGENT_HOST_SLICE_KEY_ENABLED")
    spy = _ConnectSpy([asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    run_host_process(server_url="https://srv.example.com", config_path=config)

    headers = spy.calls[0]["additional_headers"]
    assert headers["X-Databricks-Omnigent-Slice-Key"] == host_id  # type: ignore[index]


def test_run_host_process_announces_session_log_dir_on_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``omnigent host`` names the session-log dir on start (was silent).

    The reported regression: ``omnigent host`` ran completely silently, so a
    quiet/stuck host gave no hint where to look. The startup banner now points
    at the per-session runner log dir up front; the exact ``runner-*.log`` is
    printed later when each runner launches. We stub the tunnel to a clean
    cancel so ``run()`` returns immediately, and repoint ``Path.home`` so the
    advertised dir resolves under tmp.
    """
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))
    # A single CancelledError ends the connect loop cleanly (no fatal exit),
    # so run_host_process returns after printing the startup banner.
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))

    run_host_process(
        server_url="https://app.example.databricks.com",
        config_path=tmp_path / "config.yaml",
    )

    out = capsys.readouterr().out
    assert "Session logs: ~/.omnigent/logs/runner/" in out
    assert "This host's log: ~/.omnigent/logs/host/host-" in out


async def test_run_starts_and_shuts_down_host_maintenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host lifecycle owns the janitor without joining runner startup."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))
    calls: list[str] = []

    class _RecordingLifecycleLock:
        target = "test-target"

        def acquire(self) -> bool:
            calls.append("acquire")
            return True

        def still_owner(self) -> bool:
            return True

        def release(self) -> None:
            calls.append("release")

    class _RecordingJanitor:
        def start(self) -> None:
            calls.append("start")

        async def shutdown(self) -> None:
            calls.append("shutdown")

    janitor = _RecordingJanitor()
    janitor_roots: list[Path | None] = []

    def _for_host(*, harness_tmp_parent: Path | None = None) -> _RecordingJanitor:
        janitor_roots.append(harness_tmp_parent)
        return janitor

    monkeypatch.setattr(HostMaintenanceJanitor, "for_host", _for_host)
    host = _host()
    host._lifecycle_lock = _RecordingLifecycleLock()  # type: ignore[assignment]
    monkeypatch.setattr(host, "_cleanup_runners", lambda: calls.append("cleanup_runners"))

    await host.run()

    assert calls == ["acquire", "start", "shutdown", "cleanup_runners", "release"]
    assert janitor_roots == [host._harness_tmp_parent]
    assert host._maintenance_janitor is None


async def test_run_survives_host_maintenance_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Best-effort cleanup cannot prevent host registration."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))

    def _raise(**_kwargs: object) -> None:
        raise RuntimeError("janitor unavailable")

    monkeypatch.setattr(HostMaintenanceJanitor, "for_host", _raise)
    host = _host()

    await host.run()

    assert host._maintenance_janitor is None


async def test_launch_cancelled_midspawn_does_not_leak_untracked_runner(
    tmp_path: Path,
) -> None:
    """Cancelling a launch mid-spawn tears the runner down instead of leaking it.

    ``_handle_launch`` registers the handle in ``_runners`` only after the spawn
    thread returns, so a cancellation in that window used to leave a live runner
    that was never watched, stopped, or reaped (and whose exit status the zygote
    would retain forever). The spawn is shielded and the abandoned process is
    terminated.
    """
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []
    spawn_started = threading.Event()
    release_spawn = threading.Event()

    def _slow_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        """Spawn a long-lived process, signalling once it exists.

        :param args: Command args (ignored — a real sleep stands in).
        :param kwargs: Popen kwargs (ignored).
        :returns: A real subprocess handle.
        """
        proc = original_popen(
            ["sleep", "60"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        spawned.append(proc)
        spawn_started.set()
        # Stay inside the shielded spawn until the test has issued its cancel.
        # Returning here immediately let a loaded machine finish the launch
        # before the cancel landed, so the cancel missed the leak window.
        release_spawn.wait(10.0)
        return proc

    frame = HostLaunchRunnerFrame(
        request_id="req_cancel",
        binding_token="tok_cancel",
        workspace=str(workspace),
    )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_slow_popen):
        task = asyncio.create_task(host._handle_launch(frame))
        # Cancel only once the spawn thread has actually created the process,
        # so we exercise the real leak window rather than a pre-spawn cancel.
        await asyncio.to_thread(spawn_started.wait, 10.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert host._runner_stop_tasks, "abandoned spawn teardown was not retained"
        release_spawn.set()
        await host._drain_runner_stop_tasks()

    assert spawned, "the spawn thread should have created a process"
    # Never registered (that is the leak window) ...
    assert not host._runners
    # ... but also not left running: the retained teardown task terminates it.
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and spawned[0].poll() is None:
        await asyncio.sleep(0.05)
    assert spawned[0].poll() is not None, "abandoned runner was leaked, still alive"
    while time.monotonic() < deadline and not maintenance_reasons:
        await asyncio.sleep(0.01)
    assert maintenance_reasons == ["runner_spawn_abandoned"]


@pytest.mark.parametrize("cancel_during_poll", [False, True])
async def test_initial_runner_poll_keeps_loop_responsive_and_cancellation_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_during_poll: bool
) -> None:
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    loop = asyncio.get_running_loop()
    loop_thread_id = threading.get_ident()
    poll_started = asyncio.Event()
    release_poll = threading.Event()
    poll_thread_ids: list[int] = []
    proc = subprocess.Popen(["sleep", "60"])
    real_poll = proc.poll

    def gated_poll() -> int | None:
        thread_id = threading.get_ident()
        poll_thread_ids.append(thread_id)
        loop.call_soon_threadsafe(poll_started.set)
        if thread_id != loop_thread_id:
            release_poll.wait(5.0)
        return real_poll()

    monkeypatch.setattr(proc, "poll", gated_poll)
    monkeypatch.setattr(host, "_spawn_runner_proc", lambda *_: (proc, tmp_path / "runner.log"))
    frame = HostLaunchRunnerFrame(
        request_id="req_initial_poll",
        binding_token="token_initial_poll",
        workspace=str(tmp_path),
    )
    launch = asyncio.create_task(host._handle_launch(frame))
    try:
        await asyncio.wait_for(poll_started.wait(), timeout=5.0)
        assert loop_thread_id not in poll_thread_ids, "runner poll blocked the host event loop"
        assert not launch.done()
        assert frame.request_id in host._spawned_launch_requests
        assert not host._runners
        if cancel_during_poll:
            launch.cancel()
            with pytest.raises(asyncio.CancelledError):
                await launch
            assert host._runner_stop_tasks
            release_poll.set()
            await host._drain_runner_stop_tasks()
            assert real_poll() is not None, "cancellation abandoned the spawned runner"
            assert not host._runners
        else:
            release_poll.set()
            result = await launch
            assert result.status == "launched"
            assert result.runner_id == token_bound_runner_id(frame.binding_token)
            assert host._runners[result.runner_id].proc is proc
    finally:
        release_poll.set()
        await _cancel(launch)
        _cleanup_host(host)
        if real_poll() is None:
            proc.terminate()
        proc.wait()
        await host._drain_runner_stop_tasks()


@pytest.mark.timeout(5, method="signal")
async def test_drain_runner_stop_tasks_removes_completed_tasks_before_callbacks() -> None:
    host = _make_host_process()
    task = asyncio.create_task(asyncio.sleep(0))
    await task
    host._runner_stop_tasks.add(task)
    task.add_done_callback(host._runner_stop_tasks.discard)

    await host._drain_runner_stop_tasks()

    assert not host._runner_stop_tasks


async def test_handle_model_options_serves_codex_probe_rows_and_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Databricks-routed Codex request is answered by the harness probe.

    The probe rows pass through verbatim with their ids as the routable
    set, and the second request is served from the fingerprint cache —
    the harness is booted once.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server

    monkeypatch.setattr(
        codex_native_app_server,
        "resolve_native_codex_launch",
        lambda *, model: codex_native_app_server.NativeCodexLaunch(
            config_overrides=[],
            model="databricks-gpt-5-4",
            profile="oss",
        ),
    )
    probe_calls: list[int] = []

    async def _fake_probe(**_kwargs: object) -> list[dict[str, object]]:
        probe_calls.append(1)
        return [
            {"id": "gpt-5.6-sol", "displayName": "GPT-5.6-Sol"},
            {"id": "gpt-5.4", "displayName": "gpt-5.4", "isDefault": True},
        ]

    monkeypatch.setattr(codex_native_app_server, "probe_codex_model_options", _fake_probe)
    monkeypatch.setattr(
        "omnigent.host.connect._model_configuration_source_for_harness", lambda harness: None
    )
    host = _make_host_process()

    first = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_1", harness="codex-native"),
    )
    second = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_2", harness="codex-native"),
    )

    assert first == HostModelOptionsResultFrame(
        request_id="req_1",
        status="ok",
        models=[
            {"id": "gpt-5.6-sol", "displayName": "GPT-5.6-Sol"},
            {"id": "gpt-5.4", "displayName": "gpt-5.4", "isDefault": True},
        ],
        routable_models=["gpt-5.6-sol", "gpt-5.4"],
    )
    assert second.models == first.models
    assert probe_calls == [1]
    _cleanup_host(host)


async def test_handle_model_options_serves_claude_sdk_endpoint_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK-mode Claude is a pass-through client, so the endpoint listing is
    the harness truth — served in the exact wire spelling the SDK sends."""
    from omnigent.models.model_catalog import ModelEntry, ModelListing

    def _fake_listing(spec: object, harness: str) -> ModelListing:
        assert harness == "claude-sdk"
        return ModelListing(
            source="gateway",
            verified=True,
            models=(
                ModelEntry(id="databricks-claude-sonnet-5", family="claude"),
                ModelEntry(id="databricks-claude-opus-4-8", family="claude"),
            ),
            note="test catalog",
        )

    monkeypatch.setattr("omnigent.models.model_catalog.list_models_for_worker", _fake_listing)
    host = _make_host_process()

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_sdk", harness="claude-sdk"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_sdk",
        status="ok",
        models=[
            {"id": "databricks-claude-sonnet-5", "displayName": "databricks-claude-sonnet-5"},
            {"id": "databricks-claude-opus-4-8", "displayName": "databricks-claude-opus-4-8"},
        ],
        routable_models=["databricks-claude-sonnet-5", "databricks-claude-opus-4-8"],
    )
    _cleanup_host(host)


async def test_handle_model_options_claude_sdk_rides_the_probe_when_endpoints_list_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscription SDK launch serves the claude CLI's probed rows.

    Subscription providers list nothing endpoint-side (the curated
    stand-ins are gone), and the SDK drives the claude CLI — so the CLI's
    probed listing is the truth for this lane too.
    """
    from omnigent.host.connect import ModelOptionsResult
    from omnigent.models.model_catalog import ModelListing

    def _fake_listing(spec: object, harness: str) -> ModelListing:
        assert harness == "claude-sdk"
        return ModelListing(
            source="static",
            verified=False,
            models=(),
            note="the claude CLI login exposes no model-listing API before launch",
        )

    monkeypatch.setattr("omnigent.models.model_catalog.list_models_for_worker", _fake_listing)
    host = _make_host_process()

    async def _fake_probed() -> ModelOptionsResult:
        return ModelOptionsResult(
            models=[{"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"}],
            routable_models=[],
        )

    monkeypatch.setattr(host, "_probed_claude_model_options", _fake_probed)

    result = await host._handle_model_options(
        HostModelOptionsFrame(request_id="req_sdk_sub", harness="claude-sdk"),
    )

    assert result == HostModelOptionsResultFrame(
        request_id="req_sdk_sub",
        status="ok",
        models=[{"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5"}],
        routable_models=[],
    )
    _cleanup_host(host)


@pytest.mark.parametrize("stale", [False, True], ids=["fresh", "stale"])
async def test_handle_model_options_claude_sdk_serves_the_replayed_store_rows(
    stale: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A store-backed CLI-login listing serves the CLI-login catalog's own rows.

    Those rows keep the probe's display names, aliases and default; the listing's
    wire ids stay routable. A stale catalog still serves at once and refreshes in
    the background on the CLI-login launch, never a re-resolved native config.
    """
    from omnigent.harnesses.claude_native import main as claude_native
    from omnigent.models import model_catalog_store
    from omnigent.models.model_catalog import ModelEntry, ModelListing

    monkeypatch.setattr(model_catalog_store, "_data_dir", lambda: tmp_path)
    rows = [
        {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet 5", "isDefault": True}
    ]
    fingerprint = claude_native.claude_catalog_fingerprint(None)
    model_catalog_store.write_catalog("claude-native", fingerprint, rows)
    if stale:
        old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
        os.utime(model_catalog_store.catalog_path("claude-native", fingerprint), (old, old))
    probed_configs: list[object] = []
    release_probe = asyncio.Event()

    async def _probe(claude_config: object) -> list[dict[str, object]]:
        probed_configs.append(claude_config)
        await release_probe.wait()
        return rows

    def _fake_listing(spec: object, harness: str) -> ModelListing:
        assert harness == "claude-sdk"
        return ModelListing(
            source="cli",
            verified=not stale,
            models=(ModelEntry(id="claude-sonnet-5", family="claude"),),
            note="test catalog",
        )

    monkeypatch.setattr(claude_native, "claude_model_catalog", _probe)
    monkeypatch.setattr("omnigent.models.model_catalog.list_models_for_worker", _fake_listing)
    monkeypatch.setattr(
        "omnigent.host.connect._model_configuration_source_for_harness", lambda harness: None
    )
    host = _make_host_process()

    async def _unexpected_probe() -> None:
        raise AssertionError("a store-backed listing must not re-resolve the native config")

    monkeypatch.setattr(host, "_probed_claude_model_options", _unexpected_probe)

    try:
        # The probe stays blocked, so a reply proves the picker never waits on the refresh.
        result = await asyncio.wait_for(
            host._handle_model_options(
                HostModelOptionsFrame(request_id="req_sdk_store", harness="claude-sdk"),
            ),
            timeout=10,
        )
        assert result == HostModelOptionsResultFrame(
            request_id="req_sdk_store",
            status="ok",
            models=rows,
            routable_models=["claude-sonnet-5"],
        )
    finally:
        release_probe.set()
        refresh = model_catalog_store._inflight.get(("claude-native", fingerprint))
        if refresh is not None:
            await refresh
    assert probed_configs == ([None] if stale else [])
    assert not model_catalog_store.catalog_is_stale("claude-native", fingerprint)
    _cleanup_host(host)


async def test_model_options_frame_replies_off_the_receive_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A slow probe must not stall the tunnel receive loop.

    ``_handle_raw_message`` returns while the probe is still blocked; the
    reply frame arrives from the dispatched task once the probe finishes.
    """
    from omnigent.harnesses.codex_native import app_server as codex_native_app_server
    from omnigent.host.frames import encode_host_frame

    monkeypatch.setattr(
        codex_native_app_server,
        "resolve_native_codex_launch",
        lambda *, model: codex_native_app_server.NativeCodexLaunch(
            config_overrides=[],
            model=None,
            profile="oss",
        ),
    )
    release_probe = asyncio.Event()

    async def _slow_probe(**_kwargs: object) -> list[dict[str, object]]:
        await release_probe.wait()
        return [{"id": "gpt-5.6-sol", "displayName": "GPT-5.6-Sol"}]

    monkeypatch.setattr(codex_native_app_server, "probe_codex_model_options", _slow_probe)
    monkeypatch.setattr(
        "omnigent.host.connect._model_configuration_source_for_harness", lambda harness: None
    )
    host = _make_host_process()
    ws = _RecordingWS()
    raw = encode_host_frame(HostModelOptionsFrame(request_id="req_slow", harness="codex-native"))

    # Starting the frame task returns immediately — the receive loop is free
    # while the probe blocks; the reply arrives from the frame's own task.
    host._start_frame_task(ws, raw)  # type: ignore[arg-type] — duck-typed ws
    await asyncio.sleep(0.05)
    assert ws.sent == []

    release_probe.set()
    await asyncio.wait_for(ws.first_send.wait(), timeout=2.0)
    reply = decode_host_frame(ws.sent[0])
    assert isinstance(reply, HostModelOptionsResultFrame)
    assert reply.request_id == "req_slow"
    assert reply.status == "ok"
    assert reply.models == [{"id": "gpt-5.6-sol", "displayName": "GPT-5.6-Sol"}]
    _cleanup_host(host)


async def test_dns_errno_failure_is_not_a_recycle(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Windows errno 11001 (getaddrinfo failed) is not close code 1001.

    The old substring classifier matched "1001" inside "11001", so a
    sustained DNS outage (VPN down) classified every failure as an explicit
    recycle and reconnected at the 0.5s prompt cadence indefinitely — 2
    attempts/second, 122k attempts overnight in the field report.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.0)
    dns_failure = OSError(11001, "getaddrinfo failed")
    spy = _ConnectSpy([dns_failure, dns_failure, dns_failure, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await host.run()

    assert spy.call_count == 4
    reconnects = [
        record.message for record in caplog.records if "Reconnecting in" in record.message
    ]
    assert len(reconnects) == 3
    assert not any("(recycle" in r for r in reconnects), (
        "a DNS resolution failure must take the backoff ladder, not the prompt recycle cadence"
    )


@pytest.mark.parametrize("port", [502, 1001, 1012])
async def test_endpoint_port_is_not_a_recycle(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    port: int,
) -> None:
    """Standalone numbers in transport errors are not protocol status codes."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    failure = OSError(f"Connect call failed ('203.0.113.1', {port})")
    spy = _ConnectSpy([failure, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _host().run()

    reconnects = [
        record.message for record in caplog.records if "Reconnecting in" in record.message
    ]
    assert len(reconnects) == 1
    assert "(recycle" not in reconnects[0]


async def test_admission_error_queued_before_a_close_stops_the_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A server that refuses the host and closes before reading the hello still stops it."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    calls: list[str] = []

    def _connect(url: str, **_kwargs: object) -> _RefusedBeforeHello:
        calls.append(url)
        return _RefusedBeforeHello()

    _patch_connect(monkeypatch, _connect)  # type: ignore[arg-type]

    with pytest.raises(HostConnectError, match="during admission: Execution is temporarily"):
        await asyncio.wait_for(_host().run(), timeout=10)
    assert len(calls) == 1


async def test_sustained_recycle_failures_fall_back_to_backoff(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A sustained run of recycle-classified failures is an outage, not a cycle.

    The prompt cadence exists for a brief ingress recycle; when the same
    classification fires attempt after attempt without a connection ever
    establishing (proxy 502 while the server is down), the daemon must back
    off instead of hammering the endpoint twice a second forever.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RECYCLE_PROMPT_MAX_STREAK", 3)
    # Raised AT CONNECT TIME (never accepted): an ingress-classified outage.
    rejected = _invalid_status(502)
    spy = _ConnectSpy([rejected] * 6 + [asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await host.run()

    assert spy.call_count == 7
    reconnects = [
        record.message for record in caplog.records if "Reconnecting in" in record.message
    ]
    assert len(reconnects) == 6
    prompt = [i for i, r in enumerate(reconnects) if "(recycle" in r]
    # The first _RECYCLE_PROMPT_MAX_STREAK attempts are prompt; every attempt
    # after that takes the backoff ladder.
    assert prompt == [0, 1, 2], f"prompt cadence must stop after the streak cap: {prompt}"


async def test_rate_limited_upgrades_honor_the_hint_and_keep_backing_off(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 429 waits at least its ``Retry-After``; without one the wait doubles.

    An unrelated failure between limited attempts must not reset the limit's
    backoff to its fastest rate.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_BACKOFF_BASE_S", 0.01)
    reset = ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")
    spy = _ConnectSpy(
        [
            _invalid_status(429, retry_after="0.05"),
            _invalid_status(429),
            _invalid_status(429),
            reset,
            _invalid_status(429),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _host().run()

    waits = [wait_s for _level, wait_s in _reconnect_waits(caplog)]
    assert len(waits) == 5
    assert 0.05 <= waits[0] <= 0.05 * 1.2
    assert 0.01 <= waits[1] <= 0.02
    assert 0.02 <= waits[2] <= 0.04
    assert waits[3] == 0.0
    assert 0.04 <= waits[4] <= 0.08


async def test_rate_limit_backoff_is_capped_and_resets_after_a_working_tunnel(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Hints and the hint-less backoff are capped; a tunnel that carried frames resets it."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_BACKOFF_BASE_S", 0.01)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_BACKOFF_CAP_S", 0.04)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_MAX_HINT_S", 0.05)
    # No jitter: a hinted wait is the (capped) hint, a hint-less one half its step.
    monkeypatch.setattr("omnigent.host.connect.random.random", lambda: 0.0)
    spy = _ConnectSpy(
        [
            _invalid_status(429, retry_after="999"),
            _invalid_status(429),
            _invalid_status(429),
            _invalid_status(429),
            3,
            _invalid_status(429),
            asyncio.CancelledError(),
        ]
    )
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _host().run()

    waits = [wait_s for _level, wait_s in _reconnect_waits(caplog)]
    assert waits == [0.05, 0.01, 0.02, 0.02, 0.0, 0.005]


async def test_a_repeated_short_rate_limit_hint_is_a_floor_not_the_whole_wait(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Repeated 429s with a short ``Retry-After`` keep backing off past the hint."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_BACKOFF_BASE_S", 0.01)
    # No jitter: each wait is the larger of the hint and half the backoff step.
    monkeypatch.setattr("omnigent.host.connect.random.random", lambda: 0.0)
    spy = _ConnectSpy([_invalid_status(429, retry_after="0.01")] * 5 + [asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _host().run()

    waits = [wait_s for _level, wait_s in _reconnect_waits(caplog)]
    assert waits == [0.01, 0.01, 0.02, 0.04, 0.08]


async def test_recycles_spread_reconnects_instead_of_one_instant(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Server recycles reconnect at random points of [base, 6 x base], not exactly at base."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.01)
    recycle = ConnectionClosedError(Close(1012, "service restart"), None)
    spy = _ConnectSpy([recycle] * 5 + [asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _host().run()

    waits = [wait_s for _level, wait_s in _reconnect_waits(caplog)]
    assert len(waits) == 5
    assert all(0.01 <= wait_s <= 0.06 for wait_s in waits)
    assert len(set(waits)) > 1


@pytest.mark.parametrize("console_error", [None, BrokenPipeError, ValueError, OSError])
async def test_silent_connect_streak_escalates_and_slows_reconnects(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    console_error: type[Exception] | None,
) -> None:
    """Repeated accepted-but-silent connections escalate to slow backoff."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._SILENT_CONNECT_ESCALATE_ATTEMPTS", 3)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    spy = _ConnectSpy([None, None, None, None, None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()
    if console_error is not None:
        monkeypatch.setattr(
            "omnigent.host.connect.print", Mock(side_effect=console_error), raising=False
        )

    with (
        caplog.at_level(logging.WARNING, logger="omnigent.host.connect"),
        patch.object(
            _DroppedTunnel,
            "recv",
            new_callable=AsyncMock,
            side_effect=ConnectionClosedError(None, None),
        ) as recv,
    ):
        await host.run()

    assert spy.call_count == 6
    assert recv.await_count == 5
    errors = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "3 consecutive connections but never responded" in errors[0].message
    if console_error is None:
        assert capsys.readouterr().err.count("never responded") == 1
    else:
        failed_streams = [
            record.attributes["stream"]
            for record in caplog.records
            if getattr(record, "event_name", None) == "host_console_write_failed"
        ]
        assert failed_streams.count("stdout") == 5
        assert failed_streams.count("stderr") == 1
    reconnects = [
        record.message for record in caplog.records if "Reconnecting in" in record.message
    ]
    assert len(reconnects) == 5
    assert "(recycle — prompt reconnect)" in reconnects[1]
    assert "(recycle — prompt reconnect)" not in reconnects[-1]


async def test_inbound_frame_resets_silent_connect_streak(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Any inbound frame resets consecutive silent-connection accounting."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_CAP_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._SILENT_CONNECT_ESCALATE_ATTEMPTS", 3)
    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", dict)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", dict)
    spy = _ConnectSpy([None, None, 1, None, None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await host.run()

    assert host._silent_connect_streak == 2
    assert not [record for record in caplog.records if record.levelno == logging.ERROR]


async def test_connection_error_frame_fails_loudly_on_live_receive_path() -> None:
    """A non-retryable server error escapes the live receive loop."""
    host = _host()
    tunnel = _ConnectionErrorTunnel(
        HostConnectionErrorFrame(
            stage="registration",
            error="database unavailable",
            retryable=False,
        )
    )

    with pytest.raises(HostConnectError, match="registration: database unavailable"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type]

    assert len(tunnel.sent) == 1
    assert isinstance(decode_host_frame(tunnel.sent[0]), HostHelloFrame)
    assert host._frame_tasks == set()


async def test_retryable_connection_error_escapes_live_receive_path() -> None:
    """A retryable server error reaches the reconnect loop's exception class."""
    host = _host()
    tunnel = _ConnectionErrorTunnel(
        HostConnectionErrorFrame(
            stage="registration",
            error="database restarting",
            retryable=True,
        )
    )

    with pytest.raises(HostRetryableConnectionError, match="registration: database restarting"):
        await host._serve_frames(tunnel)  # type: ignore[arg-type]

    assert host._frame_tasks == set()


async def test_capabilities_are_initialized_once_across_reconnects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconnect handshakes reuse startup metadata instead of rerunning probes."""
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    calls = {"readiness": 0, "gateway": 0}

    def _readiness() -> dict[str, bool]:
        calls["readiness"] += 1
        return {"pi": True}

    def _gateway() -> dict[str, bool]:
        calls["gateway"] += 1
        return {"codex": True}

    monkeypatch.setattr("omnigent.host.connect.configured_harness_map", _readiness)
    monkeypatch.setattr("omnigent.host.connect.gateway_inference_map", _gateway)
    spy = _ConnectSpy([None, None, asyncio.CancelledError()])
    _patch_connect(monkeypatch, spy)
    host = _host()

    await host.run()

    assert spy.call_count == 3
    assert calls == {"readiness": 1, "gateway": 1}


class _FakeZygote:
    """Scripted ZygoteManager stand-in for the spawn-fallback tests.

    :param fail_at: ``"start"`` or ``"fork"`` — which call raises
        :class:`ZygoteUnavailable`.
    :param running: What ``is_running()`` reports after the failure.
    """

    def __init__(self, *, fail_at: str, running: bool) -> None:
        """Store the failure script.

        :param fail_at: Which call raises.
        :param running: Post-failure ``is_running()`` answer.
        """
        self._fail_at = fail_at
        self._running = running
        self.start_calls = 0
        self.stop_calls = 0

    @property
    def pid(self) -> int:
        """A fixed fake zygote pid."""
        return 4242

    def is_running(self) -> bool:
        """Report the scripted liveness."""
        return self._running

    def start(self) -> None:
        """Raise when scripted to fail at start."""
        self.start_calls += 1
        if self._fail_at == "start":
            raise ZygoteUnavailable("scripted start failure")

    def fork_runner(self, env: dict[str, str], log_path: str, workspace: str) -> object:
        """Always raise — the fork channel is scripted broken."""
        del env, log_path, workspace
        raise ZygoteUnavailable("scripted fork failure")

    def stop(self) -> None:
        """Record the reap."""
        self.stop_calls += 1


class _FakeSpawnedProc:
    """Minimal Popen stand-in for the direct-spawn fallback."""

    pid = 31337

    def poll(self) -> int | None:
        """Report the fake runner still running."""
        return None


def _spawn_with_fake_zygote(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    zygote: _FakeZygote,
    popen_kwargs: list[dict[str, object]] | None = None,
) -> tuple[HostProcess, list[list[str]]]:
    """Drive ``_spawn_runner_proc`` with *zygote* and a stubbed direct Popen.

    :param monkeypatch: The pytest monkeypatch fixture.
    :param tmp_path: Holds the fake runner log file.
    :param zygote: The scripted zygote installed on the host.
    :param popen_kwargs: Optional sink for the keyword arguments of every
        direct ``Popen`` call.
    :returns: The host and the argv of every direct ``Popen`` call.
    """
    host = _make_host_process()
    host._zygote = zygote  # type: ignore[assignment]
    host._zygote_disabled = False
    popen_argvs: list[list[str]] = []
    log_path = tmp_path / "runner.log"

    def _fake_open_log(
        destination: str,
        *,
        root: object = None,
        prefix: str | None = None,
    ) -> tuple[Path, object]:
        del destination, root, prefix
        return log_path, open(log_path, "ab", buffering=0)

    def _fake_popen(argv: list[str], **kwargs: object) -> _FakeSpawnedProc:
        popen_argvs.append(list(argv))
        if popen_kwargs is not None:
            popen_kwargs.append(kwargs)
        return _FakeSpawnedProc()

    monkeypatch.setattr("omnigent.host.connect.open_process_log_file", _fake_open_log)
    monkeypatch.setattr("omnigent.host.connect.subprocess.Popen", _fake_popen)
    host._spawn_runner_proc({}, "slug", tmp_path)
    return host, popen_argvs


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX sessions")
def test_direct_runner_spawn_starts_its_own_session(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A directly spawned runner leaves the daemon's terminal session.

    A hangup of that terminal would otherwise reach the runner and its harness
    children mid-turn instead of only the daemon.
    """
    popen_kwargs: list[dict[str, object]] = []
    _spawn_with_fake_zygote(
        monkeypatch, tmp_path, _FakeZygote(fail_at="start", running=False), popen_kwargs
    )

    assert len(popen_kwargs) == 1
    assert popen_kwargs[0]["start_new_session"] is True
    assert popen_kwargs[0]["stdin"] is subprocess.DEVNULL


def test_dead_zygote_is_reaped_and_respawnable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A zygote that died mid-life must not disable forking forever.

    Its forked runners self-terminate via their orphan watchdogs the
    moment it dies, so nothing depends on the dead instance — reap it
    and leave the zygote enabled so the next launch's ``start()``
    respawns a fresh one, instead of losing copy-on-write forking for
    the rest of the daemon's life.
    """
    zygote = _FakeZygote(fail_at="fork", running=False)

    host, popen_argvs = _spawn_with_fake_zygote(monkeypatch, tmp_path, zygote)

    assert host._zygote_disabled is False
    assert zygote.stop_calls == 1
    # This launch still succeeded, via the direct-spawn fallback.
    assert len(popen_argvs) == 1


def test_alive_zygote_with_broken_channel_is_disabled_not_stopped(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An alive zygote with a broken channel is disabled but never stopped.

    Stopping it would orphan the healthy runners already forked from it
    (their parent-death watchdogs would self-terminate live sessions).
    """
    zygote = _FakeZygote(fail_at="fork", running=True)

    host, popen_argvs = _spawn_with_fake_zygote(monkeypatch, tmp_path, zygote)

    assert host._zygote_disabled is True
    assert zygote.stop_calls == 0
    assert len(popen_argvs) == 1


def test_zygote_start_failure_disables_it(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A zygote that cannot start is disabled — retrying every launch is waste."""
    zygote = _FakeZygote(fail_at="start", running=False)

    host, popen_argvs = _spawn_with_fake_zygote(monkeypatch, tmp_path, zygote)

    assert host._zygote_disabled is True
    assert zygote.stop_calls == 0
    assert len(popen_argvs) == 1


async def test_run_prestarts_zygote_before_first_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run() warms the zygote so the first launch skips its cold import.

    The zygote's one-time import of the runner graph (~1-2s) otherwise lands
    inside the first session launch of the daemon's life, extending that
    session's "Starting up…" window.
    """
    host = _make_host_process()
    zygote = _FakeZygote(fail_at="none", running=True)
    host._zygote = zygote  # type: ignore[assignment]
    host._zygote_disabled = False

    async def _fake_connect(self_: HostProcess) -> None:
        # Hold the "connection" open until the prestart thread has run, then
        # shut the daemon down.
        for _ in range(500):
            if zygote.start_calls:
                break
            await asyncio.sleep(0.01)
        raise KeyboardInterrupt

    monkeypatch.setattr(HostProcess, "_connect_and_serve", _fake_connect)
    # Keep run()'s shutdown sweep from reaping unrelated pytest children.
    monkeypatch.setattr(HostProcess, "_reap_orphans_once", lambda self_, _child_pids=None: 0)

    await host.run()

    assert zygote.start_calls == 1
    # run()'s finally still reaps the prewarmed zygote on shutdown.
    assert zygote.stop_calls == 1


def test_startup_begins_the_zygote_before_the_host_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Startup begins the zygote ahead of its network waits; the host adopts and stops it."""
    from omnigent.host import connect as host_connect
    from omnigent.runner._zygote import ZYGOTE_ENABLED_ENV_VAR

    started = threading.Event()
    zygotes: list[_FakeZygote] = []
    started_before_credentials: list[bool] = []

    class _StartingZygote(_FakeZygote):
        unreaped_pid = None

        def start(self) -> None:
            super().start()
            started.set()

    def _build_zygote() -> _FakeZygote:
        zygotes.append(_StartingZygote(fail_at="none", running=True))
        return zygotes[-1]

    def _begin_github_setup(*_args: object) -> Callable[[], None]:
        started_before_credentials.append(started.wait(timeout=10))
        return lambda: None

    monkeypatch.setattr(host_connect, "ZygoteManager", _build_zygote)
    monkeypatch.setattr(
        "omnigent.git_credential_github.begin_host_github_setup", _begin_github_setup
    )
    # Disabled: nothing is started and the host builds none of its own.
    assert host_connect._prestart_runner_zygote() is None
    assert zygotes == []

    # The zygote is POSIX-only; pin the platform so the handoff runs everywhere.
    monkeypatch.setattr(host_connect, "IS_POSIX", True)
    monkeypatch.setenv(ZYGOTE_ENABLED_ENV_VAR, "1")
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))
    run_host_process(
        server_url="https://omnigent.example.com",
        config_path=tmp_path / "config.yaml",
    )

    assert started_before_credentials == [True]
    assert len(zygotes) == 1
    assert zygotes[0].start_calls >= 1
    assert zygotes[0].stop_calls == 1


class _CollectingWs:
    """Duck-typed tunnel connection capturing every frame sent on it."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, data: str) -> None:
        """Record one outbound frame."""
        self.sent.append(data)


async def _drain_frame_tasks(host: HostProcess) -> None:
    """Await every in-flight frame task (handler failures are contained)."""
    await asyncio.gather(*list(host._frame_tasks))


@contextlib.contextmanager
def _captured_host_debug_rows() -> Iterator[list[dict[str, object]]]:
    """Capture serialized host debug rows through the real async handler."""
    rows: list[dict[str, object]] = []
    logger = logging.getLogger("omnigent.host.connect")
    previous_level = logger.level
    sink = debug_logging.DebugLogHandler("host", lambda batch: rows.extend(batch))
    sink.setLevel(logging.ERROR)
    logger.setLevel(logging.ERROR)
    logger.addHandler(sink)
    try:
        yield rows
    finally:
        logger.removeHandler(sink)
        sink.close()
        logger.setLevel(previous_level)


async def test_frame_handler_failure_serializes_decoded_attribution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure rows retain only IDs present in each decoded host frame."""
    host = _make_host_process()
    ws = _CollectingWs()

    async def _fail(_ws: object, frame: object) -> None:
        # Keep the tasks concurrent so ContextVar scopes cannot bleed across
        # sessions while one detached handler is waiting.
        await asyncio.sleep(0.001)
        raise RuntimeError(type(frame).__name__)

    monkeypatch.setattr(host, "_dispatch_host_frame", _fail)
    frames = [
        HostSkillsFrame(
            request_id="req_a",
            harness="claude-native",
            path="/unused",
            session_id="session-a",
        ),
        HostSkillsFrame(
            request_id="req_b",
            harness="claude-native",
            path="/unused",
            session_id="session-b",
        ),
        HostStopRunnerFrame(request_id="req_runner", runner_id="runner-a"),
        HostModelOptionsFrame(request_id="req_identity_poor", harness="claude-native"),
    ]

    with _captured_host_debug_rows() as rows:
        for frame in frames:
            host._start_frame_task(ws, encode_host_frame(frame))  # type: ignore[arg-type]
        await _drain_frame_tasks(host)

    assert ws.sent == []
    by_request = {
        row["attributes"]["request_id"]: row
        for row in rows
        if isinstance(row.get("attributes"), dict)
    }
    assert set(by_request) == {"req_a", "req_b", "req_runner", "req_identity_poor"}

    for request_id, session_id in (("req_a", "session-a"), ("req_b", "session-b")):
        row = by_request[request_id]
        attrs = row["attributes"]
        assert row["event_name"] == "host_frame_handler_failed"
        assert row["session_id"] == session_id
        assert attrs["host_id"] == "host_test_connect"
        assert attrs["frame_kind"] == "host.skills"
        assert attrs["error_type"] == "RuntimeError"
        assert int(attrs["elapsed_ms"]) >= 0
        assert "runner_id" not in attrs

    runner_row = by_request["req_runner"]
    assert runner_row["session_id"] is None
    assert runner_row["attributes"]["runner_id"] == "runner-a"
    assert runner_row["attributes"]["frame_kind"] == "host.stop_runner"

    identity_poor_row = by_request["req_identity_poor"]
    assert identity_poor_row["session_id"] is None
    assert identity_poor_row["attributes"]["host_id"] == "host_test_connect"
    assert identity_poor_row["attributes"]["frame_kind"] == "host.model_options"
    assert "runner_id" not in identity_poor_row["attributes"]


async def test_frame_handler_failure_metadata_is_best_effort_for_malformed_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A malformed frame cannot prevent a safe structured failure row."""
    host = _make_host_process()

    async def _fail(_ws: object, _raw: str) -> None:
        raise RuntimeError("synthetic malformed-frame failure")

    monkeypatch.setattr(host, "_handle_raw_message", _fail)
    with _captured_host_debug_rows() as rows:
        await host._run_frame_handler(None, "{not-json")  # type: ignore[arg-type]

    assert len(rows) == 1
    row = rows[0]
    attrs = row["attributes"]
    assert row["event_name"] == "host_frame_handler_failed"
    assert row["session_id"] is None
    assert attrs["host_id"] == "host_test_connect"
    assert attrs["error_type"] == "RuntimeError"
    assert isinstance(attrs["elapsed_ms"], str)
    assert "frame_kind" not in attrs
    assert "request_id" not in attrs
    assert "runner_id" not in attrs


async def test_slow_frame_does_not_head_of_line_block(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A slow handler must not delay the frames queued behind it.

    The receive loop used to await each frame inline, so a create's own
    background ``host.model_options`` CLI exec (measured 650-794ms) parked
    the launch frame sent ~20ms later behind it on every session create —
    0.3-1.3s of added "Starting up…" latency. Frames now run on their own
    tasks: a stat arriving behind a parked handler completes immediately.
    """
    host = _make_host_process()
    ws = _CollectingWs()
    slow_started = asyncio.Event()
    release_slow = asyncio.Event()

    async def _parked_model_options(
        self_: HostProcess, frame: HostModelOptionsFrame
    ) -> HostModelOptionsResultFrame:
        slow_started.set()
        await release_slow.wait()
        return HostModelOptionsResultFrame(request_id=frame.request_id, status="ok")

    monkeypatch.setattr(HostProcess, "_handle_model_options", _parked_model_options)

    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(HostModelOptionsFrame(request_id="req_slow", harness="claude-native")),
    )
    await slow_started.wait()
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(HostStatFrame(request_id="req_stat", path=str(tmp_path))),
    )

    # The stat result lands while the model-options handler is still parked.
    for _ in range(500):
        if ws.sent:
            break
        await asyncio.sleep(0.01)
    assert ws.sent, "stat frame never answered while a slow frame was in flight"
    assert '"req_stat"' in ws.sent[0]

    release_slow.set()
    await _drain_frame_tasks(host)
    assert any('"req_slow"' in frame for frame in ws.sent)


@pytest.mark.parametrize("stage", ["queued", "preflight", "spawn"])
async def test_runner_status_waits_for_pending_launch(
    stage: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pending launches must not look absent, including while queued."""
    host = _make_host_process()
    ws = _CollectingWs()
    loop = asyncio.get_running_loop()
    launch_started = asyncio.Event()
    status_started = asyncio.Event()
    release_launch = threading.Event()
    proc = Mock(spec=subprocess.Popen, pid=1234)
    proc.poll.return_value = None

    def _pause() -> None:
        loop.call_soon_threadsafe(launch_started.set)
        assert release_launch.wait(5.0), "test did not release launch"

    def _preflight(_harness: str) -> bool:
        if stage == "preflight":
            _pause()
        return True

    def _spawn(*_args: object) -> tuple[subprocess.Popen[bytes], Path]:
        if stage == "spawn":
            _pause()
        return proc, tmp_path / "runner.log"

    real_status = host._handle_runner_status

    async def _status(frame: HostRunnerStatusFrame) -> HostRunnerStatusResultFrame:
        status_started.set()
        return await real_status(frame)

    monkeypatch.setattr("omnigent.host.connect.harness_is_configured", _preflight)
    monkeypatch.setattr(host, "_current_auth_token", lambda **_kwargs: None)
    monkeypatch.setattr(host, "_spawn_runner_proc", _spawn)
    monkeypatch.setattr(host, "_watch_runner", AsyncMock())
    monkeypatch.setattr(host, "_handle_runner_status", _status)
    frame = HostLaunchRunnerFrame(
        request_id="launch",
        binding_token="pending-token",
        workspace=str(tmp_path),
        harness="claude-native",
    )
    runner_id = token_bound_runner_id(frame.binding_token)
    if stage == "queued":
        await host._runner_lifecycle_lock.acquire()
    launch = asyncio.create_task(host._dispatch_host_frame(ws, frame))  # type: ignore[arg-type]
    queries: list[asyncio.Task[None]] = []
    try:
        if stage != "queued":
            await asyncio.wait_for(launch_started.wait(), 5.0)
        query = asyncio.create_task(
            host._dispatch_host_frame(  # type: ignore[arg-type]
                ws, HostRunnerStatusFrame(request_id="status", runner_id=runner_id)
            )
        )
        queries.append(query)
        await asyncio.wait_for(status_started.wait(), 5.0)
        assert not query.done(), f"pending launch reported a premature status: {ws.sent}"

        unrelated = await asyncio.wait_for(
            real_status(HostRunnerStatusFrame(request_id="unrelated", runner_id="runner_absent")),
            1.0,
        )
        assert unrelated.status == "unknown"

        query.cancel()
        with pytest.raises(asyncio.CancelledError):
            await query
        status_started.clear()
        second = asyncio.create_task(
            host._dispatch_host_frame(  # type: ignore[arg-type]
                ws, HostRunnerStatusFrame(request_id="second", runner_id=runner_id)
            )
        )
        queries.append(second)
        await asyncio.wait_for(status_started.wait(), 5.0)
        assert not second.done(), "cancelling one query must not settle the pending launch"
    finally:
        release_launch.set()
        if stage == "queued":
            host._runner_lifecycle_lock.release()
        await asyncio.wait_for(asyncio.gather(launch, *queries, return_exceptions=True), 5.0)
        await asyncio.gather(*host._watcher_tasks)

    results = [decode_host_frame(raw) for raw in ws.sent]
    statuses = [result for result in results if isinstance(result, HostRunnerStatusResultFrame)]
    assert [(result.request_id, result.status) for result in statuses] == [("second", "alive")]
    assert host._runners[runner_id].proc is proc


@pytest.mark.parametrize("outcome", ["refused", "error"])
async def test_runner_status_settles_after_unsuccessful_launch(
    outcome: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusal and handler failure must release status waiters."""
    host = _make_host_process()
    ws = _CollectingWs()
    entered = asyncio.Event()
    release = asyncio.Event()
    status_started = asyncio.Event()
    frame = HostLaunchRunnerFrame(
        request_id="launch", binding_token="failed-token", workspace="/w"
    )

    async def _launch(frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        entered.set()
        await release.wait()
        if outcome == "error":
            raise RuntimeError("launch handler failed")
        return HostLaunchRunnerResultFrame(request_id=frame.request_id, status="failed")

    async def _query() -> HostRunnerStatusResultFrame:
        status_started.set()
        return await host._handle_runner_status(
            HostRunnerStatusFrame(
                request_id="status",
                runner_id=token_bound_runner_id(frame.binding_token),
            )
        )

    monkeypatch.setattr(host, "_handle_launch", _launch)
    launch = asyncio.create_task(host._dispatch_host_frame(ws, frame))  # type: ignore[arg-type]
    query: asyncio.Task[HostRunnerStatusResultFrame] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 5.0)
        query = asyncio.create_task(_query())
        await asyncio.wait_for(status_started.wait(), 5.0)
        assert not query.done()
        release.set()
        result = await asyncio.wait_for(query, 5.0)
        assert result.status == "unknown"
        assert not host._pending_runner_launches
    finally:
        release.set()
        await asyncio.gather(launch, return_exceptions=True)
        if query is not None:
            query.cancel()
            await asyncio.gather(query, return_exceptions=True)


async def test_launch_handler_failure_still_answers_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected fault owes the server a result before it propagates.

    Silence is not read as a failure: the server waits out its launch-result
    timeout, treats that as a slow host, and only fails the turn after the
    runner-connect wait as a generically unavailable runner, with the real
    reason left behind in the host log.
    """
    host = _make_host_process()
    ws = _CollectingWs()
    frame = HostLaunchRunnerFrame(
        request_id="req_handler_failed",
        binding_token="token_handler_failed",
        workspace="/w",
        session_id="session_handler_failed",
    )

    async def _raise(_frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        raise RuntimeError("unsearchable CLI fallback directory")

    monkeypatch.setattr(host, "_handle_launch", _raise)

    # Propagating is intended: the frame task logs the traceback, which is the
    # only diagnostic an unexpected fault leaves.
    with pytest.raises(RuntimeError, match="unsearchable CLI fallback directory"):
        await host._dispatch_host_frame(ws, frame)  # type: ignore[arg-type]

    results = [decode_host_frame(raw) for raw in ws.sent]
    launch_results = [
        result for result in results if isinstance(result, HostLaunchRunnerResultFrame)
    ]
    assert len(launch_results) == 1, f"expected exactly one launch result, sent: {ws.sent}"
    assert launch_results[0].request_id == frame.request_id
    assert launch_results[0].status == "failed"
    assert launch_results[0].error_code == LAUNCH_HANDLER_FAILED_ERROR_CODE
    assert "unsearchable CLI fallback directory" in (launch_results[0].error or "")
    # Status queries park on this future, so it has to settle on the raising
    # path too or they wait for a launch that already failed.
    assert all(
        pending.done() for futures in host._pending_runner_launches.values() for pending in futures
    )


async def test_launch_handler_failure_is_attributed_to_the_host(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A code with no mapping of its own must not unattribute a host fault."""
    host = _make_host_process()
    ws = _CollectingWs()
    frame = HostLaunchRunnerFrame(
        request_id="req_attribution",
        binding_token="token_attribution",
        workspace="/w",
        session_id="session_attribution",
    )

    async def _raise(_frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        raise RuntimeError("boom")

    monkeypatch.setattr(host, "_handle_launch", _raise)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        with pytest.raises(RuntimeError):
            await host._dispatch_host_frame(ws, frame)  # type: ignore[arg-type]

    failure = next(
        record
        for record in caplog.records
        if getattr(record, "event_name", None) == "runner_launch_failed"
    )
    assert failure.attributes["error_code"] == LAUNCH_HANDLER_FAILED_ERROR_CODE
    assert failure.attributes["error_category"] == "host"
    assert failure.attributes["error_phase"] == "runner_launch"
    assert failure.attributes["error_impact"] == "blocking"


async def test_launch_handler_fault_after_spawn_leaves_the_launch_unanswered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fault after the spawn must not tell the server no runner is coming.

    Servers may terminate the launch or revoke its binding on a failed result,
    so answering "failed" here could fail a turn whose runner still connects.
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()
    ws = _CollectingWs()
    frame = HostLaunchRunnerFrame(
        request_id="req_fault_after_spawn",
        binding_token="token_fault_after_spawn",
        workspace=str(workspace),
        session_id="session_fault_after_spawn",
    )
    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return original_popen(
            ["sleep", "10"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def _raise_after_spawn(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("fault after the runner was spawned")

    # Raised once the runner is registered, i.e. a live runner may connect.
    monkeypatch.setattr(host, "_watch_runner_connect", _raise_after_spawn)

    try:
        with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
            with pytest.raises(RuntimeError, match="fault after the runner was spawned"):
                await host._dispatch_host_frame(ws, frame)  # type: ignore[arg-type]

        assert token_bound_runner_id(frame.binding_token) in host._runners, (
            "the test must fault after the runner was spawned"
        )
        launch_results = [
            result
            for result in (decode_host_frame(raw) for raw in ws.sent)
            if isinstance(result, HostLaunchRunnerResultFrame)
        ]
        assert launch_results == [], (
            f"a post-spawn fault must not be answered as a failed launch, sent: {ws.sent}"
        )
        assert not host._spawned_launch_requests
        assert all(
            pending.done()
            for futures in host._pending_runner_launches.values()
            for pending in futures
        )
    finally:
        _cleanup_host(host)


async def test_initial_runner_poll_failure_does_not_refuse_a_spawned_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    proc = Mock(poll=Mock(side_effect=OSError("poll unavailable")))
    monkeypatch.setattr(host, "_spawn_runner_proc", lambda *_: (proc, tmp_path / "runner.log"))
    frame = HostLaunchRunnerFrame(
        request_id="req_poll_error",
        binding_token="token_poll_error",
        workspace=str(tmp_path),
    )
    ws = _CollectingWs()
    with pytest.raises(OSError, match="poll unavailable"):
        await host._dispatch_host_frame(ws, frame)  # type: ignore[arg-type]
    assert not ws.sent, "a spawned runner must not receive a failed-launch response"
    assert not host._spawned_launch_requests


async def test_launch_handler_fault_survives_a_lost_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tunnel that drops the answer must not also drop the fault's traceback."""
    host = _make_host_process()
    frame = HostLaunchRunnerFrame(
        request_id="req_lost_answer",
        binding_token="token_lost_answer",
        workspace="/w",
        session_id="session_lost_answer",
    )

    class _ClosedWs:
        async def send(self, data: str) -> None:
            raise ConnectionClosedError(None, None)

    async def _raise(_frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        raise RuntimeError("the real launch fault") from PermissionError("denied")

    monkeypatch.setattr(host, "_handle_launch", _raise)

    # ConnectionClosed would be logged only at debug level as a dropped frame;
    # the launch fault has to reach the frame task's traceback logging instead.
    with pytest.raises(RuntimeError, match="the real launch fault") as raised:
        await host._dispatch_host_frame(_ClosedWs(), frame)  # type: ignore[arg-type]
    # The underlying cause is often the actual diagnostic; it must survive.
    assert isinstance(raised.value.__cause__, PermissionError)


async def test_stop_frame_never_overtakes_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Runner lifecycle frames keep their arrival order under concurrency.

    A session DELETE racing a slow create sends a stop while the launch is
    mid-flight; if the stop ran first it would no-op on an unknown runner
    and leave the launched runner orphaned. The lifecycle lock serializes
    launch/stop in arrival order while other frames stay concurrent.
    """
    host = _make_host_process()
    ws = _CollectingWs()
    order: list[str] = []
    release_launch = asyncio.Event()

    async def _parked_launch(
        self_: HostProcess, frame: HostLaunchRunnerFrame
    ) -> HostLaunchRunnerResultFrame:
        order.append("launch:start")
        await release_launch.wait()
        order.append("launch:end")
        return HostLaunchRunnerResultFrame(
            request_id=frame.request_id, status="launched", runner_id="runner_x"
        )

    def _recording_claim(self_: HostProcess, frame: HostStopRunnerFrame) -> None:
        order.append("stop")

    monkeypatch.setattr(HostProcess, "_handle_launch", _parked_launch)
    monkeypatch.setattr(HostProcess, "_claim_runner_for_stop", _recording_claim)

    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(
            HostLaunchRunnerFrame(request_id="rq1", binding_token="tok", workspace="/w")
        ),
    )
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(HostStopRunnerFrame(request_id="rq2", runner_id="runner_x")),
    )
    await asyncio.sleep(0.05)
    # The stop is parked behind the lifecycle lock, not run concurrently.
    assert order == ["launch:start"]

    release_launch.set()
    await _drain_frame_tasks(host)
    assert order == ["launch:start", "launch:end", "stop"]


async def test_slow_runner_exit_does_not_hold_back_later_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stop waiting on its runner's exit must not queue launches behind it.

    Deleting a batch of sessions and then creating a new batch would
    otherwise leave each launch waiting for every earlier runner's exit
    grace, past the server's launch timeout. The stop still reports
    ``stopped`` only after its runner has exited.
    """
    host = _make_host_process()
    host._maintenance_janitor = SimpleNamespace(trigger=lambda _reason: None)  # type: ignore[assignment]
    ws = _CollectingWs()
    exit_started = threading.Event()
    release_exit = threading.Event()
    launched = asyncio.Event()

    def _slow_exit(_proc: object) -> None:
        exit_started.set()
        release_exit.wait(5.0)

    async def _instant_launch(
        self_: HostProcess, frame: HostLaunchRunnerFrame
    ) -> HostLaunchRunnerResultFrame:
        launched.set()
        return HostLaunchRunnerResultFrame(
            request_id=frame.request_id, status="launched", runner_id="runner_new"
        )

    monkeypatch.setattr(host, "_stop_runner_proc", _slow_exit)
    monkeypatch.setattr(HostProcess, "_handle_launch", _instant_launch)
    host._runners["runner_old"] = _RunnerHandle(
        proc=SimpleNamespace(),  # type: ignore[arg-type] — only the patched exit sees it
        log_path=tmp_path / "runner-old.log",
    )

    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(HostStopRunnerFrame(request_id="rq_stop", runner_id="runner_old")),
    )
    assert await asyncio.to_thread(exit_started.wait, 5.0)
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(
            HostLaunchRunnerFrame(request_id="rq_launch", binding_token="tok", workspace="/w")
        ),
    )
    try:
        await asyncio.wait_for(launched.wait(), timeout=2.0)
        assert "runner_old" not in host._runners
        assert [decode_host_frame(sent).request_id for sent in ws.sent] == ["rq_launch"]
    finally:
        release_exit.set()
    await _drain_frame_tasks(host)

    stop_result = decode_host_frame(ws.sent[-1])
    assert isinstance(stop_result, HostStopRunnerResultFrame)
    assert (stop_result.request_id, stop_result.status) == ("rq_stop", "stopped")


@pytest.mark.parametrize("operation", ["stat", "create_dir"])
@pytest.mark.parametrize("disconnect", [False, True])
async def test_filesystem_frame_keeps_host_control_responsive(
    operation: str,
    disconnect: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stalled filesystem request must not hold heartbeats or runner probes."""
    from omnigent.runner.transports.ws_tunnel.frames import (
        PingFrame,
        PongFrame,
        decode_frame,
        encode_frame,
    )

    class _QueuedTunnel(_CollectingWs):
        def __init__(self) -> None:
            super().__init__()
            self.incoming: asyncio.Queue[str] = asyncio.Queue()
            self.outgoing: asyncio.Queue[str] = asyncio.Queue()

        async def recv(self) -> str:
            return await self.incoming.get()

        async def send(self, data: str) -> None:
            await super().send(data)
            self.outgoing.put_nowait(data)

    host = _make_host_process()
    host._capabilities_initialized = True
    host._configured_harnesses = {}
    host._gateway_inference = {}
    ws = _QueuedTunnel()
    target = tmp_path / "project"
    request: HostStatFrame | HostCreateDirFrame
    expected: HostStatResultFrame | HostCreateDirResultFrame
    if operation == "stat":
        target.mkdir()
        request = HostStatFrame(request_id="filesystem", path=str(target))
        expected = HostStatResultFrame(
            request_id="filesystem",
            status="ok",
            exists=True,
            type="directory",
            canonical_path=str(target.resolve()),
        )
    else:
        request = HostCreateDirFrame(request_id="filesystem", path=str(target))
        expected = HostCreateDirResultFrame(request_id="filesystem", status="ok", path=str(target))
    handle = getattr(host, f"_handle_{operation}")
    started = asyncio.Event()
    release = threading.Event()
    finished = threading.Event()
    loop = asyncio.get_running_loop()

    def blocked_filesystem(frame: HostStatFrame | HostCreateDirFrame) -> object:
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=5), "filesystem request blocked the host event loop"
            return handle(frame)
        finally:
            finished.set()

    monkeypatch.setattr(host, f"_handle_{operation}", blocked_filesystem)
    serving = asyncio.create_task(host._serve_frames(ws))  # type: ignore[arg-type]
    replacement = _CollectingWs()
    try:
        hello = await asyncio.wait_for(ws.outgoing.get(), timeout=5)
        assert isinstance(decode_host_frame(hello), HostHelloFrame)
        ws.incoming.put_nowait(encode_host_frame(request))
        await asyncio.wait_for(started.wait(), timeout=5)
        ws.incoming.put_nowait(encode_frame(PingFrame(ts=123)))
        ws.incoming.put_nowait(encode_host_frame(HostRunnerStatusFrame("status", "runner_absent")))
        pong = await asyncio.wait_for(ws.outgoing.get(), timeout=5)
        status = await asyncio.wait_for(ws.outgoing.get(), timeout=5)
        assert not finished.is_set(), "control replies must arrive while filesystem I/O waits"
        assert decode_frame(pong) == PongFrame(ts=123)
        assert decode_host_frame(status) == HostRunnerStatusResultFrame("status", "unknown")
        if disconnect:
            await _cancel(serving)
            await host._quiesce_frame_tasks()
            host._ws = replacement  # type: ignore[assignment]
    finally:
        release.set()
        await _drain_frame_tasks(host)
        await _cancel(serving)
        assert await asyncio.to_thread(finished.wait, 5), "filesystem worker did not finish"
    if disconnect:
        assert len(ws.sent) == 3
        assert replacement.sent == []
    else:
        assert decode_host_frame(ws.sent[-1]) == expected
    assert target.is_dir()


@pytest.mark.posix_only
async def test_stop_releases_lifecycle_lock_while_forkserver_control_is_busy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A forked runner's stop completes and an unrelated queued launch proceeds."""
    host = _make_host_process()
    ws = _CollectingWs()
    manager = ZygoteManager()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    proc = ZygoteRunnerProc(child.pid, manager)
    host._runners["runner_old"] = _RunnerHandle(proc=proc, log_path=tmp_path / "runner.log")
    launched = asyncio.Event()

    async def _record_launch(frame: HostLaunchRunnerFrame) -> HostLaunchRunnerResultFrame:
        launched.set()
        return HostLaunchRunnerResultFrame(
            request_id=frame.request_id, status="launched", runner_id="runner_new"
        )

    monkeypatch.setattr(host, "_handle_launch", _record_launch)
    try:
        with manager._lock:
            for frame in (
                HostStopRunnerFrame(request_id="stop", runner_id="runner_old"),
                HostLaunchRunnerFrame(request_id="launch", binding_token="tok", workspace="/w"),
            ):
                host._start_frame_task(ws, encode_host_frame(frame))  # type: ignore[arg-type]
            await asyncio.wait_for(launched.wait(), timeout=2)
            await _drain_frame_tasks(host)
            assert child.poll() is not None
            assert "runner_old" not in host._runners
            replies = [decode_host_frame(raw) for raw in ws.sent]
            # Launches don't wait for a stopped runner's exit, so the replies
            # may arrive in either order.
            assert sorted((reply.request_id, reply.status) for reply in replies) == [
                ("launch", "launched"),
                ("stop", "stopped"),
            ]
    finally:
        await _drain_frame_tasks(host)
        child.kill()
        child.wait(timeout=5)


@pytest.mark.parametrize("operation", ["stat", "create_dir"])
async def test_frame_handler_failure_is_contained(
    operation: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A crashing handler is logged; the tunnel and later frames survive.

    Pre-concurrency, a handler exception propagated out of the receive loop
    and tore the tunnel down (a reconnect for one bad request).
    """
    host = _make_host_process()
    ws = _CollectingWs()

    def _boom(self_: HostProcess, frame: HostStatFrame | HostCreateDirFrame) -> None:
        raise RuntimeError("scripted filesystem failure")

    monkeypatch.setattr(HostProcess, f"_handle_{operation}", _boom)
    frame = (
        HostStatFrame(request_id="req_boom", path=str(tmp_path))
        if operation == "stat"
        else HostCreateDirFrame(request_id="req_boom", path=str(tmp_path / "project"))
    )
    with caplog.at_level(logging.ERROR, logger="omnigent.host.connect"):
        host._start_frame_task(
            ws,  # type: ignore[arg-type] — duck-typed ws
            encode_host_frame(frame),
        )
        await _drain_frame_tasks(host)

    assert ws.sent == []
    assert any("host frame handler failed" in record.message for record in caplog.records)

    # A later frame on the same connection is still handled.
    host._start_frame_task(
        ws,  # type: ignore[arg-type] — duck-typed ws
        encode_host_frame(HostListDirFrame(request_id="req_ls", path=str(tmp_path))),
    )
    await _drain_frame_tasks(host)
    assert ws.sent and '"req_ls"' in ws.sent[0]


def test_direct_spawn_keeps_the_workspace_off_sys_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The runner is spawned with ``-P`` so its workspace cannot shadow omnigent.

    The runner's cwd is the session workspace, and ``python -m`` would otherwise
    prepend it to ``sys.path``, so a session opened *in an omnigent checkout*
    imports that checkout instead of the installed package, and a long-lived
    daemon plus a mid-flight ``git pull`` then skews the two.
    """
    zygote = _FakeZygote(fail_at="start", running=False)

    _host, popen_argvs = _spawn_with_fake_zygote(monkeypatch, tmp_path, zygote)

    assert popen_argvs[0][1:] == ["-P", "-m", "omnigent.runner._entry"]


async def test_on_resume_from_suspend_aborts_live_tunnel() -> None:
    """A detected wake aborts the live tunnel and flags a prompt reconnect.

    ``_on_resume_from_suspend`` runs synchronously on the event loop; with a
    live ``self._ws`` it must abort the transport — so ``_serve_frames``'
    blocked ``recv`` raises at once instead of waiting out the ~90s keepalive —
    and set the woke flag that ``run`` reads to skip the reconnect backoff.

    :returns: None.
    """
    host = _make_host_process()

    class _Transport:
        """asyncio-transport stub that records an ``abort()``."""

        def __init__(self) -> None:
            self.aborted = False

        def abort(self) -> None:
            """Record the forced close.

            :returns: None.
            """
            self.aborted = True

    transport = _Transport()
    host._ws = SimpleNamespace(transport=transport)  # type: ignore[assignment]

    host._on_resume_from_suspend(3600.0)

    assert transport.aborted is True
    assert host._woke_from_suspend is True


async def test_on_resume_from_suspend_noop_without_live_tunnel() -> None:
    """With no live tunnel the resume hook does nothing and sets no flag.

    A wake during a reconnect backoff has no socket to abort; the flag must
    stay clear so an unrelated later drop is not spuriously reclassified as a
    prompt reconnect.

    :returns: None.
    """
    host = _make_host_process()
    assert host._ws is None

    host._on_resume_from_suspend(3600.0)

    assert host._woke_from_suspend is False


async def test_run_reconnects_promptly_after_suspend(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """After a wake, run() aborts the dead tunnel and reconnects at once.

    Drives the real reconnect loop against a *loopback* server, where an
    abrupt drop is NOT auto-classified as a benign ingress recycle — so a
    prompt reconnect here is attributable to the suspend-resume path, not the
    recycle heuristic. A fake watcher fires a resume once the tunnel is live;
    the real ``_on_resume_from_suspend`` aborts it, and the loop must reconnect
    (not hang or exit) and attribute the drop to the resume.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param caplog: Log capture fixture.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)

    class _BlockingTunnel:
        """Accepted tunnel whose ``recv()`` blocks until the transport aborts."""

        def __init__(self) -> None:
            self._dead = asyncio.Event()
            self.transport = SimpleNamespace(abort=self._dead.set)

        async def send(self, data: str | bytes) -> None:
            """Accept the ``host.hello`` frame silently.

            :param data: Encoded frame payload (ignored).
            :returns: None.
            """
            del data

        async def recv(self) -> str:
            """Block until aborted, then fail like a dropped connection.

            :returns: Never returns a frame.
            :raises ConnectionClosedError: Once the transport is aborted.
            """
            await self._dead.wait()
            raise ConnectionClosedError(None, None)

    class _BlockingConnect:
        """Async-CM for a successful upgrade to a blocking tunnel."""

        def __init__(self, tunnel: _BlockingTunnel) -> None:
            self._tunnel = tunnel

        async def __aenter__(self) -> _BlockingTunnel:
            """Complete the handshake with the blocking tunnel.

            :returns: The blocking tunnel.
            """
            return self._tunnel

        async def __aexit__(self, *exc_info: object) -> bool:
            """No-op async-CM exit.

            :param exc_info: Standard ``__aexit__`` triple (unused).
            :returns: ``False`` so the disconnect propagates.
            """
            del exc_info
            return False

    tunnel = _BlockingTunnel()
    connect_calls = {"n": 0}

    def _connect(url: str, **kwargs: object) -> object:
        """Serve one live tunnel, then stop the loop.

        :param url: Tunnel URL (ignored).
        :param kwargs: Connect kwargs (ignored).
        :returns: A blocking-tunnel CM on the first call; a CM that cancels
            the loop thereafter.
        """
        del url, kwargs
        connect_calls["n"] += 1
        if connect_calls["n"] == 1:
            return _BlockingConnect(tunnel)
        return _HandshakeFailingConnect(asyncio.CancelledError())

    host = _make_host_process()  # loopback server_url (http://localhost:8000)

    async def _fake_watch(on_resume: object, **_kwargs: object) -> None:
        """Simulate a wake once the first tunnel is live, then idle.

        :param on_resume: The host's real resume hook.
        :param _kwargs: Ignored watcher tuning args.
        :returns: None.
        """
        # Wait until _serve_frames has set self._ws so there is a live socket
        # to abort (otherwise the resume hook would be a no-op).
        while host._ws is None:
            await asyncio.sleep(0)
        on_resume(3600.0)  # type: ignore[operator]
        await asyncio.Event().wait()

    import websockets.asyncio.client as ws_client

    import omnigent.runner._entry as entry_mod

    monkeypatch.setattr(entry_mod, "_make_auth_token_factory", lambda *, server_url=None: None)
    monkeypatch.setattr(ws_client, "connect", _connect)
    monkeypatch.setattr("omnigent.host.connect.watch_for_resume", _fake_watch)

    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await host.run()

    # Two connects: the initial live tunnel + the prompt reconnect after wake.
    assert connect_calls["n"] == 2
    # The disconnect was attributed to the resume, and the flag was consumed.
    assert any("resumed from suspend" in r.message for r in caplog.records)
    assert host._woke_from_suspend is False


def test_post_connect_auth_rejections_stay_retryable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A 401/403 AFTER the host has connected stays retryable, however long it lasts.

    The first refusal prints a one-time network notice. The reconnect loop paces the
    rest on the auth backoff and says a new sign-in is needed, so the host reconnects
    on its own once the server accepts it instead of exiting.
    """
    host = _make_host_process()
    host._ever_connected = True

    assert host._classify_http_status(403) is None
    assert "network dropped" in capsys.readouterr().err
    for _ in range(200):
        assert host._classify_http_status(403) is None
    assert capsys.readouterr().err == ""
    assert host._auth_retry_streak == 201


async def test_connected_host_backoff_grows_through_rate_limits_until_it_connects(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Refused upgrades after the first wait the auth backoff; only a connection resets it.

    Rate-limited upgrades and network failures in between keep the streak, so the
    waits keep growing through the mix. Each backed-off refusal says a new sign-in is
    needed, and a connection starts the streak over.
    """
    from omnigent.host import connect as connect_module

    monkeypatch.setattr("omnigent.host.connect._RECONNECT_BASE_S", 0.0)
    monkeypatch.setattr("omnigent.host.connect._RATE_LIMIT_BACKOFF_BASE_S", 0.001)
    # The real policy, on a millisecond base so the test doesn't wait out its seconds.
    monkeypatch.setenv(TUNNEL_AUTH_RETRY_BASE_ENV_VAR, "0.001")
    real_wait = connect_module.tunnel_auth_retry_delay_s
    waits: list[tuple[int, float | None]] = []

    def _auth_wait(refusals: int) -> float | None:
        waits.append((refusals, real_wait(refusals)))
        return waits[-1][1]

    monkeypatch.setattr(connect_module, "tunnel_auth_retry_delay_s", _auth_wait)
    refused, limited = _invalid_status(401), _invalid_status(429)
    script: list[BaseException | int | None] = [
        *[refused, refused, limited, refused, OSError("network unreachable"), refused],
        None,
        refused,
        asyncio.CancelledError(),
    ]
    spy = _ConnectSpy(script)
    _patch_connect(monkeypatch, spy)
    host = _host("https://omnigent.example.com")
    host._ever_connected = True

    # Returns normally: no number of refusals ends a connected host.
    await host.run()

    assert spy.call_count == len(script)
    # The 429 and the network failure kept the count, so the backoff kept growing; the
    # connection reset it.
    assert [refusals for refusals, _ in waits] == [1, 2, 3, 4, 1]
    first, second, third, fourth, after_reconnect = (wait for _, wait in waits)
    assert first is None and after_reconnect is None
    assert second is not None and third is not None and fourth is not None
    assert second < third < fourth
    notices = capsys.readouterr().err
    assert notices.count("Sign-in required") == 3
    assert "omnigent login https://omnigent.example.com" in notices


async def test_launch_harness_probe_runs_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The readiness probe must not run inline on the daemon's event loop.

    It shells out to ``<cli> --version``, so inline a hung CLI would stall the
    keepalive pong the server counts as liveness.
    """
    host = _make_host_process()
    workspace = tmp_path / "project"
    workspace.mkdir()
    loop_thread_id = threading.get_ident()
    probe_thread_ids: list[int] = []

    def _record_thread(harness: str) -> bool:
        probe_thread_ids.append(threading.get_ident())
        return False

    monkeypatch.setattr("omnigent.host.connect.harness_is_configured", _record_thread)

    hint_thread_ids: list[int] = []

    def hint(harness):
        hint_thread_ids.append(threading.get_ident())
        return "run omni setup"

    monkeypatch.setattr("omnigent.host.connect.harness_setup_hint", hint)

    result = await host._handle_launch(
        HostLaunchRunnerFrame(
            request_id="req_probe_thread",
            binding_token="token_abc",
            workspace=str(workspace),
            harness="codex",
        )
    )

    assert result.error_code == HARNESS_NOT_CONFIGURED_ERROR_CODE
    assert hint_thread_ids and loop_thread_id not in hint_thread_ids
    assert probe_thread_ids, "the harness probe should still run"
    assert loop_thread_id not in probe_thread_ids, (
        "harness readiness probe ran on the event loop thread"
    )


async def test_fatal_upgrade_error_surfaces_server_refusal_body() -> None:
    """A refusal that carries a body (what ``_refuse_upgrade`` sends, e.g. the
    server's malformed-host-id 400) is surfaced verbatim — the client passes the
    server's own reason through instead of guessing from the status code.
    """
    host = _make_host_process()
    server_reason = (
        "Invalid host id 'superagent-databricks-host': host ids must be UUIDs. "
        "Set OMNIGENT_HOST_ID to a UUID (or unset it to have one generated) and reconnect."
    )
    err = host._fatal_upgrade_error(_invalid_status(400, server_reason.encode()))
    assert err is not None  # 400 is a permanent refusal, not retried
    assert server_reason in str(err)
    assert "HTTP 400" in str(err)


async def test_fatal_upgrade_error_bodyless_4xx_falls_back_to_generic() -> None:
    """A permanent 4xx with no body (a bare pre-accept close carries none) still
    yields an actionable, generic message rather than an empty one.
    """
    host = _make_host_process()
    err = host._fatal_upgrade_error(_invalid_status(400))
    assert err is not None
    assert "HTTP 400" in str(err)
    assert "the server rejected the host tunnel request" in str(err)


@_FORWARDS_SESSION_ENV
async def test_handle_launch_supersedes_previous_runner_for_same_session(
    tmp_path: Path,
) -> None:
    """A relaunch for a session tears down that session's previous runner.

    The server rotates the binding token on every relaunch, so without
    this the host accumulates one live runner per attempt — each with a
    transcript forwarder tailing the same session (the #5182 leak). A
    server-driven relaunch also starts without the first launch's forwarded
    variables.
    """
    host = _make_host_process()
    maintenance_reasons: list[str] = []
    host._maintenance_janitor = SimpleNamespace(trigger=maintenance_reasons.append)  # type: ignore[assignment]
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen
    spawned_envs: list[dict[str, str]] = []

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        spawned_envs.append(dict(kwargs["env"]))  # type: ignore[call-overload]
        return original_popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with (
        patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen),
        session_env_handoff(
            "conv_super", {"ARCATERM_CAPABILITY": "capability-for-pane-1"}
        ) as handoff_id,
    ):
        first = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_a",
                workspace=str(workspace),
                session_id="conv_super",
                session_env_handoff_id=handoff_id,
            )
        )
        first_handle = host._runners[first.runner_id]
        second = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_b",
                workspace=str(workspace),
                session_id="conv_super",
            )
        )

    assert first.status == "launched" and second.status == "launched"
    # The superseded runner is untracked at once; its termination runs
    # detached, so poll-wait briefly for the process to go down.
    assert first.runner_id not in host._runners
    for _ in range(70):
        if first_handle.proc.poll() is not None:
            break
        await asyncio.sleep(0.1)
    assert first_handle.proc.poll() is not None, (
        "the previous runner for the session must be terminated on relaunch"
    )
    for _ in range(50):
        if maintenance_reasons:
            break
        await asyncio.sleep(0.01)
    assert maintenance_reasons == ["runner_superseded"]
    assert second.runner_id in host._runners
    first_env, replacement_env = spawned_envs
    assert first_env["ARCATERM_CAPABILITY"] == "capability-for-pane-1"
    assert (
        not {"ARCATERM_CAPABILITY", "OMNIGENT_RUNNER_SESSION_ENV_NAMES"} & replacement_env.keys()
    )
    _cleanup_host(host)


async def test_handle_launch_leaves_other_sessions_runners_alone(
    tmp_path: Path,
) -> None:
    """Supersession is scoped to the frame's session: no cross-session kills."""
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return original_popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_fake_popen):
        first = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_a2",
                workspace=str(workspace),
                session_id="conv_one",
            )
        )
        second = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_b2",
                workspace=str(workspace),
                session_id="conv_two",
            )
        )

    assert first.runner_id in host._runners
    assert second.runner_id in host._runners
    assert host._runners[first.runner_id].proc.poll() is None
    _cleanup_host(host)


def _sleeping_popen() -> Callable[..., subprocess.Popen[bytes]]:
    original_popen = subprocess.Popen

    def _fake_popen(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        return original_popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    return _fake_popen


async def test_handle_launch_keeps_a_runner_the_server_did_not_name(
    tmp_path: Path,
) -> None:
    """A relaunch after /clear leaves the moved runner alone.

    /clear hands the session's runner to its successor and unbinds the old
    session, so its relaunch names no superseded runner; stopping by session
    id would kill the successor's runner and every sub-agent running on it.
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_sleeping_popen()):
        moved = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_moved",
                workspace=str(workspace),
                session_id="conv_cleared",
                superseded_runner_ids=(),
            )
        )
        relaunch = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_relaunch",
                workspace=str(workspace),
                session_id="conv_cleared",
                superseded_runner_ids=(),
            )
        )

    assert moved.status == "launched" and relaunch.status == "launched"
    assert moved.runner_id in host._runners
    assert host._runners[moved.runner_id].proc.poll() is None
    assert relaunch.runner_id in host._runners
    _cleanup_host(host)


async def test_handle_launch_stops_only_the_named_superseded_runner(
    tmp_path: Path,
) -> None:
    """A named supersession stops that runner, whatever session launched it."""
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_sleeping_popen()):
        # Launched for the pre-/clear session, now bound to its successor.
        moved = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_src",
                workspace=str(workspace),
                session_id="conv_source",
            )
        )
        moved_handle = host._runners[moved.runner_id]
        sibling = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_sib",
                workspace=str(workspace),
                session_id="conv_successor",
                superseded_runner_ids=(),
            )
        )
        replacement = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_c",
                binding_token="tok_succ",
                workspace=str(workspace),
                session_id="conv_successor",
                superseded_runner_ids=(moved.runner_id,),
            )
        )

    assert replacement.status == "launched"
    assert moved.runner_id not in host._runners
    for _ in range(70):
        if moved_handle.proc.poll() is not None:
            break
        await asyncio.sleep(0.1)
    assert moved_handle.proc.poll() is not None, "the named runner must be stopped"
    assert sibling.runner_id in host._runners, "an unnamed runner must stay tracked"
    assert host._runners[sibling.runner_id].proc.poll() is None
    _cleanup_host(host)


async def test_handle_launch_spawn_failure_preserves_previous_runner(
    tmp_path: Path,
) -> None:
    """A failed relaunch spawn must not have killed the session's runner.

    Supersession runs only after the replacement is alive: trading a
    working runner for a spawn failure would leave the session with
    nothing (worse than the leak this fixes).
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen
    calls = {"n": 0}

    def _popen_second_fails(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        calls["n"] += 1
        if calls["n"] > 1:
            raise OSError("fork failed")
        return original_popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_popen_second_fails):
        first = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_keep",
                workspace=str(workspace),
                session_id="conv_keep",
            )
        )
        second = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_fail",
                workspace=str(workspace),
                session_id="conv_keep",
            )
        )

    assert second.status == "failed"
    assert first.runner_id in host._runners, (
        "a failed replacement spawn must leave the previous runner tracked"
    )
    assert host._runners[first.runner_id].proc.poll() is None, (
        "a failed replacement spawn must leave the previous runner alive"
    )
    _cleanup_host(host)


async def test_supersede_stop_does_not_block_the_launch(
    tmp_path: Path,
) -> None:
    """A SIGTERM-ignoring old runner can't head-of-line block the relaunch.

    The termination round (5s grace, then SIGKILL) runs detached; the
    launch handler must return while the stubborn process is still up.
    """
    host = _make_host_process()
    host._auth_token_factory = lambda: "host-bootstrap-bearer"
    host._auth_token_factory_resolved = True
    workspace = tmp_path / "project"
    workspace.mkdir()

    original_popen = subprocess.Popen
    calls = {"n": 0}

    def _popen_first_stubborn(args: list[str], **kwargs: object) -> subprocess.Popen[bytes]:
        calls["n"] += 1
        if calls["n"] == 1:
            # Ignores SIGTERM: only the detached round's SIGKILL ends it.
            return original_popen(
                ["bash", "-c", 'trap "" TERM; sleep 30'],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return original_popen(
            ["sleep", "30"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    with patch("omnigent.host.connect.subprocess.Popen", side_effect=_popen_first_stubborn):
        first = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_a",
                binding_token="tok_stub",
                workspace=str(workspace),
                session_id="conv_stub",
            )
        )
        first_handle = host._runners[first.runner_id]
        started = time.monotonic()
        second = await host._handle_launch(
            HostLaunchRunnerFrame(
                request_id="req_b",
                binding_token="tok_new",
                workspace=str(workspace),
                session_id="conv_stub",
            )
        )
        elapsed = time.monotonic() - started

    assert second.status == "launched"
    assert elapsed < 3.0, (
        f"the launch must not wait out the old runner's termination grace (took {elapsed:.1f}s)"
    )
    # The stubborn process survives SIGTERM but the detached round's
    # SIGKILL takes it down within its 5s grace + margin.
    for _ in range(80):
        if first_handle.proc.poll() is not None:
            break
        await asyncio.sleep(0.1)
    assert first_handle.proc.poll() is not None, (
        "the detached stop must eventually SIGKILL a SIGTERM-ignoring runner"
    )
    _cleanup_host(host)


async def test_handle_import_local_all_streams_a_frame_per_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``source="all"`` streams one session frame each (tagged), then a done frame."""
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionFrame,
        decode_host_frame,
    )

    host = _make_host_process()

    # The cross-harness selector already merged/ranked; the handler just loads.
    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "c1"), ("codex", "x1")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title=f"{source} title",
            source=source,
            archived=source == "codex",
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(request_id="req_all", source="all", limit=5),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]

    # One frame per session, each tagged with its own source, title, archive state and the total.
    assert {
        (f.session.external_session_id, f.session.source, f.session.title, f.session.archived)
        for f in session_frames
    } == {("c1", "claude", "claude title", False), ("x1", "codex", "codex title", True)}
    assert all(f.total == 2 for f in session_frames)
    assert len(done_frames) == 1 and done_frames[0].status == "ok"


async def test_handle_import_local_exact_id_does_not_list_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An exact harness/id request loads that transcript without enumeration."""
    from omnigent.host.frames import HostImportLocalDoneFrame, HostImportLocalSessionFrame

    host = _make_host_process()

    def _unexpected_list(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("exact import must not enumerate local sessions")

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        assert (source, session_id) == ("codex", "session-exact")
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title="Exact session",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _unexpected_list
    )
    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_local_session_ids", _unexpected_list
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalByIdFrame(
            request_id="req_exact",
            source="codex",
            session_id="session-exact",
        ),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]
    assert [f.session.external_session_id for f in session_frames] == ["session-exact"]
    assert session_frames[0].total == 1
    assert len(done_frames) == 1 and done_frames[0].status == "ok"


async def test_handle_import_local_reports_unreadable_sessions_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A session that fails to load sends no frame but is counted on the done frame."""
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionFrame,
        decode_host_frame,
    )

    host = _make_host_process()

    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "good"), ("claude", "corrupt")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        if session_id == "corrupt":
            raise ValueError("truncated transcript")
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title="ok",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(request_id="req_fail", source="all", limit=5),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]

    # Only the readable session got a frame; the corrupt one is counted, not
    # sent, and carries a reason so the UI can explain it rather than show a bare
    # "1 failed".
    assert [f.session.external_session_id for f in session_frames] == ["good"]
    assert len(done_frames) == 1
    assert done_frames[0].status == "ok" and done_frames[0].failed == 1
    assert done_frames[0].failures == [
        {
            "external_session_id": "corrupt",
            "source": "claude",
            "reason": SESSION_READ_FAILURE_REASONS[SessionReadFailure.UNSUPPORTED_FORMAT],
            "read_failure": SessionReadFailure.UNSUPPORTED_FORMAT,
        }
    ]


async def test_handle_import_local_unexpected_error_skips_only_that_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unexpected error loading one session must not abort the whole batch.

    ``_load`` returns None for the expected read failures, but a surprise
    exception type (here ``RuntimeError``) escapes it; the handler still has to
    skip just that session and keep uploading the rest, ending status="ok".
    """
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionFrame,
        decode_host_frame,
    )

    host = _make_host_process()

    # "bad" is streamed between two good sessions so a batch abort would drop
    # the trailing "after" session.
    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "before"), ("claude", "bad"), ("claude", "after")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        if session_id == "bad":
            raise RuntimeError("normalizer blew up")
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title="ok",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(request_id="req_boom", source="all", limit=5),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]

    # The batch runs (oldest first): both good sessions streamed, the bad one
    # counted with a reason, and the stream closed cleanly rather than
    # status="failed".
    assert [f.session.external_session_id for f in session_frames] == ["after", "before"]
    assert len(done_frames) == 1
    assert done_frames[0].status == "ok" and done_frames[0].failed == 1
    assert done_frames[0].failures == [
        {
            "external_session_id": "bad",
            "source": "claude",
            "reason": "This session could not be read.",
        }
    ]


async def test_handle_import_local_send_failure_skips_only_that_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-ConnectionClosed error while sending one session frame is skipped.

    Encoding/sending one session can fail (e.g. a bad payload TypeError) without
    the tunnel being dead; that session must be counted and skipped, not abort
    the batch.
    """
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionFrame,
        decode_host_frame,
    )

    host = _make_host_process()

    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "before"), ("claude", "bad"), ("claude", "after")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title="ok",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            frame = decode_host_frame(text)
            if (
                isinstance(frame, HostImportLocalSessionFrame)
                and frame.session.external_session_id == "bad"
            ):
                raise TypeError("frame not serializable")
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(request_id="req_send", source="all", limit=5),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]

    # The send that raised is skipped; the other two sessions still stream and
    # the batch closes ok with the failed one counted.
    assert [f.session.external_session_id for f in session_frames] == ["after", "before"]
    assert len(done_frames) == 1
    assert done_frames[0].status == "ok" and done_frames[0].failed == 1


async def test_handle_import_local_send_connection_closed_aborts_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead tunnel (ConnectionClosed) on send aborts, never a per-session skip."""
    host = _make_host_process()

    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "s1"), ("claude", "s2")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: {"role": "user"}),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title="ok",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    class _FakeWs:
        async def send(self, text: str) -> None:
            raise ConnectionClosedError(None, None)

    # Propagates so _run_frame_handler owns reconnect; it is not swallowed as a
    # skipped session nor turned into a status="failed" done frame.
    with pytest.raises(ConnectionClosedError):
        await host._handle_import_local(
            _FakeWs(),  # type: ignore[arg-type]
            HostImportLocalFrame(request_id="req_cc", source="all", limit=5),
        )


async def test_handle_import_local_slices_oversized_session_into_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized session streams as chunk frames instead of one giant frame.

    A single whole-session frame past the tunnel's message cap would drop the
    host connection, killing the oversized session's import and the rest of
    the batch with it.
    """
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionChunkFrame,
        HostImportLocalSessionFrame,
        ImportLocalSessionChunkAssembler,
        decode_host_frame,
    )

    host = _make_host_process()
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 256)

    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "small"), ("claude", "giant")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        payload = {"text": "x" * 2000} if session_id == "giant" else {"role": "user"}
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: payload),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title=f"{session_id} title",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(
            request_id="req_big",
            source="all",
            limit=5,
            allow_session_chunks=True,
        ),
    )

    frames = [decode_host_frame(text) for text in sent]
    session_frames = [f for f in frames if isinstance(f, HostImportLocalSessionFrame)]
    chunk_frames = [f for f in frames if isinstance(f, HostImportLocalSessionChunkFrame)]
    done_frames = [f for f in frames if isinstance(f, HostImportLocalDoneFrame)]

    # The small session still rides whole; the giant one rides as slices.
    assert [f.session.external_session_id for f in session_frames] == ["small"]
    assert len(chunk_frames) > 1
    assert [f.seq for f in chunk_frames] == list(range(len(chunk_frames)))
    assert chunk_frames[-1].last is True

    assembler = ImportLocalSessionChunkAssembler()
    reassembled = None
    for chunk in chunk_frames:
        reassembled = assembler.add(chunk)
    assert reassembled is not None
    assert reassembled.external_session_id == "giant"
    assert reassembled.items[0]["data"] == {"text": "x" * 2000}
    assert len(done_frames) == 1 and done_frames[0].status == "ok"


async def test_handle_import_local_legacy_server_skips_only_unsafe_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without negotiated chunks, an over-limit session cannot drop the batch."""
    from omnigent.host.frames import (
        HostImportLocalDoneFrame,
        HostImportLocalSessionFrame,
        decode_host_frame,
    )

    host = _make_host_process()
    monkeypatch.setattr("omnigent.host.frames.IMPORT_SESSION_CHUNK_CHARS", 64)
    monkeypatch.setattr("omnigent.host.frames.RUNNER_TUNNEL_MAX_MESSAGE_BYTES", 512)

    def _fake_across(*, limit: int) -> list[tuple[str, str]]:
        return [("claude", "small"), ("claude", "giant")]

    def _fake_load(source: str, session_id: str) -> SimpleNamespace:
        payload = {"text": "x" * 2000} if session_id == "giant" else {"role": "user"}
        item = SimpleNamespace(
            type="message",
            response_id="r1",
            data=SimpleNamespace(model_dump=lambda **_kw: payload),
        )
        return SimpleNamespace(
            external_session_id=session_id,
            workspace="/repo",
            items=[item],
            title=f"{session_id} title",
            source=source,
            archived=False,
        )

    monkeypatch.setattr(
        "omnigent.session_import.local.list_recent_sessions_across_harnesses", _fake_across
    )
    monkeypatch.setattr("omnigent.session_import.local.load_local_session", _fake_load)

    sent: list[str] = []

    class _FakeWs:
        async def send(self, text: str) -> None:
            sent.append(text)

    await host._handle_import_local(
        _FakeWs(),  # type: ignore[arg-type]
        HostImportLocalFrame(request_id="req_legacy", source="all", limit=5),
    )

    frames = [decode_host_frame(text) for text in sent]
    sessions = [frame for frame in frames if isinstance(frame, HostImportLocalSessionFrame)]
    done = next(frame for frame in frames if isinstance(frame, HostImportLocalDoneFrame))
    assert [frame.session.external_session_id for frame in sessions] == ["small"]
    assert done.status == "ok" and done.failed == 1
    assert done.failures == [
        {
            "external_session_id": "giant",
            "source": "claude",
            "reason": (
                "This session is too large for the connected server. Upgrade the server and retry."
            ),
        }
    ]


async def test_dispatch_fs_write_op_routes_github_set_preference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The write dispatcher forwards to pr_resource.set_pr_preference."""
    from omnigent.runner import pr_resource

    seen: dict[str, object] = {}

    def fake_set(root, *, account=None, remote=None, session_id=None, pr_url=None):
        seen.update({"root": root, "account": account, "remote": remote})
        return {"object": "session.github.info", "ok": True}

    monkeypatch.setattr(pr_resource, "set_pr_preference", fake_set)
    out = HostProcess._dispatch_fs_write_op(
        "/ws/omnigent",
        "github_set_preference",
        {"account": "octocat", "remote": "origin"},
    )
    assert out == {"object": "session.github.info", "ok": True}
    assert seen == {"root": "/ws/omnigent", "account": "octocat", "remote": "origin"}


@pytest.mark.parametrize(
    ("params", "on"),
    [
        ({}, (True, False)),
        ({"github_read_budget": True}, (True, False)),
        ({"github_read_budget": False, "github_etag_reads": True}, (False, False)),
        ({"github_read_budget": True, "github_etag_reads": True}, (True, True)),
    ],
    ids=["older-server", "on", "off", "etag-reads-on"],
)
def test_host_reads_github_under_the_servers_read_budget_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    params: dict[str, object],
    on: tuple[bool, bool],
) -> None:
    from omnigent.host.frames import HostFsWriteFrame
    from omnigent.runner import github_etag_reads, github_resource, pr_resource

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    seen: list[tuple[bool, bool]] = []

    # Only the gh process is faked, so the real ``_gh`` and everything above it run.
    def gh_process(_argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        seen.append((pr_resource.github_read_budget_on(), github_etag_reads.enabled()))
        return 0, "{}", ""

    monkeypatch.setattr(github_resource, "_run", gh_process)
    host = _make_host_process()
    stamped = {
        "pr_url": "https://github.com/example/one/pull/42",
        "server_tracked": True,
        **params,
    }
    github_etag_reads.forget_all()
    kept = github_etag_reads.Pass(
        ("https://github.com/example/one/pull/42", ""),
        github_etag_reads.generation(),
        None,
        {},
        None,
    )
    github_etag_reads.keep(kept, {"number": 42}, "a" * 40)
    assert github_etag_reads._kept
    try:
        # The write first, so it can't take the stamp the read leaves behind for later work.
        written = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="disable-auto-merge",
                op="github_disable_auto_merge",
                workspace=str(tmp_path),
                session_id="session",
                params=stamped,
            )
        )
        write_seen, seen[:] = list(seen), []
        # The write may change the PR in ways no ETag probe sees, so nothing kept outlives it.
        assert not github_etag_reads._kept
        served = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="merge-options",
                op="github_merge_options",
                workspace=str(tmp_path),
                session_id="session",
                params=stamped,
            )
        )
    finally:
        _cleanup_host(host)
    assert served.status == "ok", served
    assert seen and set(seen) == {on}
    # A write's own reads, such as its account checks, follow the stamp too.
    assert write_seen and set(write_seen) == {on}, written


def test_host_serves_a_pr_the_server_vouches_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reads and writes serve a PR this host never recorded once the server vouches for it."""
    from omnigent.host.frames import HostFsResultFrame, HostFsWriteFrame
    from omnigent.runner import github_resource

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    monkeypatch.setattr(github_resource, "_gh", lambda *_a, **_kw: (0, "{}", ""))
    url = "https://github.com/example/one/pull/42"
    host = _make_host_process()

    def read(params: dict[str, object]) -> HostFsResultFrame:
        return host._handle_fs_request(
            HostFsRequestFrame(
                request_id="merge-options",
                op="github_merge_options",
                workspace=str(tmp_path),
                session_id="session",
                params=params,
            )
        )

    try:
        refused = read({"pr_url": url})
        served = read({"pr_url": url, "server_tracked": True})
        written = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="disable-auto-merge",
                op="github_disable_auto_merge",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "server_tracked": True},
            )
        )
    finally:
        _cleanup_host(host)
    assert refused.status == "error"
    assert "not associated" in (refused.error or "")
    assert served.status == "ok", served
    assert written.status == "ok", written


async def test_host_repository_branches_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_registry(*_args: object) -> None:
        pytest.fail("Branch lookup must not initialize change tracking")

    monkeypatch.setattr("omnigent.workspace_fs.create_filesystem_registry", unexpected_registry)
    host = _make_host_process()
    url = "https://github.com/org/repo"
    try:
        result = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="repository-branches",
                op="repository_branches",
                workspace=str(tmp_path),
                session_id="session",
                params={"repositories": [{"url": url, "path": ""}]},
            )
        )
    finally:
        _cleanup_host(host)
    assert result.status == "ok", result
    assert result.payload == {"repositories": [{"url": url, "branch": None, "pushed": None}]}


def test_host_reads_a_file_named_as_the_workspace_root(tmp_path: Path) -> None:
    """An absolute file target sent as the root is read rather than refused as a missing dir."""
    target = tmp_path / "notes.md"
    target.write_text("# hello\n")
    host = _make_host_process()
    try:
        result = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="read-file",
                op="list_or_read",
                workspace=str(target),
                session_id="session",
                params={"path": ""},
            )
        )
    finally:
        _cleanup_host(host)
    assert result.status == "ok", result
    assert result.payload is not None
    assert result.payload["content"] == "# hello\n"
    assert result.payload["content_type"] == "text/markdown"


async def test_dispatch_fs_write_op_unknown_op_raises() -> None:
    """An unknown write op fails loud rather than silently no-op'ing."""
    with pytest.raises(ValueError, match="unknown fs write op"):
        HostProcess._dispatch_fs_write_op("/ws", "bogus", {})


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ("constructor", ConnectionError("test rejection")),
        ("enter", ConnectionError("test rejection")),
        ("enter", asyncio.CancelledError()),
    ],
    ids=["constructor", "enter", "enter-cancelled"],
)
async def test_connect_and_serve_proxy_socket(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    error: BaseException,
) -> None:
    """The proxied socket is passed to connect() and closed when either connect step fails."""
    from omnigent.host import connect as connect_mod

    caplog.set_level(logging.INFO, logger="omnigent.host.connect")
    proxy_url = "http://proxyuser:proxysecret@127.0.0.1:3128"
    monkeypatch.setenv("http_proxy", proxy_url)
    host = HostProcess(
        HostIdentity(host_id="host_test_connect", name="test-laptop"),
        "http://server.sandbox.test:8000",
    )
    monkeypatch.setattr(host, "_build_connect_headers", dict)
    connect = Mock(return_value=AsyncMock())
    if failure == "constructor":
        connect.side_effect = error
    else:
        connect.return_value.__aenter__.side_effect = error
    monkeypatch.setattr(connect_mod.websockets.asyncio.client, "connect", connect)

    with socket.socket() as proxy_sock:
        dial = AsyncMock(return_value=proxy_sock)
        monkeypatch.setattr(connect_mod, "open_proxy_connect_socket", dial)
        with pytest.raises(type(error)) as raised:
            await host._connect_and_serve()

        assert raised.value is error
        tunnel_url = "ws://server.sandbox.test:8000/v1/hosts/host_test_connect/tunnel"
        assert connect.call_args.args == (tunnel_url,)
        assert connect.call_args.kwargs["sock"] is proxy_sock
        dial.assert_awaited_once_with(
            proxy_url, tunnel_url, timeout=connect_mod._INITIAL_CONNECT_OPEN_TIMEOUT_S
        )
        assert proxy_sock.fileno() == -1
        assert "via CONNECT proxy http://127.0.0.1:3128" in caplog.text
        assert "proxysecret" not in caplog.text


@pytest.mark.parametrize(("proxy_error", "budget_factor"), [(OSError, 1), (TimeoutError, 2)])
async def test_connect_and_serve_dials_direct_when_proxy_fails(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    proxy_error: type[OSError],
    budget_factor: int,
) -> None:
    """A proxy that cannot open the tunnel leaves the host on its old direct route."""
    from omnigent.host import connect as connect_mod

    monkeypatch.setenv("http_proxy", "http://proxyuser:proxysecret@127.0.0.1:3128")
    host = HostProcess(
        HostIdentity(host_id="host_test_connect", name="test-laptop"),
        "http://server.sandbox.test:8000",
    )
    monkeypatch.setattr(host, "_build_connect_headers", dict)
    rejection = ConnectionError("test rejection")
    connect = Mock(side_effect=rejection)
    monkeypatch.setattr(connect_mod.websockets.asyncio.client, "connect", connect)
    monkeypatch.setattr(
        connect_mod,
        "open_proxy_connect_socket",
        AsyncMock(side_effect=proxy_error("proxy refused CONNECT with status 403")),
    )

    with pytest.raises(ConnectionError) as raised:
        await host._connect_and_serve()

    assert raised.value is rejection
    assert connect.call_args.kwargs["sock"] is None
    assert "status 403" in caplog.text
    # Only a proxy timeout earns the next attempt a longer budget.
    assert host._open_timeout_s == connect_mod._INITIAL_CONNECT_OPEN_TIMEOUT_S * budget_factor
    assert "proxysecret" not in caplog.text


async def test_connect_and_serve_builds_ssl_context_before_dialing_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CA-bundle failure surfaces before any proxied socket is opened."""
    import ssl

    from omnigent.host import connect as connect_mod

    monkeypatch.setenv("https_proxy", "http://127.0.0.1:3128")
    host = HostProcess(
        HostIdentity(host_id="host_test_connect", name="test-laptop"),
        "https://server.sandbox.test:8443",
    )
    monkeypatch.setattr(host, "_build_connect_headers", dict)
    monkeypatch.setattr(
        connect_mod, "client_ssl_context", Mock(side_effect=ssl.SSLError("bad CA bundle"))
    )
    dial = AsyncMock()
    monkeypatch.setattr(connect_mod, "open_proxy_connect_socket", dial)

    with pytest.raises(ssl.SSLError, match="bad CA bundle"):
        await host._connect_and_serve()
    dial.assert_not_awaited()


@pytest.mark.parametrize("action", ["attach", "remove"])
async def test_github_pr_update_reports_lock_contention_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from filelock import FileLock

    from omnigent.host.frames import HostFsWriteFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_json", lambda *_a, **_kw: {"number": 42})
    monkeypatch.setattr(github_resource, "_reference_info", lambda *_a: {"pr": {"number": 42}})
    url = "https://github.com/example/one/pull/42"
    registry = SessionPrRegistry("session")
    registry.record(
        [PullRequestRef.from_url(url), PullRequestRef.from_url(url.replace("42", "99"))],
        relationship="created",
        source="test",
    )
    before = registry.path.read_bytes()
    target = url.replace("42", "100") if action == "attach" else url
    frame = HostFsWriteFrame(
        request_id="pr-update",
        op="github_prs_update",
        workspace=str(tmp_path),
        session_id="session",
        params={"url": target, "action": action},
    )
    host = _make_host_process()
    with FileLock(str(registry.path) + ".lock"):
        result = host._handle_fs_write(frame)
    assert result.status == "error"
    assert result.error_status == 400
    assert result.error == "PR tracking is busy; try again."
    assert registry.path.read_bytes() == before
    assert host._handle_fs_write(frame).status == "ok"
    assert (target in {entry.url for entry in registry.list()}) == (action == "attach")


@pytest.mark.parametrize("action", ["attach", "remove"])
def test_github_pr_update_on_host_answers_with_only_the_links_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    from omnigent.host.frames import HostFsWriteFrame
    from omnigent.runner import github_resource, pr_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    checked: list[str] = []

    def access_check(_root: str, reference: PullRequestRef, fields: str) -> dict[str, object]:
        checked.append(fields)
        return {"number": reference.number, "title": "Linked", "state": "OPEN"}

    monkeypatch.setattr(github_resource, "_pr_json", access_check)
    monkeypatch.setattr(pr_resource, "pr_info", lambda *_a, **_kw: pytest.fail("full read"))
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    target = url.replace("42", "100") if action == "attach" else url
    frame = HostFsWriteFrame(
        request_id="pr-update",
        op="github_prs_update",
        workspace=str(tmp_path),
        session_id="session",
        params={"url": target, "action": action, "reply": "association"},
    )
    result = _make_host_process()._handle_fs_write(frame)
    assert result.status == "ok", result.error
    assert result.payload["reply"] == "association"
    assert checked == (["number,url,title,state,isDraft"] if action == "attach" else [])
    assert (target in {entry["url"] for entry in result.payload["prs"]}) == (action == "attach")


def test_github_label_ops_are_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host lists and edits a tracked PR's labels when the runner is offline."""
    from omnigent.host.frames import HostFsRequestFrame, HostFsWriteFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    calls: list[list[str]] = []
    bug = {"name": "bug", "color": "d73a4a", "description": None}

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        calls.append(argv)
        return 0, json.dumps([{**bug, "color": "D73A4A"}]), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    host = _make_host_process()
    try:
        listed = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="labels",
                op="github_labels",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url},
            )
        )
        edited = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="labels-update",
                op="github_labels_update",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "add": ["bug"], "session_id": "untrusted"},
            )
        )
    finally:
        _cleanup_host(host)

    assert listed.status == "ok", listed
    assert listed.payload == {"object": "list", "data": [bug], "has_more": False}
    assert edited.status == "ok", edited
    assert edited.payload == {"object": "session.github.pr_labels", "labels": [bug]}
    assert calls[1][-3:] == ["repos/example/one/issues/42/labels", "-f", "labels[]=bug"]


def test_github_commit_ops_are_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host lists a tracked PR's commits and reads one commit when the runner is offline."""
    from omnigent.host.frames import HostFsRequestFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    head, commit = "a" * 40, "c" * 40
    url = "https://github.com/example/one/pull/42"

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        if argv[-1] == "repos/example/one/pulls/42":
            pr = {"head": {"sha": head}, "base": {"sha": "b" * 40}, "commits": 1}
            return 0, json.dumps(pr), ""
        if "--paginate" in argv:
            author = {"name": "Ada", "date": "2026-11-01T10:00:00Z"}
            entries = [{"sha": commit, "commit": {"message": "Fix", "author": author}}]
            return 0, json.dumps([entries]), ""
        if "/compare/" in argv[-1]:
            return 0, "compare-patch", ""
        if "graphql" in argv:
            return 1, "", "no associated PRs here"
        return 0, "commit-patch", ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    host = _make_host_process()
    try:
        listed = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="commits",
                op="github_commits",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "head_sha": head},
            )
        )
        patch = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="commit-diff",
                op="github_commit_diff",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "commit_sha": commit},
            )
        )
        compared = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="compare-diff",
                op="github_compare_diff",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "head_sha": head, "from_sha": commit},
            )
        )
    finally:
        _cleanup_host(host)

    assert listed.status == "ok", listed
    assert [entry["sha"] for entry in listed.payload["data"]] == [commit]
    assert compared.status == "ok", compared
    assert compared.payload["patch"] == "compare-patch"
    assert patch.status == "ok", patch
    assert patch.payload == {"object": "session.github.pr_diff", "patch": "commit-patch"}


def _host_with_tracked_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gh: Callable[..., tuple[int, str, str]]
) -> tuple[HostProcess, str]:
    """A host whose session tracks one PR, with every ``gh`` call going to ``gh``."""
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_gh", gh)
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    return _make_host_process(), url


def test_github_merge_on_host_runs_as_the_confirmed_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tunneled merge-as runs with the confirmed account's own token."""
    from omnigent.host.frames import HostFsWriteFrame

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("IS_SANDBOX", raising=False)
    calls: list[tuple[list[str], object]] = []

    def gh(argv: list[str], **kwargs: object) -> tuple[int, str, str]:
        calls.append((argv, kwargs.get("token")))
        if argv[:2] == ["auth", "token"]:
            return 0, f"token-{argv[3]}", ""
        return 0, "", ""

    host, url = _host_with_tracked_pr(tmp_path, monkeypatch, gh)
    try:
        merged = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="merge",
                op="github_merge_as",
                workspace=str(tmp_path),
                session_id="session",
                params={
                    "pr_url": url,
                    "merge_method": "rebase",
                    "expected_head": "a" * 40,
                    "account": "personal",
                },
            )
        )
    finally:
        _cleanup_host(host)

    assert merged.status == "ok", merged
    argv, token = calls[-1]
    assert argv[:2] == ["pr", "merge"]
    assert argv[-3:] == ["--rebase", "--match-head-commit", "a" * 40]
    assert token == "token-personal"


def test_github_merge_ops_are_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host reads merge options and merges a tracked PR when the runner is offline."""
    from omnigent.host.frames import HostFsRequestFrame, HostFsWriteFrame
    from omnigent.runner import github_resource

    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    calls: list[list[str]] = []

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[:2] == ["repo", "view"]:
            return (
                0,
                json.dumps({"viewerDefaultMergeMethod": "REBASE", "rebaseMergeAllowed": True}),
                "",
            )
        return 0, "", ""

    host, url = _host_with_tracked_pr(tmp_path, monkeypatch, gh)
    try:
        options = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="merge-options",
                op="github_merge_options",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url},
            )
        )
        merged = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="merge",
                op="github_merge",
                workspace=str(tmp_path),
                session_id="session",
                params={
                    "pr_url": url,
                    "merge_method": "rebase",
                    "expected_head": "a" * 40,
                    "session_id": "untrusted",
                },
            )
        )
        disabled = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="disable-auto-merge",
                op="github_disable_auto_merge",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "session_id": "untrusted"},
            )
        )
    finally:
        _cleanup_host(host)

    assert disabled.status == "ok", disabled
    assert calls[2][-1] == "--disable-auto"
    assert options.status == "ok", options
    assert options.payload == {
        "object": "session.github.merge_options",
        "methods": ["rebase"],
        "default": "rebase",
    }
    assert merged.status == "ok", merged
    assert merged.payload == {"object": "session.github.pr_merge", "pr_url": url}
    assert calls[1][:2] == ["pr", "merge"]
    assert calls[1][-3:] == ["--rebase", "--match-head-commit", "a" * 40]


def test_github_reviewer_ops_are_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host lists review candidates and requests reviews when the runner is offline."""
    from omnigent.host.frames import HostFsRequestFrame, HostFsWriteFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    calls: list[list[str]] = []
    users = {"nodes": [{"login": "octocat", "name": ""}], "pageInfo": {"hasNextPage": False}}

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        calls.append(argv)
        if argv[:2] == ["api", "graphql"]:
            return 0, json.dumps({"data": {"repository": {"assignableUsers": users}}}), ""
        if argv[:2] == ["pr", "view"]:
            requests = [{"__typename": "User", "login": "octocat"}]
            return 0, json.dumps({"reviewRequests": requests, "latestReviews": []}), ""
        return 0, "[]", ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    host = _make_host_process()
    octocat = {"login": "octocat", "kind": "user"}
    try:
        listed = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="reviewers",
                op="github_reviewers",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url},
            )
        )
        edited = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="reviewers-update",
                op="github_reviewers_update",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "add": [octocat], "session_id": "untrusted"},
            )
        )
    finally:
        _cleanup_host(host)

    assert listed.status == "ok", listed
    assert listed.payload == {
        "object": "list",
        "data": [{**octocat, "name": None}],
        "has_more": False,
    }
    assert edited.status == "ok", edited
    assert edited.payload == {
        "object": "session.github.pr_reviewers",
        "reviewers": [{**octocat, "state": "PENDING"}],
    }
    assert calls[2][-3:] == [
        "repos/example/one/pulls/42/requested_reviewers",
        "-f",
        "reviewers[]=octocat",
    ]


@pytest.mark.parametrize("kind", ["details", "comment", "review_reply"])
async def test_github_details_update_is_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    """The host writes PR text when the runner is offline, as the session's tracked PR."""
    from omnigent.host.frames import HostFsWriteFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    comment = kind != "details"
    sent: list[dict[str, str]] = []
    answer = (
        {
            "id": 99,
            "body": "Body",
            "html_url": "https://github.com/example/one/pull/42#issuecomment-99",
        }
        if comment
        else {"title": "Renamed", "body": "Body"}
    )

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        payload = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        if "query" in payload:
            assert payload["variables"]["id"] == "thread-1"
            return (
                0,
                json.dumps(
                    {
                        "data": {
                            "node": {
                                "id": "thread-1",
                                "viewerCanReply": True,
                                "pullRequest": {"url": url},
                                "root": {
                                    "nodes": [{"fullDatabaseId": "123", "state": "SUBMITTED"}]
                                },
                            }
                        }
                    }
                ),
                "",
            )
        if kind == "review_reply":
            assert "repos/example/one/pulls/42/comments/123/replies" in argv
        sent.append(payload)
        return 0, json.dumps(answer), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    host = _make_host_process()
    try:
        edited = host._handle_fs_write(
            HostFsWriteFrame(
                request_id="details-update",
                op={
                    "details": "github_details_update",
                    "comment": "github_comment_create",
                    "review_reply": "github_review_thread_reply",
                }[kind],
                workspace=str(tmp_path),
                session_id="session",
                params={
                    "pr_url": url,
                    **({"thread_id": "thread-1"} if kind == "review_reply" else {}),
                    **({"body": "Body"} if comment else {"title": " Renamed ", "body": None}),
                },
            )
        )
    finally:
        _cleanup_host(host)

    assert edited.status == "ok", edited
    if kind == "review_reply":
        assert edited.payload["thread_id"] == "thread-1"
        assert edited.payload["comment"]["id"] == "99"
        assert edited.payload["comment"]["body"] == "Body"
        assert sent == [{"body": "Body"}]
        return
    assert edited.payload == (
        {
            "object": "session.github.pr_comment",
            "comment": {
                "author": None,
                "body": "Body",
                "created_at": None,
                "url": url + "#issuecomment-99",
            },
        }
        if comment
        else {
            "object": "session.github.pr_details",
            "title": "Renamed",
            "body": "Body",
        }
    )
    assert sent == ([{"body": "Body"}] if comment else [{"title": "Renamed"}])


def test_github_attachment_upload_is_served_on_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The host decodes the tunnelled file and uploads it when the runner is offline."""
    import base64

    from omnigent.host.frames import HostFsResultFrame, HostFsWriteFrame
    from omnigent.runner import github_resource
    from omnigent.runner.session_prs import PullRequestRef, SessionPrRegistry

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(github_resource, "_pr_token", lambda *_a: None)
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
    uploaded: list[bytes] = []
    asset = "https://github.com/user-attachments/assets/1234"

    def gh(argv: list[str], **_kwargs: object) -> tuple[int, str, str]:
        if argv[-2:] == ["--jq", ".id"]:
            return 0, "7", ""
        uploaded.append(Path(argv[argv.index("--input") + 1]).read_bytes())
        return 0, json.dumps({"url": asset}), ""

    monkeypatch.setattr(github_resource, "_gh", gh)
    url = "https://github.com/example/one/pull/42"
    SessionPrRegistry("session").record(
        [PullRequestRef.from_url(url)], relationship="created", source="test"
    )
    host = _make_host_process()

    def write(content: str) -> HostFsResultFrame:
        return host._handle_fs_write(
            HostFsWriteFrame(
                request_id="attachment",
                op="github_attachment_upload",
                workspace=str(tmp_path),
                session_id="session",
                params={"pr_url": url, "name": "shot.png", "content_base64": content},
            )
        )

    try:
        ok = write(base64.b64encode(png).decode())
        garbled = write("not base64!")
    finally:
        _cleanup_host(host)

    assert ok.status == "ok", ok
    assert ok.payload["url"] == asset
    assert uploaded == [png]
    assert (garbled.status, garbled.error_status) == ("error", 400)
    assert "base64" in garbled.error


def test_fs_search_reuses_the_changed_files_snapshot_across_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each fs request arrives as its own frame, so the reader — and the
    registry snapshot search reuses for untracked files — must survive from a
    Changed-tab request to a later search. A fresh reader per request never has
    the snapshot, and an untracked file past the walk budget goes unfound."""
    ws = tmp_path / "repo"
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    many = ws / "aaa"
    many.mkdir()
    for i in range(60):
        (many / f"f{i:02d}.txt").write_text("x")
    subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-q",
            "-m",
            "init",
        ],
        cwd=ws,
        check=True,
    )
    (ws / "zzz").mkdir()
    (ws / "zzz" / "scratch.txt").write_text("untracked")
    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 10)
    host = _make_host_process()
    try:
        changes = host._handle_fs_request(
            HostFsRequestFrame(request_id="r1", op="changes", workspace=str(ws), session_id="conv")
        )
        assert changes.status == "ok", changes
        search = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="r2",
                op="search",
                workspace=str(ws),
                session_id="conv",
                params={"q": "scratch"},
            )
        )
    finally:
        _cleanup_host(host)

    assert search.status == "ok", search
    assert [e["path"] for e in search.payload["data"]] == ["zzz/scratch.txt"], search.payload


def test_fs_reader_picks_up_a_repo_created_after_first_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A workspace that gains a git repository after its first fs request (a
    clone landing in a fresh directory) must get git-index search coverage on
    later requests, not stay pinned to the reader built before the repo
    existed."""
    ws = tmp_path / "repo"
    ws.mkdir()
    many = ws / "aaa"
    many.mkdir()
    for i in range(60):
        (many / f"f{i:02d}.txt").write_text("x")
    (ws / "zzz").mkdir()
    (ws / "zzz" / "target.jsonnet").write_text("y")
    monkeypatch.setattr("omnigent.workspace_fs._SEARCH_SCAN_BUDGET", 10)
    host = _make_host_process()
    try:
        first = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="r1",
                op="search",
                workspace=str(ws),
                session_id="conv",
                params={"q": "target"},
            )
        )
        assert first.status == "ok", first
        assert first.payload["data"] == [], first.payload
        assert first.payload["truncated"] is True

        subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
        subprocess.run(["git", "add", "-A"], cwd=ws, check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ],
            cwd=ws,
            check=True,
        )

        second = host._handle_fs_request(
            HostFsRequestFrame(
                request_id="r2",
                op="search",
                workspace=str(ws),
                session_id="conv",
                params={"q": "target"},
            )
        )
    finally:
        _cleanup_host(host)

    assert second.status == "ok", second
    assert [e["path"] for e in second.payload["data"]] == ["zzz/target.jsonnet"], second.payload


async def test_host_answers_plugins_over_the_tunnel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("omnigent.host.plugins.discover_plugins", lambda: [{"name": "hooks-only"}])
    host = _make_host_process()
    ws = _RecordingWS()
    host._start_frame_task(ws, encode_host_frame(HostPluginsFrame("p")))
    await _drain_frame_tasks(host)
    assert decode_host_frame(ws.sent[-1]) == HostPluginsResultFrame(
        "p", "ok", plugins=[{"name": "hooks-only"}]
    )


async def test_host_reports_plugins_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail():
        raise RuntimeError("synthetic-secret")

    monkeypatch.setattr("omnigent.host.plugins.discover_plugins", fail)
    result = _make_host_process()._handle_plugins(HostPluginsFrame("p"))
    assert result.status == "failed"
    assert "synthetic-secret" not in encode_host_frame(result)


async def test_host_answers_skill_content_over_the_tunnel(monkeypatch):
    skill = {
        "name": "toolkit:lint",
        "description": "Lint",
        "content": "Run lint.",
        "truncated": False,
    }

    def read(harness, name, source_id):
        assert (harness, name, source_id) == ("claude-native", "toolkit:lint", "a" * 64)
        return skill

    monkeypatch.setattr("omnigent.host.skill_content.read_skill_content", read)
    host = _make_host_process()
    ws = _RecordingWS()
    host._start_frame_task(
        ws,
        encode_host_frame(HostSkillContentFrame("s", "claude-native", "toolkit:lint", "a" * 64)),
    )
    await _drain_frame_tasks(host)
    result = decode_host_frame(ws.sent[-1])
    assert isinstance(result, HostSkillContentResultFrame)
    assert (result.request_id, result.status, result.skill) == ("s", "ok", skill)


async def test_host_skill_content_failure_is_private(monkeypatch, caplog):
    def fail(*args, **kwargs):
        raise RuntimeError("synthetic-private-body")

    monkeypatch.setattr("omnigent.host.skill_content.read_skill_content", fail)
    result = _make_host_process()._handle_skill_content(
        HostSkillContentFrame("s", "claude-native", "review")
    )
    assert result.status == "failed"
    assert "synthetic-private-body" not in encode_host_frame(result) + caplog.text


async def test_host_answers_mcp_tools_over_the_tunnel(monkeypatch):
    async def probe(self, harness, server, plugin, source_id):
        assert (harness, server, plugin, source_id) == ("claude", "docs", "toolkit", "a" * 64)
        return {
            "tools": [{"name": "read", "description": None}],
            "connection": "connected",
            "truncated": False,
        }

    monkeypatch.setattr("omnigent.host.mcp_tools.HostMcpTools.probe", probe)
    host = _make_host_process()
    ws = _RecordingWS()
    host._start_frame_task(
        ws, encode_host_frame(HostMcpToolsFrame("m", "claude", "docs", "toolkit", "a" * 64))
    )
    await _drain_frame_tasks(host)
    result = decode_host_frame(ws.sent[-1])
    assert isinstance(result, HostMcpToolsResultFrame)
    assert (result.request_id, result.status, result.connection) == ("m", "ok", "connected")


@pytest.mark.parametrize("error,status", [(RuntimeError, "failed"), (BlockingIOError, "busy")])
async def test_host_mcp_tools_failure_is_private(monkeypatch, caplog, error, status):
    async def fail(*args):
        raise error("synthetic-private-config")

    monkeypatch.setattr("omnigent.host.mcp_tools.HostMcpTools.probe", fail)
    result = await _make_host_process()._handle_mcp_tools(
        HostMcpToolsFrame("m", "claude", "unknown")
    )
    assert result.status == status
    assert "synthetic-private-config" not in encode_host_frame(result) + caplog.text


@pytest.mark.parametrize(
    ("serve", "expected"),
    [
        (lambda: True, "lifecycle_lost"),
        (lambda: (_ for _ in ()).throw(SystemExit(None)), "clean"),
        (lambda: (_ for _ in ()).throw(SystemExit(0)), "clean"),
        (lambda: (_ for _ in ()).throw(SystemExit(3)), "exit"),
        (lambda: (_ for _ in ()).throw(KeyboardInterrupt()), "interrupted"),
    ],
    ids=["lifecycle-lost", "system-exit-none", "system-exit-0", "system-exit-3", "ctrl-c"],
)
def test_run_host_process_classifies_how_the_host_ended(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    serve: Callable[[], bool],
    expected: str,
) -> None:
    caplog.set_level(logging.INFO, logger="omnigent.host.crash_reporting")
    monkeypatch.setattr("omnigent.host.connect._serve_host_until_exit", lambda *_a, **_k: serve())

    with contextlib.suppress(SystemExit, KeyboardInterrupt):
        run_host_process(
            server_url="https://app.example.databricks.com",
            config_path=tmp_path / "config.yaml",
        )

    assert _host_exit_reasons(caplog) == [expected]


@pytest.mark.parametrize(
    "state", ["pending", "dead", "untracked", "stopped", "rebound", "stop_during_read"]
)
async def test_runner_status_only_exposes_pending_sign_in_for_its_live_launch(
    tmp_path, monkeypatch, state
) -> None:
    from omnigent.host.connect import _RunnerHandle
    from omnigent.runner.identity import mark_sign_in_pending

    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    host = _make_host_process()
    connected = tmp_path / "owned.connected"
    monkeypatch.setenv(RUNNER_CONNECT_MARKER_ENV_VAR, str(connected))
    mark_sign_in_pending("runner-owned", time.monotonic() + 20)
    proc = Mock(pid=123, returncode=None)
    proc.poll.return_value = 1 if state == "dead" else None
    handle = _RunnerHandle(
        proc, tmp_path / "runner.log", "session-owned", connected, state == "stopped"
    )
    if state != "untracked":
        host._runners["runner-owned"] = handle
    if state in {"rebound", "stop_during_read"}:

        def replaced(*_args):
            if state == "rebound":
                host._runners.pop("runner-owned")
            else:
                handle.stop_requested = True
            return True

        monkeypatch.setattr("omnigent.host.connect.runner_sign_in_is_pending", replaced)
    result = await host._handle_runner_status(HostRunnerStatusFrame("status", "runner-owned"))
    assert (result.status == "sign_in_pending") is (state == "pending")
    proc.terminate.assert_not_called()
    proc.kill.assert_not_called()


async def test_host_publishes_stored_workspace_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host's rows carry the recorded workspace id before it ever connects."""
    from omnigent.cli_auth import store_databricks_org_id

    server_url = "https://example.databricks.com/api/2.0/omnigent"
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path))
    store_databricks_org_id(server_url, "4242424242424242")

    host = _host(server_url)

    assert host._origin_workspace_id == "4242424242424242"
    assert os.environ[debug_logging.ORIGIN_WORKSPACE_ID_ENV_VAR] == "4242424242424242"


@pytest.mark.parametrize(
    "harness,plugin", [("claude", None), ("claude", "toolkit"), ("codex", None)]
)
@pytest.mark.parametrize("enabled", [True, False])
async def test_host_saves_mcp_preference_over_tunnel(
    tmp_path, monkeypatch, harness, plugin, enabled
):
    from omnigent.host.frames import (
        HostSetMcpServerEnabledFrame,
        HostSetMcpServerEnabledResultFrame,
    )
    from omnigent.host.mcp_inventory import ConfiguredMcpServer
    from omnigent.mcp_disabled_servers import ServerKey, is_disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    summary = {"name": "docs", "harness": harness, "transport": "stdio", "scope": "user"}
    source_id = "a" * 64 if plugin else None
    if plugin:
        summary.update(plugin=plugin, source_id=source_id)
    monkeypatch.setattr(
        "omnigent.host.mcp_inventory.configured_mcp_servers",
        lambda: [ConfiguredMcpServer(summary, {})],
    )
    host, ws = _make_host_process(), _RecordingWS()
    frame = HostSetMcpServerEnabledFrame("save", harness, "docs", enabled, plugin, source_id)
    host._start_frame_task(ws, encode_host_frame(frame))
    await _drain_frame_tasks(host)
    result = decode_host_frame(ws.sent[-1])
    assert isinstance(result, HostSetMcpServerEnabledResultFrame)
    assert result.status == "ok"
    assert result.server["enabled"] == str(enabled).lower()
    assert is_disabled(ServerKey(harness, "docs", plugin)) is not enabled


@pytest.mark.parametrize(
    "server,plugin,source_id,managed",
    [
        ("omnigent", None, None, False),
        ("missing", None, None, False),
        ("docs", None, None, True),
        ("docs", None, "0" * 64, False),
    ],
)
async def test_host_rejects_reserved_managed_or_stale_mcp(
    tmp_path, monkeypatch, server, plugin, source_id, managed
):
    from omnigent.host.frames import HostSetMcpServerEnabledFrame
    from omnigent.host.mcp_inventory import ConfiguredMcpServer
    from omnigent.mcp_disabled_servers import FILENAME

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    summary = {"name": "docs", "harness": "claude", "transport": "stdio", "scope": "user"}
    if managed:
        summary["managed"] = "true"
    monkeypatch.setattr(
        "omnigent.host.mcp_inventory.configured_mcp_servers",
        lambda: [ConfiguredMcpServer(summary, {})],
    )
    result = _make_host_process()._handle_set_mcp_server_enabled(
        HostSetMcpServerEnabledFrame("save", "claude", server, False, plugin, source_id)
    )
    assert result.error_code == "invalid_server"
    if managed:
        assert result.error == "Managed MCP servers cannot be toggled"
    assert not (tmp_path / FILENAME).exists()


@pytest.mark.parametrize("stored", ["{broken", '{"version": 2, "disabled": []}'])
async def test_host_reports_mcp_storage_failure_without_overwriting(tmp_path, monkeypatch, stored):
    from omnigent.host.frames import (
        HostSetMcpServerEnabledFrame,
        HostSetMcpServerEnabledResultFrame,
    )
    from omnigent.host.mcp_inventory import ConfiguredMcpServer
    from omnigent.mcp_disabled_servers import FILENAME

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    path = tmp_path / FILENAME
    path.write_text(stored)
    summary = {"name": "docs", "harness": "claude", "transport": "stdio", "scope": "user"}
    monkeypatch.setattr(
        "omnigent.host.mcp_inventory.configured_mcp_servers",
        lambda: [ConfiguredMcpServer(summary, {})],
    )
    host, ws = _make_host_process(), _RecordingWS()
    host._start_frame_task(
        ws, encode_host_frame(HostSetMcpServerEnabledFrame("save", "claude", "docs", False))
    )
    await _drain_frame_tasks(host)
    result = decode_host_frame(ws.sent[-1])
    assert isinstance(result, HostSetMcpServerEnabledResultFrame)
    assert result.status == "failed"
    assert result.error_code == "io"
    assert result.error == "Cannot update disabled MCP servers: io"
    assert path.read_text() == stored


@pytest.mark.parametrize("activation", [None, [], ["claude"], ["claude", "codex"]])
async def test_mcp_activation_launch_frame_to_runner_environment(activation):
    from omnigent.runner.identity import (
        RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR,
        runner_mcp_disabled_servers_active_harnesses,
    )

    frame = decode_host_frame(
        encode_host_frame(
            HostLaunchRunnerFrame(
                "launch",
                "binding",
                "/repo",
                mcp_disabled_servers_active_harnesses=activation,
            )
        )
    )
    env = _build_runner_env(
        {RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR: '["codex"]'},
        server_url="http://localhost",
        runner_id="runner",
        binding_token="binding",
        workspace="/repo",
        parent_pid=1,
        mcp_disabled_servers_active_harnesses=frame.mcp_disabled_servers_active_harnesses,
    )
    assert runner_mcp_disabled_servers_active_harnesses(env) == activation
    assert (RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR in env) is (
        activation is not None
    )


async def test_host_recovery_loop_uses_opt_in_and_current_inventory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.host.frames import HostRecoverSessionsFrame

    host = _make_host_process()
    sent = []
    first, second = asyncio.Event(), asyncio.Event()
    inventory = ["surviving"]

    async def send(ws: object, payload: str) -> None:
        sent.append(decode_host_frame(payload))
        (first if len(sent) == 1 else second).set()

    monkeypatch.setattr(host, "_send_text", send)
    monkeypatch.setattr(host, "_alive_runner_ids", lambda: list(inventory))
    monkeypatch.setattr("omnigent.session_recovery.RECOVERY_RETRY_S", 0)
    host._recover_interrupted_sessions = False
    await host._session_recovery_loop(None)
    assert sent == []
    host._recover_interrupted_sessions = True
    task = asyncio.create_task(host._session_recovery_loop(None))
    try:
        await asyncio.wait_for(first.wait(), timeout=2)
        inventory.clear()
        await asyncio.wait_for(second.wait(), timeout=2)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        _cleanup_host(host)
    assert all(isinstance(frame, HostRecoverSessionsFrame) for frame in sent)
    assert sent[0].runners == ["surviving"]
    assert sent[-1].runners == []
