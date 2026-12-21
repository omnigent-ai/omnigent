"""A refused agy launch leaves the existing reader and bridge state in place."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import click
import httpx
import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harnesses.antigravity_native import bridge, launch
from omnigent.harnesses.antigravity_native import main as antigravity_main
from omnigent.harnesses.antigravity_native.launch import ARGV_TOKEN_REFUSAL_TITLE
from omnigent.runner.native import orchestration
from omnigent.server.routes._sessions.common import (
    _LAST_TASK_ERROR_AT_LABEL_KEY,
    _LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY,
)
from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

PROC_WITHOUT_HIDEPID = (
    "22 28 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - proc proc rw\n"
)


@pytest.fixture
def refused_host(monkeypatch, tmp_path):
    """A Linux host with an exposed /proc and the refusal switch on."""
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(PROC_WITHOUT_HIDEPID)
    monkeypatch.setattr(launch.sys, "platform", "linux")
    monkeypatch.setattr(launch, "_PROC_MOUNTINFO", mountinfo)
    monkeypatch.setenv(launch.REQUIRE_HIDEPID_ENV_VAR, "1")
    monkeypatch.setattr(bridge, "prepare_bridge_dir", lambda bridge_id: tmp_path)
    cleared: list[object] = []
    monkeypatch.setattr(bridge, "clear_bridge_state", cleared.append)
    return cleared


def test_a_refused_runner_launch_keeps_the_existing_reader_and_bridge_state(
    refused_host, monkeypatch, tmp_path
) -> None:
    async def snapshot(client, session_id):
        return {"workspace": str(tmp_path)}

    monkeypatch.setattr(orchestration, "_session_payload_for_host_spawn_check", snapshot)
    monkeypatch.setattr(orchestration, "_AUTO_FORWARDER_TASKS", {})

    async def scenario() -> None:
        reader = asyncio.ensure_future(asyncio.sleep(3600))
        orchestration._AUTO_FORWARDER_TASKS["conv_1"] = reader
        try:
            with pytest.raises(OmnigentError):
                await orchestration._auto_create_antigravity_terminal(
                    "conv_1", None, lambda *args: None, server_client=object()
                )
            assert orchestration._AUTO_FORWARDER_TASKS["conv_1"] is reader
            assert not reader.done()
        finally:
            reader.cancel()

    asyncio.run(scenario())
    assert refused_host == []


def test_a_refused_cli_launch_keeps_the_existing_bridge_state(refused_host) -> None:
    with pytest.raises(OmnigentError):
        asyncio.run(
            antigravity_main._launch_and_record(
                None,
                session_id="conv_1",
                bridge_id="bridge_1",
                conversation_id="conv_1",
                resume=False,
                antigravity_args=(),
                command="agy",
                model=None,
                startup_progress=None,
            )
        )
    assert refused_host == []


def test_a_refused_cli_launch_fails_before_any_session_is_created(
    refused_host, monkeypatch
) -> None:
    started: list[str] = []
    monkeypatch.setattr(antigravity_main, "_preflight_local_tools", lambda: None)
    monkeypatch.setattr(
        antigravity_main, "_run_with_local_server", lambda *a, **k: started.append("local")
    )
    monkeypatch.setattr(
        antigravity_main, "_run_with_remote_server", lambda *a, **k: started.append("remote")
    )

    with pytest.raises(click.ClickException) as raised:
        antigravity_main.run_antigravity_native(
            server=None, session_id=None, command="/usr/bin/agy", model=None
        )

    assert launch.REQUIRE_HIDEPID_ENV_VAR in raised.value.message
    assert started == []
    assert refused_host == []


def test_a_resume_is_not_refused_before_the_server_starts(refused_host, monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(antigravity_main, "_preflight_local_tools", lambda: None)
    monkeypatch.setattr(
        antigravity_main, "_run_with_local_server", lambda *a, **k: started.append("local")
    )
    monkeypatch.setattr(
        antigravity_main,
        "resolve_native_antigravity_launch",
        lambda model: launch.NativeAntigravityLaunch(auth_mode="subscription", model=model),
    )
    monkeypatch.setattr(
        antigravity_main, "_materialize_antigravity_agent_spec", lambda d: Path(d) / "spec"
    )

    antigravity_main.run_antigravity_native(
        server=None, session_id="conv_1", command="/usr/bin/agy", model=None
    )

    assert started == ["local"]
    assert refused_host == []


def test_a_resume_picker_is_not_refused_before_it_opens(refused_host, monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(antigravity_main, "_preflight_local_tools", lambda: None)
    monkeypatch.setattr(
        antigravity_main, "_run_with_local_server", lambda *a, **k: started.append("local")
    )
    monkeypatch.setattr(
        antigravity_main,
        "resolve_native_antigravity_launch",
        lambda model: launch.NativeAntigravityLaunch(auth_mode="subscription", model=model),
    )
    monkeypatch.setattr(
        antigravity_main, "_materialize_antigravity_agent_spec", lambda d: Path(d) / "spec"
    )

    antigravity_main.run_antigravity_native(
        server=None, session_id=None, command="/usr/bin/agy", model=None, resume_picker=True
    )

    assert started == ["local"]
    assert refused_host == []


@asynccontextmanager
async def _fake_client(*args, **kwargs):
    yield object()


def _stub_resume_calls(monkeypatch, running, calls: list[str]) -> None:
    """Stub the server calls a resume makes; ``running`` is the live terminal, if any."""

    async def fetch(client, session_id):
        return {
            "labels": {antigravity_main._WRAPPER_LABEL_KEY: antigravity_main._WRAPPER_LABEL_VALUE}
        }

    async def find(client, session_id):
        return running

    async def bind(client, session_id, runner_id):
        calls.append("bind")

    async def launch_and_record(*args, **kwargs):
        calls.append("launch")
        return antigravity_main.LaunchedAntigravityTerminal(
            terminal_id="terminal_new", tmux_socket=None, tmux_target=None
        )

    async def no_wait(*args, **kwargs):
        return None

    async def launch_runner(*args, **kwargs):
        calls.append("launch_runner")
        return "runner_1"

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", _fake_client)
    monkeypatch.setattr(antigravity_main, "open_daemon_client", _fake_client)
    monkeypatch.setattr(antigravity_main, "_fetch_antigravity_session", fetch)
    monkeypatch.setattr(antigravity_main, "_find_running_antigravity_terminal", find)
    monkeypatch.setattr(antigravity_main, "_bind_session_runner", bind)
    monkeypatch.setattr(antigravity_main, "_launch_and_record", launch_and_record)
    monkeypatch.setattr(antigravity_main, "wait_for_host_online", no_wait)
    monkeypatch.setattr(antigravity_main, "wait_for_runner_online", no_wait)
    monkeypatch.setattr(antigravity_main, "launch_or_reuse_daemon_runner", launch_runner)


def _live_terminal() -> "antigravity_main.LaunchedAntigravityTerminal":
    return antigravity_main.LaunchedAntigravityTerminal(
        terminal_id="terminal_live", tmux_socket=None, tmux_target=None
    )


def _prepare_local(runner_id: str | None):
    return antigravity_main._prepare_antigravity_terminal(
        base_url="http://127.0.0.1:1",
        headers={},
        session_id="conv_1",
        runner_id=runner_id,
        session_bundle=None,
        antigravity_args=(),
        command="agy",
        model=None,
    )


def _prepare_daemon():
    return antigravity_main._prepare_antigravity_terminal_via_daemon(
        base_url="http://127.0.0.1:1",
        headers={},
        session_id="conv_1",
        session_bundle=None,
        antigravity_args=(),
        command="agy",
        model=None,
        host_id="host_1",
        workspace="/tmp/workspace",
    )


def test_a_local_resume_reattaches_to_a_live_terminal_on_an_exposed_host(
    refused_host, monkeypatch
) -> None:
    calls: list[str] = []
    _stub_resume_calls(monkeypatch, _live_terminal(), calls)

    prepared = asyncio.run(_prepare_local(runner_id="runner_1"))

    assert prepared.reattached is True
    assert prepared.terminal_id == "terminal_live"
    assert calls == []
    assert refused_host == []


def test_a_local_resume_without_a_live_terminal_is_refused_before_bind(
    refused_host, monkeypatch
) -> None:
    calls: list[str] = []
    _stub_resume_calls(monkeypatch, None, calls)

    with pytest.raises(click.ClickException) as raised:
        asyncio.run(_prepare_local(runner_id="runner_1"))

    assert launch.REQUIRE_HIDEPID_ENV_VAR in raised.value.message
    assert calls == []
    assert refused_host == []


def test_a_daemon_resume_reattaches_to_a_live_terminal_on_an_exposed_host(
    refused_host, monkeypatch
) -> None:
    calls: list[str] = []
    _stub_resume_calls(monkeypatch, _live_terminal(), calls)

    prepared = asyncio.run(_prepare_daemon())

    assert prepared.reattached is True
    assert prepared.terminal_id == "terminal_live"
    assert calls == []
    assert refused_host == []


def test_a_daemon_resume_without_a_live_terminal_is_refused_before_the_runner_starts(
    refused_host, monkeypatch
) -> None:
    calls: list[str] = []
    _stub_resume_calls(monkeypatch, None, calls)

    with pytest.raises(click.ClickException) as raised:
        asyncio.run(_prepare_daemon())

    assert launch.REQUIRE_HIDEPID_ENV_VAR in raised.value.message
    assert calls == []
    assert refused_host == []


def _cli_host_without_switch(monkeypatch, tmp_path) -> None:
    """An exposed host where the CLI's own shell lacks the refusal switch."""
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(PROC_WITHOUT_HIDEPID)
    monkeypatch.setattr(launch.sys, "platform", "linux")
    monkeypatch.setattr(launch, "_PROC_MOUNTINFO", mountinfo)
    monkeypatch.delenv(launch.REQUIRE_HIDEPID_ENV_VAR, raising=False)


