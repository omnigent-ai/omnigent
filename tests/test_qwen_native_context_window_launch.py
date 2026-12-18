"""Guards that an agent's context window reaches Qwen Code without dropping inherited settings."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from omnigent.harnesses.qwen_native import main as qn_main
from omnigent.harnesses.qwen_native.bridge import QWEN_SYSTEM_SETTINGS_ENV_VAR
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


def _launch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    """Run the qwen auto-create path up to the terminal spec, in an isolated bridge root."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    monkeypatch.setattr(qn_main, "resolve_qwen_executable", lambda *a, **k: "/bin/qwen")

    async def _fake_snapshot(**_kwargs: object) -> dict[str, object]:
        return {"workspace": str(workspace), "context_window": _CONTEXT_WINDOW}

    monkeypatch.setattr(orch, "_fetch_native_launch_snapshot", _fake_snapshot)
    registry = _FakeRegistry()

    async def _run() -> None:
        with pytest.raises(_CapturedLaunch):
            await orch._auto_create_qwen_terminal(
                _SESSION_ID,
                registry,
                lambda *a, **k: None,
                server_client=None,
                ensure_comment_relay=None,
            )

    asyncio.run(_run())
    assert registry.spec is not None, "qwen terminal launch was never attempted"
    return registry.spec


@pytest.fixture
def bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "bridges"
    root.mkdir(mode=0o700)
    isolate_native_bridge_roots(root, monkeypatch)
    return root


# CI owns this file and selects it with QWEN_CODE_SYSTEM_SETTINGS_PATH for its providers.
_CI_SETTINGS = {
    "modelProviders": {"openai": [{"id": "ci-model", "baseUrl": "https://example.com/v1"}]},
    "model": {"name": "ci-model", "generationConfig": {"temperature": 0.2}},
}


@pytest.mark.parametrize("inherited", [None, _CI_SETTINGS], ids=["no-inherited", "ci-settings"])
def test_qwen_native_launch_merges_the_context_window_into_system_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bridge_root: Path,
    inherited: dict[str, object] | None,
) -> None:
    """Qwen Code reads the window from System-scope settings, keeping an inherited file's keys."""
    if inherited is None:
        monkeypatch.delenv(QWEN_SYSTEM_SETTINGS_ENV_VAR, raising=False)
    else:
        ci_file = tmp_path / "ci-settings.json"
        ci_file.write_text(json.dumps(inherited))
        monkeypatch.setenv(QWEN_SYSTEM_SETTINGS_ENV_VAR, str(ci_file))

    spec = _launch(tmp_path, monkeypatch)

    settings_path = Path(dict(getattr(spec, "env", None) or {})[QWEN_SYSTEM_SETTINGS_ENV_VAR])
    assert settings_path.is_relative_to(bridge_root)
    expected = json.loads(json.dumps(inherited or {}))
    expected.setdefault("model", {}).setdefault("generationConfig", {})["contextWindowSize"] = (
        _CONTEXT_WINDOW
    )
    assert json.loads(settings_path.read_text()) == expected
    if inherited is not None:
        assert json.loads(ci_file.read_text()) == inherited


def test_qwen_native_launch_keeps_inherited_settings_when_the_bridge_dir_is_unsafe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bridge_root: Path
) -> None:
    """A bridge root others can write to gets no System-scope settings file."""
    bridge_root.chmod(0o777)
    monkeypatch.setenv(QWEN_SYSTEM_SETTINGS_ENV_VAR, str(tmp_path / "ci-settings.json"))

    spec = _launch(tmp_path, monkeypatch)

    assert QWEN_SYSTEM_SETTINGS_ENV_VAR not in dict(getattr(spec, "env", None) or {})
    assert not any(bridge_root.rglob("qwen_system_settings.json"))
