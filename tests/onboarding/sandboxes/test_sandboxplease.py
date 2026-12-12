"""Tests for :mod:`omnigent.onboarding.sandboxes.sandboxplease`."""

from __future__ import annotations

import sys
import types
from dataclasses import dataclass, field
from pathlib import Path

import click
import pytest

from omnigent.onboarding.sandboxes.base import DEFAULT_HOST_IMAGE, SandboxCapabilityError
from omnigent.onboarding.sandboxes.sandboxplease import (
    MAX_LIFETIME_ENV_VAR,
    REQUEST_TIMEOUT_S,
    SANDBOX_ENV_PASSTHROUGH_ENV_VAR,
    SANDBOX_ENV_VAR,
    TEMPLATE_ENV_VAR,
    SandboxPleaseSandboxLauncher,
    managed_token_ttl_s,
    resolve_max_lifetime_s,
)

# ── Fake sandboxplease SDK ──────────────────────────────────
#
# The SDK is an optional dependency, so these stubs are injected via
# sys.modules and resolve the launcher's function-local imports.


class _SandboxPleaseError(Exception):
    pass


class _NotFoundError(_SandboxPleaseError):
    pass


class _SandboxEndedError(_SandboxPleaseError):
    pass


@dataclass
class _ExecResult:
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0


@dataclass
class _State:
    create_calls: list[tuple[str, dict]] = field(default_factory=list)
    get_calls: list[str] = field(default_factory=list)
    exec_calls: list[str] = field(default_factory=list)
    written: list[tuple[str, bytes]] = field(default_factory=list)
    killed: list[str] = field(default_factory=list)
    exec_result: _ExecResult = field(default_factory=_ExecResult)
    exec_raises: BaseException | None = None
    create_raises: BaseException | None = None
    get_raises: BaseException | None = None
    kill_raises: BaseException | None = None
    status: str = "running"
    client_kwargs: dict = field(default_factory=dict)


class _FakeFiles:
    def __init__(self, state: _State) -> None:
        self._state = state

    def write(self, path: str, content: bytes) -> None:
        self._state.written.append((path, content))


class _FakeSandbox:
    def __init__(self, state: _State, sandbox_id: str) -> None:
        self._state = state
        self.id = sandbox_id
        self.provider = "e2b"
        self.status = state.status
        self.files = _FakeFiles(state)

    def exec(self, cmd: str, *, on_stdout=None, on_stderr=None) -> _ExecResult:
        self._state.exec_calls.append(cmd)
        result = self._state.exec_result
        if on_stdout is not None and result.stdout:
            on_stdout(result.stdout)
        if on_stderr is not None and result.stderr:
            on_stderr(result.stderr)
        if self._state.exec_raises is not None:
            raise self._state.exec_raises
        return result

    def kill(self) -> None:
        if self._state.kill_raises is not None:
            raise self._state.kill_raises
        self._state.killed.append(self.id)


class _FakeSandboxes:
    def __init__(self, state: _State) -> None:
        self._state = state

    def create(self, sandbox: str = "auto", **kwargs) -> _FakeSandbox:
        self._state.create_calls.append((sandbox, kwargs))
        if self._state.create_raises is not None:
            raise self._state.create_raises
        return _FakeSandbox(self._state, "sbx_new")

    def get(self, sandbox_id: str) -> _FakeSandbox:
        self._state.get_calls.append(sandbox_id)
        if self._state.get_raises is not None:
            raise self._state.get_raises
        return _FakeSandbox(self._state, sandbox_id)


