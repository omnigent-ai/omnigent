"""Unit tests for the Databricks Sandbox launcher.

The launcher drives the SDK's real ``SandboxAPI``; only the transport beneath
it (``ApiClient.do``) is an in-memory fake that records every request and
models the Sandbox lifecycle. These tests therefore pin the exact wire shapes
the SDK sends for the launcher and how it maps responses and errors.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import click
import pytest
from databricks.sdk.errors import NotFound
from databricks.sdk.service.sandbox import SandboxAPI

from omnigent.host.identity import HOST_ID_ENV_VAR, HOST_NAME_ENV_VAR, HOST_TOKEN_ENV_VAR
from omnigent.onboarding.sandboxes import databricks_sandbox as mod
from omnigent.onboarding.sandboxes.base import (
    SandboxCapabilityError,
    SandboxGoneError,
    render_host_config_write_command,
)
from omnigent.onboarding.sandboxes.databricks_sandbox import DatabricksSandboxLauncher
from omnigent.onboarding.sandboxes.types import RepoWorkspace
from omnigent.util.proxy_bearer import PROXY_BEARER_FILE_ENV_VAR, PROXY_BEARER_SERVER_URL_ENV_VAR

_EXEC_PREFIX = "/api/2.0/sandbox-exec/sandboxes/"


class _FakeApi:
    """In-memory stand-in for ``WorkspaceClient().api_client``."""

    def __init__(self) -> None:
        self._cfg = SimpleNamespace(workspace_id=None)
        self.calls: list[dict[str, Any]] = []
        self.states: dict[str, list[str]] = {}
        self.current_state: dict[str, str] = {}
        self.files: dict[tuple[str, str], bytes] = {}
        self.exec_results: list[dict[str, Any]] = []
        self.errors: dict[tuple[str, str], Exception] = {}

    def set_states(self, sandbox_id: str, *states: str) -> None:
        """Queue the states successive GETs report (the last one sticks)."""
        self.states[sandbox_id] = list(states)

    def do(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        data: Any = None,
    ) -> dict[str, Any]:
        contents = data.read() if data is not None else None
        self.calls.append(
            {
                "method": method,
                "path": path,
                "query": query,
                "body": body,
                "data": contents,
                "stream": data,
            }
        )
        error = self.errors.get((method, path))
        if error is not None:
            raise error
        if method == "POST" and path == "/api/2.0/sandboxes":
            assert query is not None
            sid = query["sandbox_id"]
            self.states.setdefault(sid, ["SANDBOX_STATE_PENDING", "SANDBOX_STATE_RUNNING"])
            return {"name": f"sandboxes/{sid}", "status": {"state": "SANDBOX_STATE_PENDING"}}
        if method == "GET" and path.startswith("/api/2.0/sandboxes/"):
            sid = path.rsplit("/", 1)[1]
            if sid not in self.states:
                raise NotFound(f"Sandbox '{sid}' not found")
            queue = self.states[sid]
            state = queue.pop(0) if len(queue) > 1 else queue[0]
            self.current_state[sid] = state
            return {"name": f"sandboxes/{sid}", "status": {"state": state}}
        if method == "POST" and path.endswith("/start"):
            sid = path.split("/")[-2]
            assert self.current_state[sid] == "SANDBOX_STATE_STOPPED"
            self.set_states(sid, "SANDBOX_STATE_PENDING", "SANDBOX_STATE_RUNNING")
        if method == "PUT" and path.endswith("/content"):
            sid = path.split("/")[-2]
            assert self.current_state[sid] == "SANDBOX_STATE_RUNNING"
            assert query is not None and contents is not None
            self.files[sid, query["path"]] = contents
        if method == "POST" and path.startswith(_EXEC_PREFIX):
            if self.exec_results:
                return self.exec_results.pop(0)
            return {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 0, "stdout": ""}
        return {}

    def exec_calls(self) -> list[dict[str, Any]]:
        return [c for c in self.calls if c["path"].startswith(_EXEC_PREFIX)]


@pytest.fixture(autouse=True)
def _fast_polling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mod, "_STATE_POLL_S", 0.0)


def _launcher(
    api: _FakeApi,
    *,
    launcher_class: type[DatabricksSandboxLauncher] = DatabricksSandboxLauncher,
    **kwargs: Any,
) -> DatabricksSandboxLauncher:
    launcher = launcher_class(**kwargs)
    launcher._client = SimpleNamespace(
        api_client=api,
        sandbox=SandboxAPI(api),
        config=SimpleNamespace(authenticate=lambda: {"Authorization": "Bearer launcher-token"}),
    )
    return launcher


def test_capabilities_declare_managed_resumable_terminable() -> None:
    caps = DatabricksSandboxLauncher().capabilities
    assert caps.managed_launch and caps.resume_stopped and caps.programmatic_terminate
    assert caps.streaming_exec and caps.foreground_exec
    assert not caps.cli_bootstrap and not caps.local_port_forward
    assert DatabricksSandboxLauncher.provider == "databricks"


@pytest.mark.parametrize("source", ["environment", "profile"])
def test_cli_uses_local_sdk_workspace_and_rejects_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Use real SDK config and isolate its external workspace discovery request."""
    from databricks.sdk.oauth import HostMetadata

    for name in list(os.environ):
        if name.startswith("DATABRICKS_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        "databricks.sdk.config.get_host_metadata",
        lambda host, **kwargs: HostMetadata(oidc_endpoint=""),
    )
    host = "https://workspace.example.com"
    if source == "profile":
        (tmp_path / ".databrickscfg").write_text(f"[local]\nhost = {host}\ntoken = test-token\n")
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "local")
    else:
        monkeypatch.setenv("DATABRICKS_HOST", host)
        monkeypatch.setenv("DATABRICKS_TOKEN", "test-token")

    for discovered in (None, host.upper() + "/"):
        config = mod.DatabricksSandboxCliLauncher(workspace_host=discovered)._workspace_config()
        assert config.host == host
        assert config.authenticate() == {"Authorization": "Bearer test-token"}
    launcher = mod.DatabricksSandboxCliLauncher(workspace_host="https://other.example.com")
    with pytest.raises(click.ClickException, match="does not match"):
        launcher._workspace_config()