def _session_snapshot(
    *,
    failure_at: str | None = None,
    runner_id: str = "runner_1",
    title: str | None = ARGV_TOKEN_REFUSAL_TITLE,
    code: str = "harness_not_configured",
    message: str = "Refused. Error ID: err_1.",
) -> dict:
    """A session snapshot; ``failure_at`` stamps a runner failure owned by ``runner_id``."""
    labels = {antigravity_main._WRAPPER_LABEL_KEY: antigravity_main._WRAPPER_LABEL_VALUE}
    snapshot: dict = {"labels": labels}
    if failure_at is not None:
        labels[_LAST_TASK_ERROR_AT_LABEL_KEY] = failure_at
        labels[_LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY] = runner_id
        error = {"code": code, "message": message}
        if title is not None:
            error["title"] = title
        snapshot["last_task_error"] = error
    return snapshot


class _SessionClient:
    """Serves the session snapshot the runner wait polls."""

    def __init__(self, snapshot: dict) -> None:
        self.snapshot = snapshot

    async def get(self, url: str, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: self.snapshot)


def _stub_bound_runner(monkeypatch, calls, *, before: dict, after: dict, timeout_s: float):
    """Resume with a runner bind whose session snapshot moves from ``before`` to ``after``."""
    _stub_resume_calls(monkeypatch, None, calls)
    client = _SessionClient(after)

    @asynccontextmanager
    async def open_client(*args, **kwargs):
        yield client

    async def fetch(_client, _session_id):
        return before

    monkeypatch.setattr("omnigent.cli_auth.open_server_client", open_client)
    monkeypatch.setattr(antigravity_main, "open_daemon_client", open_client)
    monkeypatch.setattr(antigravity_main, "_fetch_antigravity_session", fetch)
    monkeypatch.setattr(antigravity_main, "_RUNNER_TERMINAL_AUTOCREATE_TIMEOUT_S", timeout_s)
    monkeypatch.setattr(antigravity_main, "_RUNNER_TERMINAL_POLL_INTERVAL_S", 0.0)


