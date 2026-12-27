"""Guards that an agent's context window reaches Qwen Code without dropping inherited settings."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.qwen_native import bridge as qwen_bridge
from omnigent.harnesses.qwen_native import main as qn_main
from omnigent.harnesses.qwen_native.bridge import (
    QWEN_SYSTEM_DEFAULTS_ENV_VAR,
    QWEN_SYSTEM_SETTINGS_ENV_VAR,
    qwen_default_system_settings_path,
    write_qwen_system_settings,
)
from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from omnigent.runner.native import orchestration as orch
from tests._helpers.native_bridge import isolate_native_bridge_roots

# 2**18; distinctive enough that an incidental match in a written file is unlikely.
_CONTEXT_WINDOW = 262144
_SESSION_ID = "conv_ctx_window_launch"


class _CapturedLaunch(Exception):
    """Stops the launch right after the terminal spec is built, for inspection."""


class _FakeRegistry:
    """Captures the ``TerminalEnvSpec`` the auto-create path hands to the terminal."""

    def __init__(self) -> None:
        self.spec: object | None = None

    async def launch_required_terminal(self, *, spec: object, **_kw: object) -> object:
        self.spec = spec
        raise _CapturedLaunch()


_NO_OS_ENV = object()


def _launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandbox: OSEnvSandboxSpec | object | None,
    *,
    configured_window: int | None = _CONTEXT_WINDOW,
) -> dict[str, str]:
    """Run the qwen auto-create path up to the terminal spec; return its env overrides."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setattr(qn_main, "resolve_qwen_executable", lambda *a, **k: "/bin/qwen")

    async def _fake_snapshot(**_kwargs: object) -> dict[str, object]:
        # The server always reports a window, inferred when the agent sets none.
        return {"workspace": str(workspace), "context_window": 128000}

    monkeypatch.setattr(orch, "_fetch_native_launch_snapshot", _fake_snapshot)
    registry = _FakeRegistry()
    os_env = None if sandbox is _NO_OS_ENV else OSEnvSpec(type="caller_process", sandbox=sandbox)  # type: ignore[arg-type]
    agent = SimpleNamespace(
        executor=SimpleNamespace(context_window=configured_window), os_env=os_env
    )

    async def _run() -> None:
        with pytest.raises(_CapturedLaunch):
            await orch._auto_create_qwen_terminal(
                _SESSION_ID,
                registry,
                lambda *a, **k: None,
                server_client=None,
                ensure_comment_relay=None,
                agent_spec=agent,  # type: ignore[arg-type]
            )

    asyncio.run(_run())
    assert registry.spec is not None, "qwen terminal launch was never attempted"
    return dict(getattr(registry.spec, "env", None) or {})


@pytest.fixture
def bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bridges"
    root.mkdir(mode=0o700)
    isolate_native_bridge_roots(root, monkeypatch)
    # Never read the host's own Qwen System settings.
    monkeypatch.setattr(
        qwen_bridge, "_DEFAULT_SYSTEM_SETTINGS_PATH", tmp_path / "platform" / "settings.json"
    )
    return root


# CI owns this file and selects it with QWEN_CODE_SYSTEM_SETTINGS_PATH for its providers.
_CI_SETTINGS = {
    "modelProviders": {"openai": [{"id": "ci-model", "baseUrl": "https://example.com/v1"}]},
    "model": {"name": "ci-model", "generationConfig": {"temperature": 0.2}},
}


def _with_window(settings: dict[str, object]) -> dict[str, object]:
    merged = json.loads(json.dumps(settings))
    merged.setdefault("model", {}).setdefault("generationConfig", {})["contextWindowSize"] = (
        _CONTEXT_WINDOW
    )
    return merged


@pytest.mark.parametrize(
    ("sandbox", "writes_settings"),
    [
        pytest.param(_NO_OS_ENV, True, id="no-agent-os-env"),
        pytest.param(None, True, id="os-env-without-sandbox"),
        pytest.param(OSEnvSandboxSpec(type="none"), True, id="unsandboxed"),
        # An active sandbox hides host files, so nothing is copied out of the host.
        pytest.param(
            OSEnvSandboxSpec(type="linux_bwrap", env_passthrough=[QWEN_SYSTEM_SETTINGS_ENV_VAR]),
            False,
            id="sandbox-passes-it-through",
        ),
        pytest.param(OSEnvSandboxSpec(type="linux_bwrap"), False, id="sandbox-filters-it"),
    ],
)
def test_qwen_native_launch_adds_the_window_to_the_settings_qwen_would_load(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bridge_root: Path,
    sandbox: OSEnvSandboxSpec | object | None,
    writes_settings: bool,
) -> None:
    """Unsandboxed, the System-scope file is the inherited settings plus the window."""
    ci_file = tmp_path / "ci" / "settings.json"
    ci_file.parent.mkdir()
    ci_file.write_text(json.dumps(_CI_SETTINGS))
    monkeypatch.setenv(QWEN_SYSTEM_SETTINGS_ENV_VAR, str(ci_file))
    monkeypatch.delenv(QWEN_SYSTEM_DEFAULTS_ENV_VAR, raising=False)
    platform_default = qwen_default_system_settings_path()
    platform_default.parent.mkdir(parents=True)
    platform_default.write_text(json.dumps({"host": "only"}))

    env = _launch(tmp_path, monkeypatch, sandbox)

    if not writes_settings:
        assert QWEN_SYSTEM_SETTINGS_ENV_VAR not in env
        assert QWEN_SYSTEM_DEFAULTS_ENV_VAR not in env
        assert not any(bridge_root.rglob("qwen_system_settings.json"))
        return
    settings_path = Path(env[QWEN_SYSTEM_SETTINGS_ENV_VAR])
    assert settings_path.is_relative_to(bridge_root)
    assert json.loads(settings_path.read_text()) == _with_window(_CI_SETTINGS)
    # Qwen looks for its System defaults beside the settings file it would have read.
    assert env[QWEN_SYSTEM_DEFAULTS_ENV_VAR] == str(ci_file.parent / "system-defaults.json")
    assert json.loads(ci_file.read_text()) == _CI_SETTINGS