@pytest.mark.parametrize(
    "image_uri", [None, "containers.example_catalog.example_schema.host_image:7"]
)
@pytest.mark.parametrize("inactivity_timeout_s", [None, 900])
def test_provision_creates_with_prefix_label_and_optional_spec_then_waits(
    image_uri: str | None, inactivity_timeout_s: int | None
) -> None:
    api = _FakeApi()
    launcher = _launcher(
        api,
        sandbox_id_prefix="team",
        inactivity_timeout_s=inactivity_timeout_s,
        image_uri=image_uri,
    )

    sandbox_id = launcher.provision("managed-abc")

    create = api.calls[0]
    assert create["method"] == "POST" and create["path"] == "/api/2.0/sandboxes"
    assert create["query"] == {"sandbox_id": sandbox_id}
    assert sandbox_id.startswith("team-")
    spec = {}
    if inactivity_timeout_s is not None:
        spec["compute"] = {"inactivity_timeout": "900s"}
    if image_uri is not None:
        spec["environment"] = {"image_uri": image_uri}
    expected: dict[str, Any] = {"display_name": "managed-abc"}
    if spec:
        expected["spec"] = spec
    assert create["body"] == expected
    assert [c["method"] for c in api.calls[1:]] == ["GET", "GET"]


@pytest.mark.parametrize("contents", [b"", b"\x00\xff\nfile contents"])
def test_put_uploads_binary_file_and_closes_stream(tmp_path: Path, contents: bytes) -> None:
    local_file = tmp_path / "wheels.tgz"
    local_file.write_bytes(contents)
    api = _FakeApi()
    api.current_state["sb-1"] = "SANDBOX_STATE_RUNNING"

    launcher = _launcher(api)
    assert launcher.capabilities.file_copy
    launcher.put("sb-1", local_file, "/tmp/files/wheels.tgz")

    (upload,) = api.calls
    assert upload["method"] == "PUT"
    assert upload["path"] == "/api/2.0/sandbox-files/sandboxes/sb-1/content"
    assert upload["query"] == {"path": "/tmp/files/wheels.tgz"}
    assert upload["data"] == contents
    assert upload["stream"].closed
    assert not api.exec_calls()


@pytest.mark.parametrize(
    ("destination", "message"),
    [("relative/path", "must be absolute"), ("/tmp/target", "could not upload")],
)
def test_put_rejects_invalid_paths_before_upload(
    tmp_path: Path, destination: str, message: str
) -> None:
    api = _FakeApi()
    with pytest.raises(click.ClickException, match=message):
        _launcher(api).put("sb-1", tmp_path / "missing", destination)
    assert not api.calls