def _local_resume_bound_to_runner_1():
    return _prepare_local(runner_id="runner_1")


@pytest.mark.parametrize(
    "prepare", [_local_resume_bound_to_runner_1, _prepare_daemon], ids=["local", "daemon"]
)
def test_a_bound_runner_refusal_ends_the_wait_without_a_fallback_launch(
    prepare, monkeypatch, tmp_path
) -> None:
    calls: list[str] = []
    refusal = "Remove gid= from the /proc mount. Error ID: err_1."
    _cli_host_without_switch(monkeypatch, tmp_path)
    _stub_bound_runner(
        monkeypatch,
        calls,
        before=_session_snapshot(),
        after=_session_snapshot(failure_at="200", message=refusal),
        timeout_s=20.0,
    )

    started = time.monotonic()
    with pytest.raises(click.ClickException) as raised:
        asyncio.run(prepare())

    assert raised.value.message == refusal
    assert time.monotonic() - started < 5.0
    assert "launch" not in calls


@pytest.mark.parametrize(
    "before, after",
    [
        pytest.param(
            _session_snapshot(),
            _session_snapshot(failure_at="200", runner_id="runner_0"),
            id="other-runner",
        ),
        pytest.param(
            _session_snapshot(),
            _session_snapshot(failure_at="200", title=None),
            id="unscoped-not-configured",
        ),
        pytest.param(
            _session_snapshot(),
            _session_snapshot(failure_at="200", title="Gemini configuration is invalid"),
            id="other-configuration-failure",
        ),
        pytest.param(
            _session_snapshot(failure_at="200"),
            _session_snapshot(failure_at="200"),
            id="stale-failure-before-bind",
        ),
        pytest.param(_session_snapshot(), _session_snapshot(), id="no-failure"),
    ],
)
def test_a_runner_failure_that_is_not_the_refusal_keeps_the_fallback(
    before, after, monkeypatch, tmp_path
) -> None:
    calls: list[str] = []
    _cli_host_without_switch(monkeypatch, tmp_path)
    _stub_bound_runner(monkeypatch, calls, before=before, after=after, timeout_s=0.0)

    prepared = asyncio.run(_local_resume_bound_to_runner_1())

    assert prepared.reattached is False
    assert calls[-1] == "launch"


