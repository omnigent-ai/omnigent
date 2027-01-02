"""Tests for ``omnigent/inner/copilot_harness.py`` — the ``harness: copilot`` wrap.

The wrap reads ``HARNESS_COPILOT_*`` env vars and constructs a
:class:`CopilotExecutor` lazily. Constructing the executor does NOT import the
``microsoft-copilot-sdk`` package (that import is deferred to the first turn), so
these tests run without the optional SDK installed. Mirrors
``test_cursor_harness.py``.
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

import pytest

from omnigent.inner import copilot_harness as ch
from omnigent.inner.copilot_executor import CopilotExecutor
from omnigent.planes.routes import iter_effective_routes


@pytest.fixture(autouse=True)
def _clear_harness_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "HARNESS_COPILOT_MODEL",
        "HARNESS_COPILOT_CWD",
        "HARNESS_COPILOT_GITHUB_TOKEN",
        "HARNESS_COPILOT_OS_ENV",
        "HARNESS_COPILOT_SKILLS_FILTER",
        "HARNESS_COPILOT_BUNDLE_DIR",
        "HARNESS_COPILOT_AGENT_NAME",
        "HARNESS_COPILOT_GATEWAY",
        "HARNESS_COPILOT_DATABRICKS_PROFILE",
        "HARNESS_COPILOT_PROVIDER_BASE_URL",
        "HARNESS_COPILOT_PROVIDER_TYPE",
        "HARNESS_COPILOT_PROVIDER_AUTH_COMMAND",
        "HARNESS_COPILOT_PROVIDER_WIRE_API",
        "COPILOT_GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    ):
        monkeypatch.delenv(var, raising=False)


def test_resolve_os_env_from_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "HARNESS_COPILOT_OS_ENV",
        json.dumps({"type": "caller_process", "cwd": "/tmp/x", "sandbox": {"type": "none"}}),
    )
    os_env = ch._resolve_os_env()
    assert os_env.cwd == "/tmp/x"


def test_resolve_skills_filter_defaults_all(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ch._resolve_skills_filter() == "all"
    monkeypatch.setenv("HARNESS_COPILOT_SKILLS_FILTER", json.dumps(["a", "b"]))
    assert ch._resolve_skills_filter() == ["a", "b"]
    monkeypatch.setenv("HARNESS_COPILOT_SKILLS_FILTER", "not-json")
    assert ch._resolve_skills_filter() == "all"


def test_build_executor_threads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_COPILOT_MODEL", "claude-haiku-4.5")
    monkeypatch.setenv("HARNESS_COPILOT_GITHUB_TOKEN", "gho_test")
    monkeypatch.setenv("HARNESS_COPILOT_CWD", "/tmp/work")
    monkeypatch.setenv("HARNESS_COPILOT_AGENT_NAME", "cop")
    executor = ch._build_copilot_executor()
    assert isinstance(executor, CopilotExecutor)
    assert executor._model_override == "claude-haiku-4.5"
    assert executor._github_token == "gho_test"
    assert executor._cwd == "/tmp/work"
    assert executor._agent_name == "cop"


def test_build_executor_threads_os_env_bundle_dir_and_ambient_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pathlib import Path

    # No HARNESS_COPILOT_CWD / GITHUB_TOKEN: cwd falls back to os_env.cwd and the
    # token falls back to an ambient GH_TOKEN.
    monkeypatch.setenv(
        "HARNESS_COPILOT_OS_ENV",
        json.dumps({"type": "caller_process", "cwd": "/tmp/oe", "sandbox": {"type": "none"}}),
    )
    monkeypatch.setenv("HARNESS_COPILOT_BUNDLE_DIR", "/tmp/bundle")
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    executor = ch._build_copilot_executor()
    assert isinstance(executor, CopilotExecutor)
    assert executor._os_env_spec is not None and executor._os_env_spec.cwd == "/tmp/oe"
    assert executor._cwd == "/tmp/oe"  # cwd fell back to os_env.cwd
    assert executor._bundle_dir == Path("/tmp/bundle")
    assert executor._github_token == "gho_ambient"  # ambient fallback


def test_create_app_exposes_executor_adapter_routes() -> None:
    app = ch.create_app()
    paths = {route.path for route in iter_effective_routes(app.routes)}
    # The ExecutorAdapter wires the harness HTTP contract — assert the real
    # endpoints exist, not merely that the object has a ``routes`` attribute.
    assert "/health" in paths
    assert any("/v1/sessions/" in p and p.endswith("/events") for p in paths)


def test_gateway_unset_keeps_github_backend() -> None:
    assert ch._resolve_gateway_config() is None


def test_gateway_config_derives_host_and_token_command_from_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("HARNESS_COPILOT_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_COPILOT_DATABRICKS_PROFILE", "oss")
    monkeypatch.setattr(
        databricks_executor,
        "_databricks_gateway_host",
        lambda profile=None: "https://workspace.example.com" if profile == "oss" else None,
    )
    gateway = ch._resolve_gateway_config()
    assert gateway is not None
    assert gateway.host == "https://workspace.example.com"
    assert gateway.auth_command == databricks_executor.databricks_bearer_token_command(
        "https://workspace.example.com", "oss"
    )
    assert gateway.refresh_interval_s == 900
    assert gateway.base_url("openai") == "https://workspace.example.com/ai-gateway/codex/v1"


def test_gateway_without_resolvable_host_fails_with_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("HARNESS_COPILOT_GATEWAY", "true")
    monkeypatch.setattr(databricks_executor, "_databricks_gateway_host", lambda profile=None: None)
    with pytest.raises(RuntimeError, match="databricks auth login"):
        ch._resolve_gateway_config()


def test_gateway_with_malformed_databrickscfg_does_not_leak_its_contents(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A parse error must not surface the offending (possibly credential) line."""
    marker = "synthetic-secret-marker-0123"
    cfg = tmp_path / ".databrickscfg"
    cfg.write_text(f"[ws]\nhost = https://workspace.example.com\n{marker}\n")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HARNESS_COPILOT_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_COPILOT_DATABRICKS_PROFILE", "ws")
    with pytest.raises(RuntimeError, match="could not be read") as excinfo:
        ch._resolve_gateway_config()
    err = excinfo.value
    assert marker not in str(err)
    assert err.__cause__ is None and err.__context__ is None
    assert marker not in "".join(traceback.format_exception(err))


def test_build_executor_threads_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.inner import databricks_executor

    monkeypatch.setenv("HARNESS_COPILOT_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_COPILOT_MODEL", "databricks-gpt-5-5")
    monkeypatch.setattr(
        databricks_executor,
        "_databricks_gateway_host",
        lambda profile=None: "https://workspace.example.com",
    )
    executor = ch._build_copilot_executor()
    assert isinstance(executor, CopilotExecutor)
    assert executor._gateway is not None
    assert executor._github_token is None


def test_build_executor_threads_compatible_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_TYPE", "openai")
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_AUTH_COMMAND", "printf %s fixture-key")
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_WIRE_API", "responses")
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    executor = ch._build_copilot_executor()
    assert isinstance(executor, CopilotExecutor)
    assert executor._provider is not None
    assert executor._provider.base_url == "https://llm.example.com/v1"
    assert executor._provider.wire_api == "responses"
    assert executor._gateway is None
    assert executor._github_token is None


def test_compatible_provider_without_credential_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_BASE_URL", "https://llm.example.com/v1")
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_TYPE", "openai")
    with pytest.raises(RuntimeError, match="type or credential is missing"):
        ch._resolve_provider_config()