@pytest.fixture()
def sdk(monkeypatch: pytest.MonkeyPatch) -> _State:
    state = _State()

    class _FakeClient:
        def __init__(self, **kwargs: object) -> None:
            state.client_kwargs = kwargs
            self.sandboxes = _FakeSandboxes(state)

    mod = types.ModuleType("sandboxplease")
    mod.SandboxPlease = _FakeClient  # type: ignore[attr-defined]
    mod.SandboxPleaseError = _SandboxPleaseError  # type: ignore[attr-defined]
    mod.NotFoundError = _NotFoundError  # type: ignore[attr-defined]
    mod.SandboxEndedError = _SandboxEndedError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sandboxplease", mod)
    monkeypatch.setenv("SANDBOXPLEASE_API_KEY", "test-key")
    for name in (TEMPLATE_ENV_VAR, SANDBOX_ENV_VAR, SANDBOX_ENV_PASSTHROUGH_ENV_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(MAX_LIFETIME_ENV_VAR, raising=False)
    return state


# ── prepare ─────────────────────────────────────────────────


def test_prepare_requires_api_key(sdk: _State, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SANDBOXPLEASE_API_KEY")
    with pytest.raises(click.ClickException, match="SANDBOXPLEASE_API_KEY"):
        SandboxPleaseSandboxLauncher().prepare()


def test_prepare_raises_install_hint_when_sdk_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "sandboxplease", None)
    monkeypatch.setenv("SANDBOXPLEASE_API_KEY", "k")
    with pytest.raises(click.ClickException, match=r"pip install 'omnigent\[sandboxplease\]'"):
        SandboxPleaseSandboxLauncher().prepare()


# ── provision ───────────────────────────────────────────────


def test_provision_defaults_to_auto_routing_and_host_image(sdk: _State) -> None:
    sandbox_id = SandboxPleaseSandboxLauncher().provision("managed-1")

    assert sandbox_id == "sbx_new"
    sandbox, kwargs = sdk.create_calls[0]
    assert sandbox == "auto"
    assert kwargs == {
        "template": DEFAULT_HOST_IMAGE,
        "timeout": 24 * 3600,
        "env": None,
        "provider": None,
    }


def test_client_waits_for_a_cold_image_boot(sdk: _State) -> None:
    SandboxPleaseSandboxLauncher().provision("x")
    assert sdk.client_kwargs == {"timeout": REQUEST_TIMEOUT_S}
    assert REQUEST_TIMEOUT_S >= 300


def test_provision_passes_configured_routing(sdk: _State, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    launcher = SandboxPleaseSandboxLauncher(
        template="sandboxplease/base",
        env=["OPENAI_API_KEY"],
        sandbox="e2b/large",
        provider={"only": ["e2b"], "allow_fallbacks": False},
    )
    launcher.provision("managed-1")

    sandbox, kwargs = sdk.create_calls[0]
    assert sandbox == "e2b/large"
    assert kwargs["template"] == "sandboxplease/base"
    assert kwargs["env"] == {"OPENAI_API_KEY": "sk-test"}
    assert kwargs["provider"] == {"only": ["e2b"], "allow_fallbacks": False}


def test_provision_reads_cli_env_vars(sdk: _State, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(TEMPLATE_ENV_VAR, "ghcr.io/me/host:1")
    monkeypatch.setenv(SANDBOX_ENV_VAR, "blaxel")
    monkeypatch.setenv(SANDBOX_ENV_PASSTHROUGH_ENV_VAR, "GIT_TOKEN")
    monkeypatch.setenv("GIT_TOKEN", "t")
    monkeypatch.setenv(MAX_LIFETIME_ENV_VAR, "900")
    SandboxPleaseSandboxLauncher().provision("x")

    sandbox, kwargs = sdk.create_calls[0]
    assert sandbox == "blaxel"
    assert kwargs["template"] == "ghcr.io/me/host:1"
    assert kwargs["env"] == {"GIT_TOKEN": "t"}
    assert kwargs["timeout"] == 900


def test_provision_missing_passthrough_var_fails_loud(sdk: _State) -> None:
    with pytest.raises(click.ClickException, match="NOT_SET_ANYWHERE"):
        SandboxPleaseSandboxLauncher(env=["NOT_SET_ANYWHERE"]).provision("x")
    assert sdk.create_calls == []


def test_provision_surfaces_sdk_error(sdk: _State) -> None:
    sdk.create_raises = _SandboxPleaseError("[no_eligible_provider] nothing fits")
    with pytest.raises(click.ClickException, match="no_eligible_provider"):
        SandboxPleaseSandboxLauncher().provision("x")


def test_lifetime_env_override_must_be_numeric(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_LIFETIME_ENV_VAR, "soon")
    with pytest.raises(click.ClickException, match=MAX_LIFETIME_ENV_VAR):
        resolve_max_lifetime_s()


def test_managed_token_outlives_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(MAX_LIFETIME_ENV_VAR, "3600")
    assert managed_token_ttl_s() > 3600


# ── run / put / attach / terminate ──────────────────────────


def test_run_wraps_in_login_bash_and_returns_streams(sdk: _State) -> None:
    sdk.exec_result = _ExecResult(stdout="out\n", stderr="err\n", exit_code=0)
    result = SandboxPleaseSandboxLauncher().run("sbx_1", "echo 'a b'")

    assert sdk.exec_calls == ["bash -lc 'echo '\"'\"'a b'\"'\"''"]
    assert (result.returncode, result.stdout, result.stderr) == (0, "out\n", "err\n")


def test_run_nonzero_exit_raises_only_when_checked(sdk: _State) -> None:
    sdk.exec_result = _ExecResult(stderr="boom", exit_code=3)
    launcher = SandboxPleaseSandboxLauncher()

    assert launcher.run("sbx_1", "false", check=False).returncode == 3
    with pytest.raises(click.ClickException, match="exit 3"):
        launcher.run("sbx_1", "false")


def test_run_transport_error_is_click_error(sdk: _State) -> None:
    sdk.exec_raises = _SandboxPleaseError("[sandbox_ended] gone")
    with pytest.raises(click.ClickException, match="sandbox_ended"):
        SandboxPleaseSandboxLauncher().run("sbx_1", "true")


def test_handle_is_fetched_once_and_reused_after_provision(sdk: _State) -> None:
    launcher = SandboxPleaseSandboxLauncher()
    launcher.run("sbx_1", "a")
    launcher.run("sbx_1", "b")
    created = launcher.provision("x")
    launcher.run(created, "c")

    assert sdk.get_calls == ["sbx_1"]


def test_put_writes_file_bytes(sdk: _State, tmp_path: Path) -> None:
    local = tmp_path / "wheels.tgz"
    local.write_bytes(b"\x00payload")
    SandboxPleaseSandboxLauncher().put("sbx_1", local, "/tmp/oa-wheels.tgz")

    assert sdk.written == [("/tmp/oa-wheels.tgz", b"\x00payload")]


def test_attach_rejects_ended_sandbox(sdk: _State) -> None:
    sdk.status = "killed"
    with pytest.raises(click.ClickException, match="is killed"):
        SandboxPleaseSandboxLauncher().attach("sbx_1")


def test_attach_missing_sandbox_points_at_create(sdk: _State) -> None:
    sdk.get_raises = _NotFoundError("[not_found] no such sandbox")
    with pytest.raises(click.ClickException, match="sandbox create --provider sandboxplease"):
        SandboxPleaseSandboxLauncher().attach("sbx_gone")


@pytest.mark.parametrize(
    ("status", "get_raises", "expected"),
    [
        ("running", None, True),
        ("paused", None, False),
        ("running", _NotFoundError("gone"), False),
        ("running", _SandboxPleaseError("[rate_limited] slow down"), None),
    ],
)
def test_is_running_reports_status(
    sdk: _State, status: str, get_raises: BaseException | None, expected: bool | None
) -> None:
    sdk.status = status
    sdk.get_raises = get_raises
    assert SandboxPleaseSandboxLauncher().is_running("sbx_1") is expected


def test_terminate_kills_and_tolerates_gone_sandbox(sdk: _State) -> None:
    launcher = SandboxPleaseSandboxLauncher()
    launcher.terminate("sbx_1")
    sdk.kill_raises = _SandboxEndedError("[sandbox_ended] already ended")
    launcher.terminate("sbx_2")
    sdk.get_raises = _NotFoundError("[not_found]")
    launcher.terminate("sbx_3")

    assert sdk.killed == ["sbx_1"]


# ── streaming ───────────────────────────────────────────────


def test_stream_exec_combines_output_and_returns_exit_code(sdk: _State) -> None:
    sdk.exec_result = _ExecResult(stdout="one\ntwo", stderr="warn\n", exit_code=5)
    process = SandboxPleaseSandboxLauncher().stream_exec("sbx_1", "make")

    assert list(process.lines) == ["one\n", "two", "\n", "warn\n"]
    assert process.lines is process.lines
    assert process.wait() == 5


def test_stream_exec_wait_surfaces_transport_error(sdk: _State) -> None:
    sdk.exec_raises = _SandboxPleaseError("[provider_error] exec failed")
    process = SandboxPleaseSandboxLauncher().stream_exec("sbx_1", "make")

    assert list(process.lines) == []
    with pytest.raises(click.ClickException, match="exec failed"):
        process.wait()


def test_exec_foreground_echoes_output_and_records_pid(
    sdk: _State, capsys: pytest.CaptureFixture[str]
) -> None:
    sdk.exec_result = _ExecResult(stdout="host up\n", exit_code=0)
    assert SandboxPleaseSandboxLauncher().exec_foreground("sbx_1", "omnigent host") == 0

    assert "host up" in capsys.readouterr().out
    assert "echo $$ >" in sdk.exec_calls[0]
    assert "exec omnigent host" in sdk.exec_calls[0]


def test_exec_foreground_kills_recorded_pid_on_interrupt(
    sdk: _State, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Interrupting:
        @property
        def lines(self):
            raise KeyboardInterrupt

        def wait(self) -> int:
            return 0

        def close(self) -> None:
            pass

    monkeypatch.setattr(
        SandboxPleaseSandboxLauncher,
        "stream_exec",
        lambda self, sid, cmd, *, pty=False: _Interrupting(),
    )
    with pytest.raises(KeyboardInterrupt):
        SandboxPleaseSandboxLauncher().exec_foreground("sbx_1", "omnigent host")

    assert len(sdk.exec_calls) == 1
    assert "kill" in sdk.exec_calls[0]


# ── capability surface ──────────────────────────────────────


def test_capability_surface() -> None:
    launcher = SandboxPleaseSandboxLauncher()
    capabilities = launcher.capabilities

    assert launcher.provider == "sandboxplease"
    assert capabilities.managed_launch and capabilities.cli_bootstrap
    assert capabilities.streaming_exec and capabilities.foreground_exec
    assert capabilities.file_copy and capabilities.programmatic_terminate
    assert capabilities.git_clone_options
    assert not capabilities.local_port_forward
    assert not capabilities.resume_stopped
    with pytest.raises(SandboxCapabilityError):
        launcher.forward_local_port("sbx_1", 8022)
    with pytest.raises(SandboxCapabilityError):
        launcher.stop("sbx_1")