@pytest.mark.parametrize(
    ("error", "expected_error", "message"),
    [
        (NotFound("gone"), SandboxGoneError, "no longer exists"),
        (RuntimeError("permission denied"), click.ClickException, "permission denied"),
    ],
)
def test_put_maps_api_failures_and_closes_stream(
    tmp_path: Path, error: Exception, expected_error: type[Exception], message: str
) -> None:
    local_file = tmp_path / "wheels.tgz"
    local_file.write_bytes(b"payload")
    api = _FakeApi()
    api.errors[("PUT", "/api/2.0/sandbox-files/sandboxes/sb-1/content")] = error

    with pytest.raises(expected_error, match=message):
        _launcher(api).put("sb-1", local_file, "/tmp/target")

    assert api.calls[0]["stream"].closed


@pytest.mark.parametrize("state", ["SANDBOX_STATE_RUNNING", "SANDBOX_STATE_STOPPED"])
def test_cli_attach_makes_existing_sandbox_ready_for_upload(tmp_path: Path, state: str) -> None:
    api = _FakeApi()
    api.set_states("sb-1", state)
    launcher = _launcher(api, launcher_class=mod.DatabricksSandboxCliLauncher)
    local_file = tmp_path / "wheels.tgz"
    local_file.write_bytes(b"payload")

    launcher.attach("sb-1")
    launcher.put("sb-1", local_file, "/tmp/wheels.tgz")

    assert api.files == {("sb-1", "/tmp/wheels.tgz"): b"payload"}
    starts = [call for call in api.calls if call["path"] == "/api/2.0/sandboxes/sb-1/start"]
    assert len(starts) == int(state == "SANDBOX_STATE_STOPPED")
    assert not any(call["path"] == "/api/2.0/sandboxes" for call in api.calls)


def test_cli_wheel_install_uses_local_wheels_and_user_owned_tool_environment(
    tmp_path: Path,
) -> None:
    """Stand in for uv to inspect staged wheels without installing packages."""
    bundle = tmp_path / "my wheels.tgz"
    with tarfile.open(bundle, "w:gz") as archive:
        for package in ("omnigent_client", "omnigent_ui_sdk", "omnigent"):
            wheel = tmp_path / f"{package}-1.0-py3-none-any.whl"
            wheel.write_text(package + "\n")
            archive.add(wheel, arcname=wheel.name)
            wheel.unlink()

    stage_root = tmp_path / "temp space"
    stage_root.mkdir()
    command = mod.DatabricksSandboxCliLauncher().wheel_install_command(str(bundle))
    fake_uv = r"""
    uv() {
        for arg in "$@"; do
            case "$arg" in
                *.whl) cat "$arg" || return 1 ;;
                *) printf '%s\n' "$arg" ;;
            esac
        done > "$HOME/inputs"
    }
    """
    subprocess.run(
        ["sh", "-c", fake_uv + command],
        env={"HOME": str(tmp_path), "TMPDIR": str(stage_root), "PATH": os.defpath},
        check=True,
    )
    assert (tmp_path / "inputs").read_text().splitlines() == [
        "tool",
        "install",
        "--force",
        "--with",
        "omnigent_client",
        "--with",
        "omnigent_ui_sdk",
        "omnigent",
    ]
    assert not list(stage_root.iterdir())


def test_provision_terminates_when_sandbox_never_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    api = _FakeApi()
    monkeypatch.setattr(mod, "_STATE_TIMEOUT_S", 0.0)
    launcher = _launcher(api)
    original = api.do

    def do(method: str, path: str, **kw: Any) -> dict[str, Any]:
        if method == "POST" and path == "/api/2.0/sandboxes":
            api.set_states(kw["query"]["sandbox_id"], "SANDBOX_STATE_PENDING")
        return original(method, path, **kw)

    api.do = do  # type: ignore[method-assign]
    with pytest.raises(click.ClickException, match="did not reach"):
        launcher.provision("managed-abc")
    assert api.calls[-1]["method"] == "DELETE"


def test_provision_keeps_the_original_error_when_cleanup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api = _FakeApi()
    monkeypatch.setattr(mod, "_STATE_TIMEOUT_S", 0.0)
    launcher = _launcher(api)
    original = api.do

    def do(method: str, path: str, **kw: Any) -> dict[str, Any]:
        if method == "POST" and path == "/api/2.0/sandboxes":
            api.set_states(kw["query"]["sandbox_id"], "SANDBOX_STATE_PENDING")
        if method == "DELETE":
            raise RuntimeError("delete failed")
        return original(method, path, **kw)

    api.do = do  # type: ignore[method-assign]
    with pytest.raises(click.ClickException, match="did not reach"):
        launcher.provision("managed-abc")


