"""
Tests for the ``harness: codex`` wrap shape.

Mirror of ``tests/inner/test_claude_sdk_harness.py`` — verifies
the wrap module has the same shape (registry entry, FastAPI app
routes, env-var-driven lazy executor construction). Does NOT
exercise the real Codex CLI; the inner ``CodexExecutor.__init__``
is mocked so the test passes without a ``codex`` binary on PATH.

End-to-end codex verification (real CLI, real API) lives in the
e2e suite when available.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from omnigent.inner import codex_harness
from omnigent.inner.codex_worker import BROKERED_CODEX_AUTH_COMMAND
from omnigent.inner.model_signer import SignerLaunchConfig
from omnigent.planes.routes import iter_effective_routes
from omnigent.runtime.harnesses import _HARNESS_MODULES


def test_harness_module_registered_in_module_registry() -> None:
    """``"codex"`` resolves to the harness module path.

    Without this entry, the runner subprocess can't find the wrap
    when AP-side tries to spawn it for a ``harness: codex`` spec.
    """
    assert _HARNESS_MODULES.get("codex") == "omnigent.inner.codex_harness"


def test_create_app_returns_fastapi_with_required_routes() -> None:
    """``create_app()`` returns a FastAPI app exposing the harness API.

    Verifies the wrap successfully:
    - Imports the executor adapter + Codex executor.
    - Builds the FastAPI app via ExecutorAdapter.build().
    - Mounts the standard harness routes.

    The actual CodexExecutor is constructed lazily on the first
    turn (not at app build time), so this test passes without a
    real ``codex`` CLI on PATH.
    """
    app = codex_harness.create_app()
    paths = {route.path for route in iter_effective_routes(app.routes)}
    # Session-keyed harness API: liveness probe + single
    # discriminated-event endpoint per §The Harness API Subset.
    assert "/health" in paths
    assert "/v1/sessions/{conversation_id}/events" in paths


@pytest.mark.parametrize("brokered_gateway", [False, True])
def test_executor_factory_reads_env_vars(
    monkeypatch: pytest.MonkeyPatch,
    brokered_gateway: bool,
) -> None:
    """Factory passes env-var values through to CodexExecutor.

    Locks in the v1 config-flow contract: env vars set in AP's
    process before spawning the subprocess (which inherits
    them) are how the wrap learns its config. Verifies model,
    databricks, profile, cwd, codex_path, web_search,
    disable_native_tools, and brokered_gateway all thread through.
    """
    monkeypatch.setenv("HARNESS_CODEX_MODEL", "test-model-id")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_CODEX_DATABRICKS_PROFILE", "test-profile")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_HOST", "https://example.databricks.com")
    monkeypatch.setenv(
        "HARNESS_CODEX_GATEWAY_BASE_URL",
        "https://example.databricks.com/ai-gateway/codex/v1",
    )
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_AUTH_COMMAND", "printf token")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS", "900000")
    monkeypatch.setenv("HARNESS_CODEX_CWD", "/tmp/test-cwd")
    monkeypatch.setenv("HARNESS_CODEX_PATH", "/usr/local/bin/codex")
    monkeypatch.delenv("OMNIGENT_CODEX_PATH", raising=False)
    monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", "false")
    monkeypatch.setenv("HARNESS_CODEX_DISABLE_NATIVE_TOOLS", "true")
    if brokered_gateway:
        monkeypatch.setenv("HARNESS_CODEX_BROKERED_GATEWAY", "true")
    else:
        monkeypatch.delenv("HARNESS_CODEX_BROKERED_GATEWAY", raising=False)

    captured: dict[str, Any] = {}

    def _fake_init(
        self: Any,
        *,
        cwd: str | None,
        os_env: Any,
        model: str | None,
        codex_path: str | None,
        gateway: bool,
        databricks_profile: str | None,
        gateway_host: str | None,
        base_url_override: str | None,
        gateway_auth_command: str | None,
        gateway_auth_refresh_interval_ms: str | None,
        enable_web_search: bool,
        disable_native_tools: bool,
        brokered_gateway: bool,
        **_kwargs: Any,
    ) -> None:
        captured["cwd"] = cwd
        captured["os_env"] = os_env
        captured["model"] = model
        captured["codex_path"] = codex_path
        captured["gateway"] = gateway
        captured["databricks_profile"] = databricks_profile
        captured["gateway_host"] = gateway_host
        captured["base_url_override"] = base_url_override
        captured["gateway_auth_command"] = gateway_auth_command
        captured["gateway_auth_refresh_interval_ms"] = gateway_auth_refresh_interval_ms
        captured["enable_web_search"] = enable_web_search
        captured["disable_native_tools"] = disable_native_tools
        captured["brokered_gateway"] = brokered_gateway

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    # Each env var threaded through to the corresponding
    # constructor kwarg.
    assert captured["model"] == "test-model-id"
    assert captured["gateway"] is True
    assert captured["databricks_profile"] == "test-profile"
    assert captured["gateway_host"] == "https://example.databricks.com"
    assert captured["base_url_override"] == "https://example.databricks.com/ai-gateway/codex/v1"
    assert captured["gateway_auth_command"] == "printf token"
    assert captured["gateway_auth_refresh_interval_ms"] == "900000"
    assert captured["cwd"] == "/tmp/test-cwd"
    assert captured["codex_path"] == "/usr/local/bin/codex"
    # Inverted defaults verify the truthy parser is consulted
    # for both directions: enable_web_search default is True,
    # we set "false" → expect False; disable_native_tools
    # default is False, we set "true" → expect True.
    assert captured["enable_web_search"] is False
    assert captured["disable_native_tools"] is True
    assert captured["brokered_gateway"] is brokered_gateway
    # Default os_env when no HARNESS_CODEX_OS_ENV is set: the
    # parity-preserving caller_process + sandbox=none.
    os_env_value = captured["os_env"]
    assert os_env_value is not None
    assert os_env_value.type == "caller_process"
    assert os_env_value.sandbox is not None
    assert os_env_value.sandbox.type == "none"


_GATEWAY_ROUTE = {
    "HARNESS_CODEX_GATEWAY": "true",
    "HARNESS_CODEX_GATEWAY_HOST": "https://gateway.example",
    "HARNESS_CODEX_GATEWAY_BASE_URL": "https://gateway.example/v1",
    "HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "printf token",
    "HARNESS_CODEX_MODEL": "gpt-gateway",
}


@pytest.mark.parametrize(
    "env",
    [
        pytest.param({}, id="config-toml"),
        pytest.param(
            {"HARNESS_CODEX_GATEWAY": "0", "HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "printf token"},
            id="gateway-off-auth-command",
        ),
        pytest.param(
            {
                "HARNESS_CODEX_GATEWAY": "0",
                "HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "printf token",
                "HARNESS_CODEX_MODEL_PROVIDER": "openai",
            },
            id="gateway-off-openai-pin",
        ),
        pytest.param(
            {"HARNESS_CODEX_MODEL_PROVIDER": "custom", "HARNESS_CODEX_GATEWAY_HOST": "https://x"},
            id="custom-pin",
        ),
        pytest.param(_GATEWAY_ROUTE, id="gateway"),
    ],
)
def test_child_model_provider_matches_the_executor_route(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The catalog's reading of a child's route agrees with the executor the wrap builds."""
    for name in {*_GATEWAY_ROUTE, "HARNESS_CODEX_MODEL_PROVIDER", "HARNESS_CODEX_SIGNER_PROVIDER"}:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\n")
    monkeypatch.setenv("OMNIGENT_CODEX_PATH", str(codex))

    executor = codex_harness._build_codex_executor()
    provider = codex_harness.codex_child_model_provider(os.environ)

    pins = [
        json.loads(override.removeprefix("model_provider="))
        for override in executor._codex_config_overrides
        if override.startswith("model_provider=")
    ]
    assert provider == ("" if executor._gateway else (pins[0] if pins else None))