def test_qwen_native_launch_leaves_qwen_settings_alone_without_a_configured_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bridge_root: Path
) -> None:
    """An inferred window (observed, metadata or fallback) must not override Qwen's own."""
    env = _launch(tmp_path, monkeypatch, OSEnvSandboxSpec(type="none"), configured_window=None)

    assert QWEN_SYSTEM_SETTINGS_ENV_VAR not in env
    assert not any(bridge_root.rglob("qwen_system_settings.json"))


def test_qwen_system_settings_start_from_the_platform_default_and_keep_named_defaults(
    tmp_path: Path, bridge_root: Path
) -> None:
    """With no settings variable, the platform's System settings file is the merge base."""
    platform_default = tmp_path / "etc" / "settings.json"
    platform_default.parent.mkdir()
    platform_default.write_text(json.dumps(_CI_SETTINGS))

    env = write_qwen_system_settings(
        bridge_root / "qwen-native" / "session",
        context_window=_CONTEXT_WINDOW,
        inherited={QWEN_SYSTEM_DEFAULTS_ENV_VAR: "/opt/qwen/defaults.json"},
        default_settings_path=platform_default,
    )

    settings_path = Path(env[QWEN_SYSTEM_SETTINGS_ENV_VAR])
    assert json.loads(settings_path.read_text()) == _with_window(_CI_SETTINGS)
    assert settings_path.stat().st_mode & 0o777 == 0o600
    assert env[QWEN_SYSTEM_DEFAULTS_ENV_VAR] == "/opt/qwen/defaults.json"


def test_an_unreadable_platform_default_counts_as_missing(
    tmp_path: Path, bridge_root: Path
) -> None:
    """A platform settings dir the runner can't read still gets the window alone."""
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0)
    try:
        if os.access(locked, os.R_OK | os.X_OK):
            pytest.skip("running as a user that ignores directory permissions")
        env = write_qwen_system_settings(
            bridge_root / "qwen-native" / "session",
            context_window=_CONTEXT_WINDOW,
            inherited={},
            default_settings_path=locked / "settings.json",
        )
    finally:
        locked.chmod(0o700)

    assert json.loads(Path(env[QWEN_SYSTEM_SETTINGS_ENV_VAR]).read_text()) == _with_window({})


def test_a_failed_settings_write_leaves_no_temp_file(tmp_path: Path, bridge_root: Path) -> None:
    """If the final rename fails, the half-written temp file is removed."""
    session = bridge_root / "qwen-native" / "session"
    # A directory where the settings file belongs makes the rename fail.
    (session / "qwen_system_settings.json").mkdir(parents=True)

    with pytest.raises(OSError):
        write_qwen_system_settings(
            session,
            context_window=_CONTEXT_WINDOW,
            inherited={},
            default_settings_path=tmp_path / "missing.json",
        )

    assert not list(session.glob("*.tmp"))


def test_qwen_native_launch_keeps_inherited_settings_when_the_bridge_dir_is_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A symlinked bridge root gets no System-scope settings file; Qwen keeps what it inherits."""
    real_root = tmp_path / "elsewhere"
    real_root.mkdir(mode=0o700)
    linked_root = tmp_path / "bridges"
    linked_root.symlink_to(real_root, target_is_directory=True)
    isolate_native_bridge_roots(linked_root, monkeypatch)
    ci_file = tmp_path / "ci-settings.json"
    ci_file.write_text(json.dumps(_CI_SETTINGS))
    monkeypatch.setenv(QWEN_SYSTEM_SETTINGS_ENV_VAR, str(ci_file))

    env = _launch(tmp_path, monkeypatch, OSEnvSandboxSpec(type="none"))

    assert QWEN_SYSTEM_SETTINGS_ENV_VAR not in env
    assert QWEN_SYSTEM_DEFAULTS_ENV_VAR not in env
    assert not any(real_root.rglob("qwen_system_settings.json"))