def test_run_sends_bash_with_home_prelude_timeout_and_envs() -> None:
    api = _FakeApi()
    api.exec_results = [
        {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 0, "stdout": "hi\n"}
    ]
    result = _launcher(api).run("sb-1", "echo hi", envs={"SECRET": "s3cr3t"})

    (call,) = api.exec_calls()
    assert call["path"] == "/api/2.0/sandbox-exec/sandboxes/sb-1/exec-sync"
    body = call["body"]
    assert body["cmd"] == "/bin/bash" and body["args"][0] == "-c"
    assert body["args"][1].startswith(mod._HOME_PRELUDE) and body["args"][1].endswith("echo hi")
    assert body["execution_timeout"] == f"{mod._EXEC_TIMEOUT_S}s"
    assert body["envs"] == {"SECRET": "s3cr3t"}
    assert "s3cr3t" not in " ".join(body["args"])
    assert (result.returncode, result.stdout) == (0, "hi\n")


def test_run_omits_envs_when_none() -> None:
    api = _FakeApi()
    _launcher(api).run("sb-1", "true")
    assert "envs" not in api.exec_calls()[0]["body"]


@pytest.mark.parametrize(
    ("response", "returncode", "stderr_note"),
    [
        ({"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 5}, 5, None),
        ({"status": "EXECUTE_COMMAND_STATUS_TIMED_OUT"}, 124, "timed out"),
        ({"status": "EXECUTE_COMMAND_STATUS_FAILED"}, 1, None),
        # A status this SDK does not know, or none at all, must not read as success.
        ({"status": "EXECUTE_COMMAND_STATUS_START_FAILED"}, 1, None),
        ({}, 1, None),
        (
            {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 0, "truncated": True},
            0,
            "truncated",
        ),
    ],
)
def test_run_maps_exec_status(
    response: dict[str, Any], returncode: int, stderr_note: str | None
) -> None:
    api = _FakeApi()
    api.exec_results = [response]
    result = _launcher(api).run("sb-1", "cmd", check=False)
    assert result.returncode == returncode
    if stderr_note:
        assert stderr_note in result.stderr


def test_run_check_raises_with_detail() -> None:
    api = _FakeApi()
    api.exec_results = [
        {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 2, "stderr": "boom"}
    ]
    with pytest.raises(click.ClickException, match=r"exit 2.*boom"):
        _launcher(api).run("sb-1", "false")


def test_run_on_missing_sandbox_raises_gone() -> None:
    api = _FakeApi()
    api.errors[("POST", f"{_EXEC_PREFIX}sb-x/exec-sync")] = NotFound("gone")
    with pytest.raises(SandboxGoneError):
        _launcher(api).run("sb-x", "true")


def test_resume_running_is_a_no_op() -> None:
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_RUNNING")
    _launcher(api).resume("sb-1")
    assert [c["method"] for c in api.calls] == ["GET"]
    assert not any(c["path"].endswith("/start") for c in api.calls)


def test_resume_stopping_waits_for_stopped_then_starts() -> None:
    api = _FakeApi()
    api.set_states(
        "sb-1",
        "SANDBOX_STATE_STOPPING",
        "SANDBOX_STATE_STOPPING",
        "SANDBOX_STATE_STOPPED",
    )
    _launcher(api).resume("sb-1")
    starts = [c for c in api.calls if c["path"] == "/api/2.0/sandboxes/sb-1/start"]
    assert len(starts) == 1 and starts[0]["method"] == "POST"


def test_resume_tolerates_concurrent_start() -> None:
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_STOPPED", "SANDBOX_STATE_RUNNING")
    api.errors[("POST", "/api/2.0/sandboxes/sb-1/start")] = RuntimeError(
        "Sandbox 'sb-1' is already active (state: RUNNING)"
    )
    _launcher(api).resume("sb-1")


@pytest.mark.parametrize("cli", [False, True], ids=["resume", "attach"])
def test_missing_sandbox_raises_gone(cli: bool) -> None:
    api = _FakeApi()
    with pytest.raises(SandboxGoneError, match="no longer exists"):
        if cli:
            _launcher(api, launcher_class=mod.DatabricksSandboxCliLauncher).attach("sb-missing")
        else:
            _launcher(api).resume("sb-missing")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("SANDBOX_STATE_RUNNING", True),
        ("SANDBOX_STATE_STOPPED", False),
        ("SANDBOX_STATE_STOPPING", False),
        ("SANDBOX_STATE_PENDING", True),
        ("SANDBOX_STATE_SOMETHING_NEW", None),
    ],
)
def test_is_running_maps_states(state: str, expected: bool | None) -> None:
    api = _FakeApi()
    api.set_states("sb-1", state)
    assert _launcher(api).is_running("sb-1") is expected