@pytest.mark.parametrize("route", ["brokered", "placeholder", "ordinary"])
def test_executor_factory_ignores_structured_auth_outside_direct_route(
    monkeypatch: pytest.MonkeyPatch, route: str
) -> None:
    for name in tuple(os.environ):
        if name.startswith("HARNESS_CODEX_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("OMNIGENT_CODEX_PATH", "/bin/true")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "/host/profile.ini")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE", "/host/profile.ini")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_CODEX_MODEL", "test-model")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_HOST", "https://gateway.example.test")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_BASE_URL", "https://gateway.example.test/v1")
    command = "printf token" if route == "ordinary" else BROKERED_CODEX_AUTH_COMMAND
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_AUTH_COMMAND", command)
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_AUTH_CONFIG", "not-json")
    if route != "ordinary":
        monkeypatch.setenv("HARNESS_CODEX_DIRECT_GATEWAY_AUTH", "true")
    if route == "brokered":
        monkeypatch.setenv("HARNESS_CODEX_BROKERED_GATEWAY", "true")
        monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", "false")
        monkeypatch.setenv("HARNESS_CODEX_DISABLE_NATIVE_TOOLS", "true")
        monkeypatch.setenv("HARNESS_CODEX_OS_ENV", '{"sandbox":{"type":"linux_bwrap"}}')
    executor = codex_harness._build_codex_executor()
    auth = tomllib.loads("\n".join(executor._codex_config_overrides))["model_providers"][
        "omnigent_databricks"
    ]["auth"]
    assert auth["command"] == "sh"
    assert auth["args"] == ["-c", command]
    assert "DATABRICKS_CONFIG_FILE" not in executor._env