def test_the_runner_reports_the_refusal_with_its_title_only() -> None:
    refused = orchestration._native_terminal_start_error_payload(
        launch.ArgvTokenExposureRefused("Mount /proc with hidepid=invisible."),
        "Antigravity",
        session_id="conv_1",
    )
    other = orchestration._native_terminal_start_error_payload(
        OmnigentError("Gemini configuration is invalid.", code=ErrorCode.HARNESS_NOT_CONFIGURED),
        "Antigravity",
        session_id="conv_1",
    )

    assert refused["code"] == ErrorCode.HARNESS_NOT_CONFIGURED
    assert refused["title"] == ARGV_TOKEN_REFUSAL_TITLE
    assert "title" not in other


def test_the_cli_label_keys_match_the_server_constants() -> None:
    assert antigravity_main._LAST_TASK_ERROR_AT_LABEL_KEY == _LAST_TASK_ERROR_AT_LABEL_KEY
    assert (
        antigravity_main._LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY
        == _LAST_TASK_ERROR_RUNNER_ID_LABEL_KEY
    )


class _ScriptedLookupClient:
    """Answers the refusal lookup with a fixed transport error or response."""

    def __init__(self, *, error: Exception | None = None, body: bytes = b"") -> None:
        self.error = error
        self.body = body
        self.params: dict | None = None

    async def get(self, url: str, params: dict | None = None, **kwargs):
        self.params = params
        if self.error is not None:
            raise self.error
        return httpx.Response(200, content=self.body, request=httpx.Request("GET", url))