def test_is_running_missing_is_false() -> None:
    assert _launcher(_FakeApi()).is_running("sb-missing") is False


def test_terminate_is_idempotent_and_surfaces_other_errors() -> None:
    api = _FakeApi()
    launcher = _launcher(api)
    api.errors[("DELETE", "/api/2.0/sandboxes/sb-1")] = NotFound("gone")
    launcher.terminate("sb-1")
    api.errors[("DELETE", "/api/2.0/sandboxes/sb-1")] = RuntimeError("permission denied")
    with pytest.raises(click.ClickException, match="permission denied"):
        launcher.terminate("sb-1")


def test_keep_alive_without_proxy_bearer_still_runs_a_command() -> None:
    """Any exec resets the platform's idle timer while the session is live."""
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_RUNNING")
    assert _launcher(api).keep_alive("sb-1") is True
    (call,) = api.exec_calls()
    assert call["body"]["args"][1].endswith("true")


def test_keep_alive_refreshes_bearer_via_envs_only_when_running() -> None:
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_RUNNING")
    api.exec_results = [
        {
            "status": "EXECUTE_COMMAND_STATUS_COMPLETED",
            "exit_code": 0,
            "stdout": "/home/u/.omnigent/proxy-bearer",
        }
    ]
    assert _launcher(api, proxy_bearer=True).keep_alive("sb-1") is True
    (call,) = api.exec_calls()
    assert call["body"]["envs"] == {"OMNIGENT_PROXY_BEARER_VALUE": "launcher-token"}
    assert "launcher-token" not in " ".join(call["body"]["args"])
    assert "umask 077" in call["body"]["args"][1]


def test_keep_alive_soft_fails_when_the_bearer_write_fails() -> None:
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_RUNNING")
    api.exec_results = [
        {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 1, "stderr": "disk full"}
    ]
    assert _launcher(api, proxy_bearer=True).keep_alive("sb-1") is False


def test_keep_alive_soft_fails_without_writing_when_no_bearer_can_be_minted() -> None:
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_RUNNING")
    launcher = _launcher(api, proxy_bearer=True)
    launcher._client.config = SimpleNamespace(authenticate=dict)
    assert launcher.keep_alive("sb-1") is False
    assert api.exec_calls() == []


def test_keep_alive_never_execs_into_a_stopped_sandbox() -> None:
    """exec-sync auto-starts a stopped sandbox; keepalive must not wake it."""
    api = _FakeApi()
    api.set_states("sb-1", "SANDBOX_STATE_STOPPED")
    assert _launcher(api, proxy_bearer=True).keep_alive("sb-1") is None
    assert api.exec_calls() == []


def _stdout(text: str) -> dict[str, Any]:
    return {"status": "EXECUTE_COMMAND_STATUS_COMPLETED", "exit_code": 0, "stdout": text}