@pytest.mark.parametrize("configured", [True, False])
def test_executor_factory_passes_runner_selected_skills_directory(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, configured: bool
) -> None:
    """Only the runner-selected skill directory crosses the harness boundary."""
    skills_dir = tmp_path / "session skills"
    if configured:
        monkeypatch.setenv("HARNESS_CODEX_SKILLS_DIR", str(skills_dir))
    else:
        monkeypatch.delenv("HARNESS_CODEX_SKILLS_DIR", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch("omnigent.inner.codex_harness.CodexExecutor.__init__", _fake_init):
        codex_harness._build_codex_executor()

    assert captured["skills_dir"] == (skills_dir if configured else None)


def test_executor_factory_builds_registered_ucode_signer_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production harness converts trusted workflow inputs into typed authority."""
    endpoint = "https://example.databricks.com/ai-gateway/codex/v1"
    monkeypatch.setenv("HARNESS_CODEX_MODEL", "databricks-gpt-5")
    monkeypatch.setenv("HARNESS_CODEX_SIGNER_PROVIDER", "databricks-ucode-v1")
    monkeypatch.setenv("HARNESS_CODEX_SIGNER_ENDPOINT", endpoint)
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_HOST", "https://example.databricks.com")
    monkeypatch.setenv("HARNESS_CODEX_DATABRICKS_PROFILE", "test-profile")
    monkeypatch.setenv(
        "HARNESS_CODEX_MODEL_EGRESS",
        '["POST example.databricks.com/ai-gateway/codex/v1/responses"]',
    )
    monkeypatch.setenv(
        "HARNESS_CODEX_OS_ENV",
        '{"type":"caller_process","sandbox":{"type":"linux_bwrap"}}',
    )
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch("omnigent.inner.codex_harness.CodexExecutor.__init__", _fake_init):
        codex_harness._build_codex_executor()

    signer = captured["signer_launch_config"]
    assert isinstance(signer, SignerLaunchConfig)
    assert signer.binding_id == "databricks-ucode-v1"
    assert signer.endpoint == endpoint
    assert signer.auth_profile == "test-profile"
    assert signer.routes[0].path == "/ai-gateway/codex/v1/responses"
    assert captured["gateway"] is False
    assert captured["gateway_auth_command"] is None
    assert captured["base_url_override"] is None


@pytest.mark.parametrize(
    ("name", "value", "match"),
    [
        ("HARNESS_CODEX_MODEL_EGRESS", "", "model egress"),
        ("HARNESS_CODEX_SIGNER_PROVIDER", "bedrock", "unsupported"),
        (
            "HARNESS_CODEX_GATEWAY_AUTH_COMMAND",
            "sh -c 'steal-token'",
            "legacy gateway auth command",
        ),
    ],
)
def test_executor_factory_fails_closed_for_invalid_signer_inputs(
    name: str,
    value: str,
    match: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://example.databricks.com/ai-gateway/codex/v1"
    monkeypatch.setenv("HARNESS_CODEX_MODEL", "databricks-gpt-5")
    monkeypatch.setenv("HARNESS_CODEX_SIGNER_PROVIDER", "databricks-ucode-v1")
    monkeypatch.setenv("HARNESS_CODEX_SIGNER_ENDPOINT", endpoint)
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_HOST", "https://example.databricks.com")
    monkeypatch.setenv("HARNESS_CODEX_DATABRICKS_PROFILE", "test-profile")
    monkeypatch.setenv(
        "HARNESS_CODEX_MODEL_EGRESS",
        '["POST example.databricks.com/ai-gateway/codex/v1/responses"]',
    )
    monkeypatch.setenv(
        "HARNESS_CODEX_OS_ENV",
        '{"type":"caller_process","sandbox":{"type":"linux_bwrap"}}',
    )
    if value:
        monkeypatch.setenv(name, value)
    else:
        monkeypatch.delenv(name, raising=False)

    with pytest.raises((OSError, ValueError), match=match):
        codex_harness._build_codex_executor()


def test_executor_factory_rejects_arbitrary_ucode_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HARNESS_CODEX_MODEL", "databricks-gpt-5")
    monkeypatch.setenv("HARNESS_CODEX_SIGNER_PROVIDER", "databricks-ucode-v1")
    monkeypatch.setenv(
        "HARNESS_CODEX_SIGNER_ENDPOINT",
        "https://evil.example/ai-gateway/codex/v1",
    )
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_HOST", "https://example.databricks.com")
    monkeypatch.setenv("HARNESS_CODEX_DATABRICKS_PROFILE", "test-profile")
    monkeypatch.setenv(
        "HARNESS_CODEX_MODEL_EGRESS",
        '["POST evil.example/ai-gateway/codex/v1/responses"]',
    )
    monkeypatch.setenv(
        "HARNESS_CODEX_OS_ENV",
        '{"type":"caller_process","sandbox":{"type":"linux_bwrap"}}',
    )

    with pytest.raises(ValueError, match="registered Databricks ucode endpoint"):
        codex_harness._build_codex_executor()


def test_executor_factory_cwd_falls_back_to_runner_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Locks the harness half of the contract asserted by
    ``tests/runtime/test_spawn_env_cwd.py::test_builder_omits_cwd_when_none``:
    when the builder omits ``HARNESS_CODEX_CWD``, the harness falls back
    to ``OMNIGENT_RUNNER_WORKSPACE``. Mirrors the claude-sdk / kimi / pi /
    hermes harnesses.
    """
    monkeypatch.delenv("HARNESS_CODEX_CWD", raising=False)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", "/home/bobby/code/agents")

    captured: dict[str, Any] = {}

    def _fake_init(self: Any, *, cwd: str | None, **_kwargs: Any) -> None:
        captured["cwd"] = cwd

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["cwd"] == "/home/bobby/code/agents"


def test_executor_factory_explicit_cwd_wins_over_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit ``HARNESS_CODEX_CWD`` takes precedence over the
    ``OMNIGENT_RUNNER_WORKSPACE`` fallback."""
    monkeypatch.setenv("HARNESS_CODEX_CWD", "/tmp/explicit")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", "/home/bobby/code/agents")

    captured: dict[str, Any] = {}

    def _fake_init(self: Any, *, cwd: str | None, **_kwargs: Any) -> None:
        captured["cwd"] = cwd

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["cwd"] == "/tmp/explicit"


def test_executor_factory_blank_cwd_env_vars_pass_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Empty cwd env vars normalize to ``None`` rather than an empty
    string, so the executor reaches its own inherited-cwd fallback."""
    monkeypatch.setenv("HARNESS_CODEX_CWD", "")
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", "")

    captured: dict[str, Any] = {}

    def _fake_init(self: Any, *, cwd: str | None, **_kwargs: Any) -> None:
        captured["cwd"] = cwd

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["cwd"] is None


def test_executor_factory_decodes_os_env_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_OS_ENV`` decodes into the inner OSEnvSpec.

    Omnigent serializes ``spec.os_env`` via :func:`dataclasses.asdict`
    and JSON-encodes the result; the wrap must reconstruct an
    :class:`OSEnvSpec` (with nested sandbox spec) so
    :class:`CodexExecutor` sees the same config a non-AP mode
    invocation would. Verifies the round-trip on a non-default
    payload — type, cwd, sandbox.type, and a sandbox boolean
    field all flow through.
    """
    import json

    monkeypatch.setenv(
        "HARNESS_CODEX_OS_ENV",
        json.dumps(
            {
                "type": "caller_process",
                "cwd": "/tmp/projected-cwd",
                "sandbox": {
                    "type": "linux_bwrap",
                    "read_paths": ["/srv/data"],
                    "write_paths": None,
                    "write_files": None,
                    "allow_network": False,
                    "credential_proxy": {
                        "entries": [
                            {
                                "host": "model.example.com",
                                "scheme": "bearer",
                                "source": {
                                    "kind": "unix_socket",
                                    "path": "/private/model-token.sock",
                                    "refresh_interval_seconds": 300,
                                },
                                "inject_env": ["OMNIGENT_CODEX_GATEWAY_TOKEN"],
                            }
                        ],
                    },
                },
                "fork": False,
            }
        ),
    )

    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured["os_env"] = kwargs["os_env"]

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    os_env_value = captured["os_env"]
    assert os_env_value is not None
    # The ``cwd`` field carries the spec-author's choice. A
    # regression that dropped it would silently route Codex to
    # the wrong working directory.
    assert os_env_value.cwd == "/tmp/projected-cwd"
    assert os_env_value.sandbox is not None
    assert os_env_value.sandbox.type == "linux_bwrap"
    # ``allow_network=False`` flowed through; a regression that
    # ignored sandbox-specific fields would leave it at the
    # default ``True``.
    assert os_env_value.sandbox.allow_network is False
    assert os_env_value.sandbox.read_paths == ["/srv/data"]
    binding = os_env_value.sandbox.credential_proxy.entries[0]
    assert binding.source.kind == "unix_socket"
    assert binding.source.path == "/private/model-token.sock"
    assert binding.source.refresh_interval_seconds == 300
    assert binding.inject_env == ["OMNIGENT_CODEX_GATEWAY_TOKEN"]


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("1", True),
        ("true", True),
        ("True", True),
        ("yes", True),
        ("0", False),
        ("", False),
        ("anything else", False),
    ],
)
def test_databricks_env_var_truthy_parsing(
    raw_value: str,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_GATEWAY`` parses truthy strings only.

    Mirrors the claude-sdk wrap's parser so operators learn ONE
    set of truthy conventions, not five. The empty string and
    unrecognized values default to False.
    """
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY", raw_value)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["gateway"] is expected


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("0", False),
        # Unset means ENABLED — Codex's web_search is on by
        # default in the legacy non-AP path; the wrap
        # preserves that.
        ("", True),
    ],
)
def test_enable_web_search_default_is_true(
    raw_value: str,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_ENABLE_WEB_SEARCH`` defaults to True when unset.

    Codex's built-in ``web_search`` tool is enabled by default
    in the legacy non-AP path. A regression that flipped
    this default would silently disable web search for every
    AP-driven codex agent.
    """
    if raw_value:
        monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", raw_value)
    else:
        monkeypatch.delenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["enable_web_search"] is expected


@pytest.mark.parametrize(
    "raw_value,expected",
    [
        ("1", True),
        ("true", True),
        ("0", False),
        # Unset means NOT disabled — Codex's native tools stay
        # enabled by default.
        ("", False),
    ],
)
def test_disable_native_tools_default_is_false(
    raw_value: str,
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_DISABLE_NATIVE_TOOLS`` defaults to False when unset.

    The legacy non-AP path leaves Codex's native tools on
    by default; the wrap must preserve that.
    """
    if raw_value:
        monkeypatch.setenv("HARNESS_CODEX_DISABLE_NATIVE_TOOLS", raw_value)
    else:
        monkeypatch.delenv("HARNESS_CODEX_DISABLE_NATIVE_TOOLS", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["disable_native_tools"] is expected


@pytest.mark.parametrize(
    "raw_value, expected",
    [
        ('"all"', "all"),
        ('"none"', "none"),
        ('["mlflow-onboarding"]', ["mlflow-onboarding"]),
        ('["a","b","c"]', ["a", "b", "c"]),
    ],
)
def test_skills_filter_env_var_decodes(
    raw_value: str,
    expected: str | list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_SKILLS_FILTER`` decodes JSON into ``str`` or
    ``list[str]``.

    Mirrors the claude-sdk wrap's bridge so the spec's
    ``skills:`` field reaches the inner ``CodexExecutor`` at
    construction time. Without this env-var bridge the harness
    wrap falls back to the constructor's ``"all"`` default and
    silently overrides an explicit ``skills: none`` from the
    spec.
    """
    monkeypatch.setenv("HARNESS_CODEX_SKILLS_FILTER", raw_value)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["skills_filter"] == expected


def test_skills_filter_env_var_missing_falls_back_to_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unset ``HARNESS_CODEX_SKILLS_FILTER`` defaults to ``"all"``."""
    monkeypatch.delenv("HARNESS_CODEX_SKILLS_FILTER", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["skills_filter"] == "all"


def test_bundle_dir_and_agent_name_env_vars_thread_through(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``HARNESS_CODEX_BUNDLE_DIR`` / ``_AGENT_NAME`` reach the inner
    executor.

    The bundle dir lets the executor source bundled skills from
    ``<bundle>/skills/<dir>/`` in addition to host-installed
    ``~/.codex/skills/``.
    """
    from pathlib import Path

    monkeypatch.setenv("HARNESS_CODEX_BUNDLE_DIR", "/tmp/fake/bundle")
    monkeypatch.setenv("HARNESS_CODEX_AGENT_NAME", "my_codex_agent")
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["bundle_dir"] == Path("/tmp/fake/bundle")
    assert captured["agent_name"] == "my_codex_agent"


def test_bundle_dir_unset_passes_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing ``HARNESS_CODEX_BUNDLE_DIR`` resolves to ``None``."""
    monkeypatch.delenv("HARNESS_CODEX_BUNDLE_DIR", raising=False)
    monkeypatch.delenv("HARNESS_CODEX_AGENT_NAME", raising=False)
    captured: dict[str, Any] = {}

    def _fake_init(self: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    with patch(
        "omnigent.inner.codex_harness.CodexExecutor.__init__",
        _fake_init,
    ):
        codex_harness._build_codex_executor()

    assert captured["bundle_dir"] is None
    assert captured["agent_name"] is None


@pytest.mark.parametrize(
    "raw,expected",
    [(None, None), ("[]", []), ('["claude","codex"]', ["claude", "codex"]), ("bad", None)],
)
def test_mcp_executor_factory_activation(monkeypatch, raw, expected):
    from omnigent.runner.identity import RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR

    monkeypatch.setenv("HARNESS_CODEX_GATEWAY", "false")
    if raw is None:
        monkeypatch.delenv(RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(RUNNER_MCP_DISABLED_SERVERS_ACTIVE_HARNESSES_ENV_VAR, raw)
    with patch.object(codex_harness, "CodexExecutor") as executor:
        codex_harness._build_codex_executor()
    assert executor.call_args.kwargs["active_harnesses"] == expected