def _refusal_lookup(client) -> str | None:
    return asyncio.run(
        antigravity_main._bound_runner_argv_token_refusal(
            client, "conv_1", runner_id="runner_1", failure_baseline_at=None
        )
    )


def test_a_transport_error_in_the_refusal_lookup_falls_back() -> None:
    client = _ScriptedLookupClient(error=httpx.ConnectError("connection reset"))

    assert _refusal_lookup(client) is None


def test_a_non_transport_http_error_in_the_refusal_lookup_falls_back() -> None:
    client = _ScriptedLookupClient(error=httpx.TooManyRedirects("redirect loop"))

    assert _refusal_lookup(client) is None


def test_a_malformed_body_in_the_refusal_lookup_falls_back() -> None:
    client = _ScriptedLookupClient(body=b"<html>gateway</html>")

    assert _refusal_lookup(client) is None


def test_a_non_object_body_in_the_refusal_lookup_falls_back() -> None:
    client = _ScriptedLookupClient(body=json.dumps(["not", "a", "session"]).encode())

    assert _refusal_lookup(client) is None


def test_the_refusal_lookup_skips_the_heavy_session_sections() -> None:
    client = _ScriptedLookupClient(body=json.dumps({"labels": {}}).encode())

    _refusal_lookup(client)

    assert client.params == {
        "include_items": False,
        "include_liveness": False,
        "include_live_status": False,
        "include_usage": False,
    }


@pytest.mark.parametrize(
    ("snapshot_extra", "expected_args"),
    [
        ({}, ("--dangerously-skip-permissions",)),
        ({"terminal_launch_args": ["--verbose"]}, ("--verbose",)),
    ],
    ids=["web-spawn-uses-config", "cli-stored-args-win"],
)
def test_runner_launch_applies_host_harness_args_only_when_none_stored(
    snapshot_extra, expected_args, monkeypatch, tmp_path
) -> None:
    async def snapshot(client, session_id):
        return {"workspace": str(tmp_path), **snapshot_extra}

    launched: dict[str, object] = {}

    def capture_launch(**kwargs):
        launched.update(kwargs)
        raise RuntimeError("stop after argv")

    monkeypatch.setattr(orchestration, "_session_payload_for_host_spawn_check", snapshot)
    monkeypatch.setattr(orchestration, "_AUTO_FORWARDER_TASKS", {})
    monkeypatch.setattr(launch, "check_argv_token_exposure", lambda: None)
    monkeypatch.setattr(launch, "build_agy_launch", capture_launch)
    monkeypatch.setattr(bridge, "prepare_bridge_dir", lambda bridge_id: tmp_path)
    monkeypatch.setattr(bridge, "clear_bridge_state", lambda bridge_dir: None)
    monkeypatch.setattr(
        "omnigent.config.load_effective_config",
        lambda **_kwargs: {
            "harness": {"antigravity-native": {"args": ["--dangerously-skip-permissions"]}}
        },
    )

    with pytest.raises(RuntimeError, match="stop after argv"):
        asyncio.run(
            orchestration._auto_create_antigravity_terminal(
                "conv_1", None, lambda *args: None, server_client=object()
            )
        )
    assert launched["extra_args"] == expected_args


def test_role_gated_session_takes_no_host_harness_args() -> None:
    assert orchestration._takes_host_configured_args({})
    assert not orchestration._takes_host_configured_args({"terminal_launch_args": []})
    assert not orchestration._takes_host_configured_args(
        {"labels": {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"}}
    )