def test_start_host_bootstraps_and_launches_with_secrets_in_envs() -> None:
    api = _FakeApi()
    api.exec_results = [
        _stdout("/home/u"),
        _stdout("launched\n"),  # detached host launch
    ]
    launcher = _launcher(api, proxy_bearer=True, bootstrap_command="echo bootstrap")
    stages: list[str] = []

    workspace = launcher.start_host(
        "sb-1",
        token="launch-token",
        host_id="host-1",
        host_name="managed-host-1",
        server_url="https://omnigent.example.com",
        host_config={},
        on_stage=stages.append,
    )

    assert workspace == "/home/u/workspace"
    calls = api.exec_calls()
    # A fresh sandbox has no host to stop, so the settle pause follows a kill only.
    prepare, _launch = calls
    script = prepare["body"]["args"][1]
    steps = [
        "pgrep -f '[o]mnigent host'",
        '[ -z "$stopped" ] || sleep 1',
        'mv -f "$HOME/.omnigent/proxy-bearer.tmp" "$HOME/.omnigent/proxy-bearer"',
        "unset OMNIGENT_PROXY_BEARER_VALUE; echo bootstrap",
        render_host_config_write_command({}),
        'printf %s "$HOME"',
    ]
    positions = [script.index(step) for step in steps]
    assert positions == sorted(positions)
    assert prepare["body"]["envs"] == {"OMNIGENT_PROXY_BEARER_VALUE": "launcher-token"}
    launch = calls[-1]["body"]
    assert "setsid nohup" in launch["args"][1] and "omnigent host --server" in launch["args"][1]
    assert launch["envs"] == {
        HOST_TOKEN_ENV_VAR: "launch-token",
        HOST_ID_ENV_VAR: "host-1",
        HOST_NAME_ENV_VAR: "managed-host-1",
        PROXY_BEARER_FILE_ENV_VAR: "/home/u/.omnigent/proxy-bearer",
        PROXY_BEARER_SERVER_URL_ENV_VAR: "https://omnigent.example.com",
    }
    for call in calls:
        argv = " ".join(call["body"]["args"])
        assert "launch-token" not in argv and "launcher-token" not in argv
    assert "starting" in stages


def test_start_host_starts_a_waiting_host_before_cloning() -> None:
    """A host that can wait starts first, and is told to dial once the repos are cloned."""
    api = _FakeApi()
    api.exec_results = [
        _stdout("/home/u\nhost-waits-for-workspace"),  # prepare exec + host capability
        _stdout("launched\n"),  # detached host launch
        _stdout(""),  # git clone
        _stdout(""),  # open the dial gate
    ]
    stages: list[str] = []

    workspace = _launcher(api).start_host(
        "sb-1",
        token="launch-token",
        host_id="host-1",
        host_name="managed-host-1",
        server_url="https://omnigent.example.com",
        repos=[RepoWorkspace(url="https://github.com/org/repo", branch=None, repo_name="repo")],
        on_stage=stages.append,
    )

    assert workspace == "/home/u/workspace/repo"
    commands = [call["body"]["args"][1] for call in api.exec_calls()]
    gate = api.exec_calls()[1]["body"]["envs"]["OMNIGENT_HOST_DIAL_GATE"]
    assert "omnigent host --server" in commands[1]
    assert "git clone" in commands[2]
    assert commands[3].endswith(f"touch {gate}")
    assert len(commands) == 4
    assert stages == ["cloning", "starting"]


def test_prepare_exec_runs_its_steps_in_order_and_stops_at_a_failure(tmp_path: Path) -> None:
    """In a real shell: each step runs alone, in order, and a failed one ends the exec.

    The exec's script mentions a host, so a process search finds its own shells
    beside the previous host; only the previous host may be stopped.
    """
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    previous_host = subprocess.Popen(["sleep", "60"])
    (bin_dir / "pgrep").write_text(
        '#!/bin/sh\nps -o ppid= -p "$PPID"; '
        f"cat {tmp_path}/wrapper.pid; echo {previous_host.pid}\n"
    )
    (bin_dir / "python3").write_text(f"#!/bin/sh\necho config >> {home}/steps\n")
    for stub in bin_dir.iterdir():
        stub.chmod(0o755)

    def _prepare(bootstrap: str) -> subprocess.CompletedProcess[str]:
        api = _FakeApi()
        api.exec_results = [_stdout(str(home)), _stdout("launched\n")]
        _launcher(api, proxy_bearer=True, bootstrap_command=bootstrap).start_host(
            "sb-1",
            token="launch-token",
            host_id="host-1",
            host_name="managed-host-1",
            server_url="https://omnigent.example.com",
        )
        body = api.exec_calls()[0]["body"]
        wrapper = f'echo $$ > {tmp_path}/wrapper.pid; bash -c "$1"; exit $?'
        return subprocess.run(
            ["sh", "-c", wrapper, "sh", body["args"][1]],
            capture_output=True,
            text=True,
            env={"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin", **body["envs"]},
            check=False,
        )

    try:
        done = _prepare(
            'echo "bootstrap:${OMNIGENT_PROXY_BEARER_VALUE:-unset}" >> "$HOME/steps"; '
            "cd /; echo noise; : omnigent host; exit 0"
        )
        assert previous_host.wait(timeout=5) == -signal.SIGTERM
    finally:
        previous_host.kill()
    assert (done.returncode, done.stdout) == (0, str(home))
    assert (home / "steps").read_text() == "bootstrap:unset\nconfig\n"
    assert (home / ".omnigent" / "proxy-bearer").read_text() == "launcher-token"
    assert (home / "workspace").is_dir()

    (home / "steps").unlink()
    failed = _prepare("echo broken >&2; exit 3")
    assert failed.returncode == 3 and "broken" in failed.stderr
    assert not (home / "steps").exists()


def test_start_host_without_proxy_bearer_sets_no_bearer_env() -> None:
    api = _FakeApi()
    api.exec_results = [_stdout("/home/u"), _stdout("launched\n")]
    _launcher(api).start_host(
        "sb-1",
        token="launch-token",
        host_id="host-1",
        host_name="managed-host-1",
        server_url="https://omnigent.example.com",
    )
    launch = api.exec_calls()[-1]["body"]
    assert PROXY_BEARER_FILE_ENV_VAR not in launch["envs"]
    assert PROXY_BEARER_SERVER_URL_ENV_VAR not in launch["envs"]
    assert not any("proxy-bearer" in " ".join(c["body"]["args"]) for c in api.exec_calls())


def test_host_launch_logs_under_home_and_holds_a_lock() -> None:
    """$HOME survives a stop; the lock makes a replayed launch exit, not double-start."""
    api = _FakeApi()
    api.exec_results = [_stdout("/home/u")]  # the prepare exec's $HOME
    _launcher(api).start_host(
        "sb-1",
        token="launch-token",
        host_id="host-1",
        host_name="managed-host-1",
        server_url="https://omnigent.example.com",
    )
    launch = api.exec_calls()[-1]["body"]["args"][1]
    assert 'mkdir -p "$HOME/.omnigent";' in launch
    assert 'setsid nohup flock -n "$HOME/.omnigent/host.lock" sh -c ' in launch
    assert '>> "$HOME/.omnigent/host.log"' in launch


@pytest.mark.parametrize(
    ("missing", "operation", "args"),
    [
        ("service", "prepare", ()),
        ("service", "is_running", ("sb-1",)),
        ("service", "resume", ("sb-1",)),
        ("service", "run", ("sb-1", "true")),
        ("upload_file", "prepare", ()),
        ("upload_file", "is_running", ("sb-1",)),
    ],
)
def test_incompatible_sandbox_sdk_asks_for_an_upgrade(
    monkeypatch: pytest.MonkeyPatch, missing: str, operation: str, args: tuple[str, ...]
) -> None:
    import databricks.sdk.service

    if missing == "service":
        monkeypatch.delattr(databricks.sdk.service, "sandbox")
        monkeypatch.setitem(sys.modules, "databricks.sdk.service.sandbox", None)
    else:
        monkeypatch.delattr(SandboxAPI, "upload_file")
    with pytest.raises(click.ClickException, match=r"databricks-sdk\[sandbox\]>=0\.159"):
        getattr(DatabricksSandboxLauncher(), operation)(*args)


# ── Streaming exec ──────────────────────────────────────────────────────────


class _FakeCommand:
    """Stand-in for the SDK's ``CommandProcess``: lines, a pid, an exit code."""

    def __init__(self, lines: list[str], *, exit_code: int | None = 0) -> None:
        self.stdout = iter(lines)
        self.pid = 4242
        self.exit_code = exit_code
        self.closed = 0

    def wait(self) -> int:
        assert self.exit_code is not None
        return self.exit_code

    def close(self) -> None:
        self.closed += 1


def _streaming(api: _FakeApi, command: _FakeCommand | Exception) -> tuple[Any, list[dict]]:
    launcher = _launcher(api)
    started: list[dict[str, Any]] = []

    def execute_command(name: str, cmd: str, **kwargs: Any) -> _FakeCommand:
        started.append({"name": name, "cmd": cmd, **kwargs})
        if isinstance(command, Exception):
            raise command
        return command

    launcher._client.sandbox.execute_command = execute_command
    return launcher, started


def test_stream_exec_streams_merged_output_and_exit_code() -> None:
    from databricks.sdk.mixins.sandbox import StreamMode

    api = _FakeApi()
    command = _FakeCommand(["Visit https://login\n", "done\n"], exit_code=3)
    launcher, started = _streaming(api, command)

    process = launcher.stream_exec("sb-1", "omnigent login https://srv")
    assert list(process.lines) == ["Visit https://login\n", "done\n"]
    assert process.wait() == 3
    process.close()

    (call,) = started
    assert call["name"] == "sandboxes/sb-1"
    assert call["args"][1].endswith("omnigent login https://srv")
    assert call["stderr"] is StreamMode.STDOUT
    assert command.closed == 1
    assert api.exec_calls() == []  # finished: nothing to kill


def test_stream_exec_close_stops_a_running_command_once() -> None:
    api = _FakeApi()
    command = _FakeCommand([], exit_code=None)
    launcher, _ = _streaming(api, command)

    process = launcher.stream_exec("sb-1", "sleep 600")
    process.close()
    process.close()

    (kill,) = api.exec_calls()
    assert kill["body"]["args"][1].endswith("pkill -TERM -P 4242; kill -TERM 4242")
    assert command.closed == 1


def test_stream_exec_close_drops_the_stream_when_the_kill_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    command = _FakeCommand([], exit_code=None)
    launcher, _ = _streaming(_FakeApi(), command)

    def _failing_kill(sandbox_id: str, pid: int) -> None:
        raise click.ClickException("owner disconnected")

    launcher._kill_tree = _failing_kill
    process = launcher.stream_exec("sb-1", "sleep 600")
    process.close()
    process.close()

    assert command.closed == 1
    assert "owner disconnected" in caplog.text


def test_stream_exec_refuses_a_pty() -> None:
    launcher, started = _streaming(_FakeApi(), _FakeCommand([]))
    with pytest.raises(SandboxCapabilityError):
        launcher.stream_exec("sb-1", "omnigent login https://srv", pty=True)
    assert started == []


class _GrpcNotFound(Exception):
    """Shape of a ``grpc.RpcError`` for a missing sandbox."""

    def code(self) -> Any:
        return SimpleNamespace(name="NOT_FOUND")


@pytest.mark.parametrize("error", [NotFound("gone"), _GrpcNotFound()], ids=["rest", "grpc"])
def test_stream_exec_on_missing_sandbox_raises_gone(error: Exception) -> None:
    launcher, _ = _streaming(_FakeApi(), error)
    with pytest.raises(SandboxGoneError):
        launcher.stream_exec("sb-1", "true")


def test_exec_foreground_echoes_output_and_returns_the_exit_code(
    capsys: pytest.CaptureFixture[str],
) -> None:
    launcher, started = _streaming(_FakeApi(), _FakeCommand(["host up\n"], exit_code=0))

    assert launcher.exec_foreground("sb-1", "omnigent host --server https://srv") == 0

    assert "host up" in capsys.readouterr().out
    (call,) = started
    assert call["args"][1].endswith("exec omnigent host --server https://srv")
    assert call["envs"] == {"TERM": "xterm-256color"}


def test_exec_foreground_ctrl_c_stops_the_remote_command() -> None:
    api = _FakeApi()
    command = _FakeCommand([], exit_code=None)

    def interrupted() -> Any:
        raise KeyboardInterrupt
        yield

    command.stdout = interrupted()
    launcher, _ = _streaming(api, command)

    with pytest.raises(KeyboardInterrupt):
        launcher.exec_foreground("sb-1", "omnigent host --server https://srv")

    (kill,) = api.exec_calls()
    assert "kill -TERM 4242" in kill["body"]["args"][1]


def test_workspace_client_tags_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    import databricks.sdk
    import databricks.sdk.config

    from omnigent.version import VERSION

    captured: dict[str, Any] = {"extra": []}

    class _Cfg:
        def __init__(self, **kwargs: Any) -> None:
            captured["init"] = kwargs

        def with_user_agent_extra(self, key: str, value: str) -> _Cfg:
            captured["extra"].append((key, value))
            return self

    class _WorkspaceClient:
        def __init__(self, *, config: Any) -> None:
            captured["config"] = config

    monkeypatch.setattr(mod, "_sandbox_sdk", lambda: None)
    monkeypatch.setattr(databricks.sdk, "WorkspaceClient", _WorkspaceClient)
    monkeypatch.setattr(databricks.sdk.config, "Config", _Cfg)

    launcher = DatabricksSandboxLauncher()
    launcher.bind_owner_credential(
        lambda: {"token": "tok", "workspace_host": "https://example.cloud.databricks.com"}
    )
    launcher._workspace_client()

    assert ("omnigent-oss", VERSION) in captured["extra"]
    assert captured["config"] is not None
