"""
Tests for the generic-provider routing branch of the per-harness spawn-env
builders in ``omnigent/runtime/workflow.py``.

Chunk 1b wires the kind-typed provider config
(``omnigent/onboarding/provider_config.py``) into the four
``_build_*_spawn_env`` builders so that a configured ``providers:`` entry —
either named explicitly via ``executor.auth: {type: provider, name: X}`` or
selected as the per-family global default — emits the per-harness
vendor-neutral gateway env vars (``HARNESS_*_GATEWAY_BASE_URL`` / ``_HOST`` /
``_AUTH_COMMAND`` / ``HARNESS_*_MODEL`` / the ``HARNESS_*_GATEWAY=true``
enable flag) the executors also consume from the Databricks producer.

Each test asserts the EXACT emitted values, so deleting the provider branch
(or mis-emitting a var) turns the test red. The "backwards-compat" tests
assert that with NO provider configured, the existing api_key / profile
paths are untouched and no provider vars leak in. These are unit tests — no
subprocess spawn, no real CLI.
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import socket
import sys
import time
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml as _yaml

from omnigent.errors import (
    CodexSignerConfigurationError,
    ErrorCode,
    HarnessConfigurationError,
    OmnigentError,
)
from omnigent.inner.codex_worker import BROKERED_CODEX_AUTH_COMMAND
from omnigent.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
    OSEnvSandboxSpec,
    OSEnvSpec,
)
from omnigent.models.model_catalog import resolve_catalog_model as _real_catalog_resolver
from omnigent.onboarding import ambient, harness_install
from omnigent.runtime.harnesses.process_manager import _build_harness_spawn_env
from omnigent.runtime.workflow import (
    _apply_codex_provider_env,
    _bind_codex_gateway_credential,
    _build_claude_sdk_spawn_env,
    _build_codex_spawn_env,
    _build_genie_spawn_env,
    _build_goose_spawn_env,
    _build_hermes_spawn_env,
    _build_kimi_spawn_env,
    _build_openai_agents_sdk_spawn_env,
    _build_pi_spawn_env,
    _build_qwen_spawn_env,
    _resolve_catalog_default_model,
    _resolve_provider_for_build,
)
from omnigent.spec.parser import parse
from omnigent.spec.types import (
    AgentSpec,
    ApiKeyAuth,
    DatabricksAuth,
    ExecutorSpec,
    LLMConfig,
    ProviderAuth,
)

_CATALOG_DEFAULTS = {
    ("anthropic", "claude"): "catalog-anthropic-default",
    ("openai", "openai"): "catalog-openai-default",
    ("databricks", "claude"): "catalog-databricks-claude-default",
    ("databricks", "openai"): "catalog-databricks-openai-default",
}


@pytest.fixture(autouse=True)
def _clear_ambient_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Clear ambient vendor keys and gateway routing so they cannot leak into
    the spawn env.

    The coding-agent process may have ``ANTHROPIC_API_KEY`` /
    ``OPENAI_API_KEY`` / ``DATABRICKS_TOKEN`` set; a gateway-driven shell also
    exports ``ANTHROPIC_BASE_URL`` / ``ANTHROPIC_MODEL`` /
    ``ANTHROPIC_CUSTOM_HEADERS``. Detection folds those routing vars into the
    detected anthropic entry, which would redirect the "routes to
    api.anthropic.com" assertions at the developer's own gateway (issue #4279).
    Clearing them keeps the tests deterministic (the provider path resolves
    from the config file, not the ambient environment).

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    for var in (
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "DATABRICKS_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_MODEL",
        "ANTHROPIC_CUSTOM_HEADERS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_catalog_default_model",
        lambda provider_name, family, *, context: _CATALOG_DEFAULTS[(provider_name, family)],
    )
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda provider_name, *, family, **kwargs: SimpleNamespace(
            model_id=_CATALOG_DEFAULTS[(provider_name, family)]
        ),
    )


@pytest.fixture(autouse=True)
def _isolate_ambient_provider_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate host state ambient provider detection reads (issue #4279).

    Ambient sources leak past ``$OMNIGENT_CONFIG_HOME``:

    - ``~/.codex/config.toml`` and ``~/.databrickscfg`` live under ``$HOME``
      (``$USERPROFILE`` on Windows), so redirect it to an empty temp dir.
    - On macOS ``_claude_login_detected()`` falls back to ``claude auth status``,
      which reads the **Keychain** — no ``$HOME`` override can hide it. A
      signed-in Mac would inject a ``subscription`` provider that outranks the
      test's own configured entry, so stub it to "not logged in". Tests that
      exercise a detected login can still override this in call order.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setattr("omnigent.onboarding.ambient._claude_login_detected", lambda: False)
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())


@pytest.fixture
def config_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """
    Point ``$OMNIGENT_CONFIG_HOME`` at an isolated temp dir.

    Both the readout (provider_config) and the spawn-env builders read the
    global config through this env var, so writing a ``config.yaml`` under
    *tmp_path* exercises the real file-loading path the runtime uses.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp directory.
    :returns: The temp directory used as the config home.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    return tmp_path


def _write_config(config_home: Path, config: dict[str, object]) -> None:
    """
    Write *config* as ``config.yaml`` under *config_home*.

    :param config_home: The ``$OMNIGENT_CONFIG_HOME`` directory.
    :param config: The config mapping to serialize, e.g.
        ``{"providers": {"openrouter": {...}}}``.
    """
    (config_home / "config.yaml").write_text(_yaml.safe_dump(config))


def _make_spec(
    *,
    harness: str,
    model: str | None = None,
    profile: str | None = None,
    use_responses: object | None = None,
    auth: ApiKeyAuth | DatabricksAuth | ProviderAuth | None = None,
    os_env: object | None = None,
    model_egress: list[str] | None = None,
) -> AgentSpec:
    """
    Build a minimal :class:`AgentSpec` for a given harness.

    :param harness: Harness name placed in ``executor.config["harness"]``,
        e.g. ``"claude-sdk"`` / ``"codex"`` / ``"openai-agents"`` / ``"pi"``.
    :param model: Spec-level model, e.g. ``"my-model"``. ``None`` omits it
        so the provider family's ``models.default`` supplies the model.
    :param profile: Legacy ``executor.config["profile"]``. ``None`` omits it.
    :param use_responses: ``executor.config["use_responses"]``. ``None`` omits
        it; strings model values produced by standard bundle parsing.
    :param auth: Typed auth on ``spec.executor.auth``. ``None`` omits it, so
        the no-auth global-default provider path applies.
    :returns: A populated :class:`AgentSpec`.
    """
    config: dict[str, object] = {"harness": harness}
    if model is not None:
        config["model"] = model
    if profile is not None:
        config["profile"] = profile
    if use_responses is not None:
        config["use_responses"] = use_responses
    return AgentSpec(
        spec_version=1,
        name=f"test-{harness}",
        instructions="You are a test agent.",
        executor=ExecutorSpec(type="omnigent", config=config, model=model, auth=auth),
        llm=LLMConfig(model=model) if model is not None else None,
        os_env=os_env,  # type: ignore[arg-type]
        model_egress=model_egress,
    )


def _key_family(
    base_url: str,
    api_key: str,
    default_model: str,
    *,
    wire_api: str | None = None,
) -> dict[str, object]:
    """
    Build a single provider-family config block (inline static key).

    :param base_url: Family endpoint base URL, e.g.
        ``"https://openrouter.ai/api/v1"``.
    :param api_key: Inline static key value, e.g. ``"sk-test-123"``.
    :param default_model: The family's ``models.default``, e.g. ``"gpt-4o"``.
    :returns: A family mapping ready to nest under a provider entry.
    """
    family: dict[str, object] = {
        "base_url": base_url,
        "api_key": api_key,
        "models": {"default": default_model},
    }
    if wire_api is not None:
        family["wire_api"] = wire_api
    return family


def _anthropic_default_config() -> dict[str, object]:
    """
    Return a config with a single ``default: true`` anthropic ``key`` provider.

    :returns: A config mapping for an anthropic-family default provider.
    """
    return {
        "providers": {
            "vendor-anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family(
                    "https://anthropic.example.com/v1",
                    "sk-ant-secret",
                    "claude-default-model",
                ),
            }
        }
    }


def _openai_default_config() -> dict[str, object]:
    """
    Return a config with a single ``default: true`` openai ``key`` provider.

    :returns: A config mapping for an openai-family default provider.
    """
    return {
        "providers": {
            "vendor-openai": {
                "kind": "key",
                "default": True,
                "openai": _key_family(
                    "https://openai.example.com/v1",
                    "sk-oai-secret",
                    "gpt-default-model",
                ),
            }
        }
    }


# ── Global-default selection, per harness ──────────────────────────────────


def test_claude_sdk_uses_anthropic_global_default(config_home: Path) -> None:
    """
    A ``default: true`` anthropic provider routes the claude-sdk harness.

    Asserts the exact gateway env vars: base_url, host (origin of base_url),
    the printf auth command carrying the resolved key, the family default
    model, and the ``DATABRICKS=true`` enable flag. Failure means the
    no-auth global-default branch is not selecting the provider, or the
    gateway vars are mis-emitted (the harness would then hit
    api.anthropic.com with no key).
    """
    _write_config(config_home, _anthropic_default_config())
    spec = _make_spec(harness="claude-sdk")  # no auth, no model → use default

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    # Host is the origin (scheme://netloc) of the base URL, not the full URL.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_HOST"] == "https://anthropic.example.com"
    # The static key becomes a printf command carrying the resolved secret.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"
    # No spec model → the family's models.default supplies the model.
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "claude-default-model"


def test_detected_ambient_key_routes_with_no_config(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh machine with only an ambient key routes via the detected provider.

    No ``config.yaml`` is written — the only credential is an ambient
    ``ANTHROPIC_API_KEY``. The spawn-env builder must merge that detection
    (``effective_config_with_detected``) and route the claude-sdk harness
    through it, so "first run without configure" works. Failure means a
    fresh machine would emit no gateway vars and the harness would hit
    api.anthropic.com with no key. HOME is isolated so a real CLI login on
    the test box can't shadow the env-key detection.
    """
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-detected")
    spec = _make_spec(harness="claude-sdk")  # no auth, no config file

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # The detected anthropic key became the routed provider.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://api.anthropic.com"
    # The ambient key is carried as the printf auth command (resolved, not leaked as a ref).
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-detected"
    # No pinned model on the detected entry → the catalog default fills in
    # (non-empty), rather than leaving the model unset.
    assert env["HARNESS_CLAUDE_SDK_MODEL"]


def test_global_databricks_auth_beats_ambient_key(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit global ``auth:`` block wins over an ambient-detected key.

    Regression guard for the databricks/ucode user: ``omnigent setup``
    writes a global ``auth: {type: databricks, profile: oss}`` block (not a
    providers: entry). A spec with NO executor.auth must route through that
    explicit databricks auth, NOT through a stray ``ANTHROPIC_API_KEY`` that
    ambient detection would otherwise auto-default. Explicit config beats
    ambient. Failure means a databricks user's turns silently went to their
    env key instead of Databricks.
    """
    _write_config(config_home, {"auth": {"type": "databricks", "profile": "oss"}})
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-shadow")
    spec = _make_spec(harness="claude-sdk")  # no executor.auth, no providers:

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # Routed via the global databricks profile, not the ambient key.
    assert env.get("HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE") == "oss"
    # The ambient key never leaked into the spawn env (no provider shadowing).
    assert "sk-ant-shadow" not in repr(env)


def test_codex_uses_openai_global_default(config_home: Path) -> None:
    """
    A ``default: true`` openai provider routes the codex harness.

    Asserts the codex gateway vars plus ``HARNESS_CODEX_WIRE_API`` defaulting
    to ``responses``. Failure means codex is not picking up the openai-family
    default, or the wire-API default regressed.
    """
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="codex")

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://openai.example.com/v1"
    assert env["HARNESS_CODEX_GATEWAY_HOST"] == "https://openai.example.com"
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    assert env["HARNESS_CODEX_MODEL"] == "gpt-default-model"
    # Codex defaults to the Responses wire API when the family omits wire_api.
    assert env["HARNESS_CODEX_WIRE_API"] == "responses"


def _brokered_codex_spec(
    source: CredentialSourceSpec, *, host: str, response_path: str
) -> tuple[AgentSpec, OSEnvSandboxSpec, CredentialProxyEntry]:
    binding = CredentialProxyEntry(
        host=host,
        scheme="bearer",
        source=source,
        inject_env=["OMNIGENT_CODEX_GATEWAY_TOKEN"],
    )
    sandbox = OSEnvSandboxSpec(
        type="darwin_seatbelt",
        egress_rules=[f"POST {host}{response_path}"],
        credential_proxy=CredentialProxySpec(entries=[binding]),
    )
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=sandbox))
    spec.executor.config.update(web_search=False, disable_native_tools=True, broker_gateway=True)
    return spec, sandbox, binding


@pytest.mark.parametrize("broker_gateway", [None, False], ids=["absent", "disabled"])
def test_codex_nonbrokered_credentials_rejected_before_provider_resolution(
    monkeypatch: pytest.MonkeyPatch,
    broker_gateway: bool | None,
) -> None:
    from unittest.mock import Mock

    from omnigent.runtime import workflow

    spec, _, binding = _brokered_codex_spec(
        CredentialSourceSpec(kind="unix_socket", path="/private/model-token.sock"),
        host="openai.example.com",
        response_path="/v1/responses",
    )
    if broker_gateway is None:
        spec.executor.config.pop("broker_gateway")
    else:
        spec.executor.config["broker_gateway"] = broker_gateway
    binding.inject_env = ["UNRELATED_TOKEN"]
    resolve_provider = Mock()
    monkeypatch.setattr(workflow, "_resolve_provider_for_build", resolve_provider)
    with pytest.raises(OmnigentError, match="credential_proxy"):
        _build_codex_spawn_env(spec)
    resolve_provider.assert_not_called()


def test_codex_gateway_binding_uses_only_placeholder_auth(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.inner import codex_harness

    monkeypatch.setenv("HARNESS_CODEX_DIRECT_GATEWAY_AUTH", "true")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE", "/private/profile.ini")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", "/private/profile.ini")
    monkeypatch.setenv(
        "HARNESS_CODEX_GATEWAY_AUTH_CONFIG", json.dumps({"command": "other-helper"})
    )
    _write_config(config_home, _openai_default_config())
    spec, _, binding = _brokered_codex_spec(
        CredentialSourceSpec(
            kind="unix_socket", path="/private/model-token.sock", refresh_interval_seconds=300
        ),
        host="openai.example.com",
        response_path="/v1/responses",
    )

    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == BROKERED_CODEX_AUTH_COMMAND
    assert env["HARNESS_CODEX_BROKERED_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_ENABLE_WEB_SEARCH"] == "false"
    assert env["HARNESS_CODEX_DISABLE_NATIVE_TOOLS"] == "true"
    assert "/private/model-token.sock" not in env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"]
    assert env["HARNESS_CODEX_GATEWAY_AUTH_CONFIG"] == ""
    assert env["HARNESS_CODEX_DIRECT_GATEWAY_AUTH"] == ""
    assert env["HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE"] == ""
    merged = _build_harness_spawn_env(env)
    with monkeypatch.context() as child:
        for name in tuple(os.environ):
            if name.startswith("HARNESS_CODEX_"):
                child.delenv(name)
        for name, value in merged.items():
            if name.startswith("HARNESS_CODEX_"):
                child.setenv(name, value)
        child.setenv("OMNIGENT_CODEX_PATH", "/bin/true")
        executor = codex_harness._build_codex_executor()
    config = tomllib.loads("\n".join(executor._codex_config_overrides))
    auth = config["model_providers"]["omnigent_databricks"]["auth"]
    assert auth["command"] == "sh"
    assert auth["args"] == ["-c", BROKERED_CODEX_AUTH_COMMAND]
    assert "DATABRICKS_CONFIG_FILE" not in executor._env

    for value in (None, 0, 1, "true", "false"):
        spec.executor.config["broker_gateway"] = value
        with pytest.raises(HarnessConfigurationError, match="broker_gateway must be a boolean"):
            _build_codex_spawn_env(spec)
    spec.executor.config["broker_gateway"] = True

    for key, unsafe_values in (
        ("web_search", (None, True, "false", 0)),
        ("disable_native_tools", (None, False, "true", 1)),
    ):
        safe_value = spec.executor.config.pop(key)
        with pytest.raises(OmnigentError, match=r"requires executor\.config\.web_search: false"):
            _build_codex_spawn_env(spec)
        for value in unsafe_values:
            spec.executor.config[key] = value
            with pytest.raises(
                OmnigentError, match=r"requires executor\.config\.web_search: false"
            ):
                _build_codex_spawn_env(spec)
        spec.executor.config[key] = safe_value

    config = _openai_default_config()
    config["providers"]["vendor-openai"]["openai"]["base_url"] = (
        "https://openai.example.com:443/v1"
    )
    _write_config(config_home, config)
    assert _build_codex_spawn_env(spec)["HARNESS_CODEX_BROKERED_GATEWAY"] == "true"
    config["providers"]["vendor-openai"]["openai"]["base_url"] = (
        "https://openai.example.com:8443/v1"
    )
    _write_config(config_home, config)
    with pytest.raises(OmnigentError, match="matching HTTPS bearer"):
        _build_codex_spawn_env(spec)
    _write_config(config_home, _openai_default_config())

    binding.host = "other.example.com"
    with pytest.raises(OmnigentError, match="matching HTTPS bearer"):
        _build_codex_spawn_env(spec)
    with pytest.raises(OmnigentError, match="gateway HTTPS provider"):
        _bind_codex_gateway_credential({}, spec)
    _write_config(config_home, {})
    with pytest.raises(OmnigentError, match="gateway HTTPS provider"):
        _apply_codex_provider_env({}, spec, None)


def test_codex_generic_gateway_clears_inherited_structured_auth(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(config_home, _openai_default_config())
    monkeypatch.setenv("HARNESS_CODEX_DIRECT_GATEWAY_AUTH", "true")
    monkeypatch.setenv("HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE", "/private/profile.ini")
    monkeypatch.setenv(
        "HARNESS_CODEX_GATEWAY_AUTH_CONFIG", json.dumps({"command": "other-helper"})
    )
    env = _build_codex_spawn_env(_make_spec(harness="codex"))
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    assert env["HARNESS_CODEX_DIRECT_GATEWAY_AUTH"] == ""
    assert env["HARNESS_CODEX_GATEWAY_AUTH_CONFIG"] == ""
    assert env["HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE"] == ""


def test_locked_codex_gateway_requires_private_renewable_source_and_exact_route(
    config_home: Path,
) -> None:
    _write_config(config_home, _openai_default_config())
    spec, sandbox, binding = _brokered_codex_spec(
        CredentialSourceSpec(
            kind="file", path="/private/model-token", refresh_interval_seconds=300
        ),
        host="openai.example.com",
        response_path="/v1/responses",
    )
    assert _build_codex_spawn_env(spec)["HARNESS_CODEX_BROKERED_GATEWAY"] == "true"

    sandbox.credential_proxy = None
    with pytest.raises(OmnigentError, match="renewable file/socket binding"):
        _build_codex_spawn_env(spec)
    sandbox.credential_proxy = CredentialProxySpec(entries=[binding])

    binding.source = CredentialSourceSpec(kind="command", command="token-command")
    with pytest.raises(OmnigentError, match="renewable file/socket binding"):
        _build_codex_spawn_env(spec)
    binding.source = CredentialSourceSpec(kind="file", path="/private/model-token")
    with pytest.raises(OmnigentError, match="renewable file/socket binding"):
        _build_codex_spawn_env(spec)
    binding.source.refresh_interval_seconds = 300

    sandbox.egress_rules = ["POST openai.example.com/**"]
    with pytest.raises(OmnigentError, match="exact POST Responses"):
        _build_codex_spawn_env(spec)
    sandbox.egress_rules = ["POST other.example.com/v1/responses"]
    with pytest.raises(OmnigentError, match="exact POST Responses"):
        _build_codex_spawn_env(spec)
    sandbox.egress_rules = [
        "POST openai.example.com/v1/responses",
        "POST openai.example.com/v1/responses",
    ]
    with pytest.raises(OmnigentError, match="exact POST Responses"):
        _build_codex_spawn_env(spec)

    sandbox.egress_rules = [
        "POST openai.example.com/v1/responses",
        "POST *.example.com/v1/responses",
    ]
    with pytest.raises(OmnigentError, match="exact POST Responses"):
        _build_codex_spawn_env(spec)

    sandbox.egress_rules = ["POST openai.example.com/v1/responses"]
    config = _openai_default_config()
    config["providers"]["vendor-openai"]["openai"]["base_url"] = (
        "https://openai.example.com:invalid/v1"
    )
    _write_config(config_home, config)
    with pytest.raises(OmnigentError, match="invalid Codex gateway URL"):
        _build_codex_spawn_env(spec)


def test_codex_binding_keeps_ordinary_auth_for_non_reserved_same_host_token() -> None:
    binding = CredentialProxyEntry(
        host="openai.example.com",
        scheme="bearer",
        source=CredentialSourceSpec(kind="env", env="PARENT_TOKEN"),
        inject_env=["OTHER_TOKEN"],
    )
    sandbox = OSEnvSandboxSpec(
        type="darwin_seatbelt",
        egress_rules=["POST openai.example.com/v1/responses"],
        credential_proxy=CredentialProxySpec(entries=[binding]),
    )
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=sandbox))
    ordinary_env = {
        "HARNESS_CODEX_GATEWAY_BASE_URL": "https://openai.example.com/v1",
        "HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "printf %s sk-oai-secret",
    }
    env = ordinary_env.copy()

    _bind_codex_gateway_credential(env, spec)

    assert env == ordinary_env
    assert "HARNESS_CODEX_BROKERED_GATEWAY" not in env


@pytest.mark.parametrize(
    ("settings", "tool_env"),
    [
        ({}, {}),
        (
            {"web_search": False, "disable_native_tools": True},
            {
                "HARNESS_CODEX_ENABLE_WEB_SEARCH": "false",
                "HARNESS_CODEX_DISABLE_NATIVE_TOOLS": "true",
            },
        ),
        ({"web_search": True, "disable_native_tools": False}, {}),
    ],
)
def test_codex_gateway_without_proxy_retains_ordinary_auth(
    config_home: Path, settings: dict[str, object], tool_env: dict[str, str]
) -> None:
    _write_config(config_home, _openai_default_config())
    sandbox = OSEnvSandboxSpec(
        type="darwin_seatbelt",
        egress_rules=["POST openai.example.com/v1/responses"],
    )
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=sandbox))
    spec.executor.config.update(settings)

    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    assert "HARNESS_CODEX_BROKERED_GATEWAY" not in env
    assert {
        key: value
        for key, value in env.items()
        if key in ("HARNESS_CODEX_ENABLE_WEB_SEARCH", "HARNESS_CODEX_DISABLE_NATIVE_TOOLS")
    } == tool_env


@pytest.mark.parametrize(("key", "value"), [("web_search", "false"), ("disable_native_tools", 1)])
def test_codex_tool_switches_reject_non_boolean_values(
    config_home: Path, key: str, value: object
) -> None:
    spec = _make_spec(harness="codex")
    spec.executor.config[key] = value

    with pytest.raises(OmnigentError, match=rf"executor\.config\.{key} must be a boolean"):
        _build_codex_spawn_env(spec)


def test_codex_permissive_switches_keep_operator_restrictions(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HARNESS_CODEX_ENABLE_WEB_SEARCH", "false")
    monkeypatch.setenv("HARNESS_CODEX_DISABLE_NATIVE_TOOLS", "true")
    spec = _make_spec(harness="codex")
    spec.executor.config.update({"web_search": True, "disable_native_tools": False})

    env = _build_harness_spawn_env(_build_codex_spawn_env(spec))

    assert env["HARNESS_CODEX_ENABLE_WEB_SEARCH"] == "false"
    assert env["HARNESS_CODEX_DISABLE_NATIVE_TOOLS"] == "true"


def _parse_bundle(directory: Path, config_yaml: str) -> AgentSpec:
    directory.mkdir()
    (directory / "config.yaml").write_text(config_yaml)
    return parse(directory)


@pytest.mark.parametrize(
    "provider_config", [{}, _openai_default_config()], ids=["codex-login", "key-provider"]
)
@pytest.mark.parametrize(
    ("web_search_yaml", "disable_native_tools_yaml", "tool_env"),
    [
        (
            "false",
            "true",
            {
                "HARNESS_CODEX_ENABLE_WEB_SEARCH": "false",
                "HARNESS_CODEX_DISABLE_NATIVE_TOOLS": "true",
            },
        ),
        ("null", "null", {}),
    ],
    ids=["restrictive", "null"],
)
def test_codex_spec_tool_switches_reach_ordinary_spawn_env(
    config_home: Path,
    tmp_path: Path,
    provider_config: dict[str, object],
    web_search_yaml: str,
    disable_native_tools_yaml: str,
    tool_env: dict[str, str],
) -> None:
    _write_config(config_home, provider_config)
    spec = _parse_bundle(
        tmp_path / "codex-worker",
        f"""\
spec_version: 1
name: codex-worker
prompt: You are a worker.
executor:
  config:
    harness: codex
    disable_native_tools: {disable_native_tools_yaml}
    web_search: {web_search_yaml}
""",
    )

    env = _build_codex_spawn_env(spec)

    assert {
        key: value
        for key, value in env.items()
        if key in ("HARNESS_CODEX_ENABLE_WEB_SEARCH", "HARNESS_CODEX_DISABLE_NATIVE_TOOLS")
    } == tool_env


def test_locked_codex_profile_yaml_builds_brokered_spawn_env(
    config_home: Path, tmp_path: Path
) -> None:
    _write_config(
        config_home,
        {
            "providers": {
                "locked-model": {
                    "kind": "gateway",
                    "openai": {
                        "base_url": "https://model.example.com/cyber/v1",
                        "wire_api": "responses",
                        "auth_command": "false",
                        "models": {"default": "gpt-locked-model"},
                    },
                }
            }
        },
    )
    spec = _parse_bundle(
        tmp_path / "locked-codex",
        """\
spec_version: 1
name: locked-codex
prompt: You are a worker.
executor:
  model: gpt-locked-model
  auth:
    type: provider
    name: locked-model
  config:
    harness: codex
    broker_gateway: true
    web_search: false
    disable_native_tools: true
os_env:
  type: caller_process
  sandbox:
    type: linux_bwrap
    egress_rules:
      - "POST model.example.com/cyber/v1/responses"
    credential_proxy:
      - type: https_bearer
        target: model.example.com
        env: OMNIGENT_CODEX_GATEWAY_TOKEN
        source:
          unix_socket: /private/model-token.sock
          refresh_interval_seconds: 300
""",
    )

    env = _build_codex_spawn_env(spec)

    assert env["HARNESS_CODEX_BROKERED_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_DISABLE_NATIVE_TOOLS"] == "true"
    assert env["HARNESS_CODEX_ENABLE_WEB_SEARCH"] == "false"


@pytest.mark.parametrize("auth_source", ["spec", "global"])
@pytest.mark.parametrize("endpoint_url", [None, "https://openrouter.ai/api/v1"])
def test_codex_inline_api_key_routes_to_declared_endpoint(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    auth_source: str,
    endpoint_url: str | None,
) -> None:
    """Inline auth supplies both the key and endpoint, overriding a default when explicit."""
    _isolate_home_with_codex_config(config_home, monkeypatch)
    api_key = "test-key with ' quotes"
    auth = ApiKeyAuth(api_key=api_key, base_url=endpoint_url)
    if auth_source == "spec":
        _write_config(config_home, _openai_default_config())
    else:
        _write_config(
            config_home,
            {"auth": {"type": "api_key", "api_key": api_key, "base_url": endpoint_url}},
        )
    spec = _make_spec(
        harness="codex",
        model="system.ai.example-model",
        auth=auth if auth_source == "spec" else None,
    )

    env = _build_codex_spawn_env(spec)

    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == (endpoint_url or "https://api.openai.com/v1")
    assert shlex.split(env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"]) == ["printf", "%s", api_key]
    assert env["HARNESS_CODEX_MODEL"] == "system.ai.example-model"
    assert env["HARNESS_CODEX_WIRE_API"] == "responses"


@pytest.mark.parametrize("fragment", [None, "wrong-key"])
def test_codex_resolved_api_key_preserves_literal_dollars(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, fragment: str | None
) -> None:
    """Provider synthesis must not interpret an already-resolved secret as config."""
    _write_config(config_home, {})
    monkeypatch.delenv("OMNIGENT_KEY_FRAGMENT", raising=False)
    if fragment is None:
        monkeypatch.delenv("KEY_FRAGMENT", raising=False)
    else:
        monkeypatch.setenv("KEY_FRAGMENT", fragment)
    api_key = "test-$KEY_FRAGMENT-'quoted'"
    spec = _make_spec(harness="codex", model="test-model", auth=ApiKeyAuth(api_key=api_key))

    env = _build_codex_spawn_env(spec)

    assert shlex.split(env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"]) == ["printf", "%s", api_key]


def test_codex_rejects_chat_only_openrouter_before_harness_spawn(config_home: Path) -> None:
    """A chat-only OpenRouter route fails before Codex can make a bad request."""
    _write_config(
        config_home,
        {
            "providers": {
                "openrouter": {
                    "kind": "gateway",
                    "default": True,
                    "openai": _key_family(
                        "https://openrouter.ai/api/v1",
                        "sk-or-test",
                        "stealth/ox-alpha",
                        wire_api="chat",
                    ),
                }
            }
        },
    )
    spec = _make_spec(harness="codex")

    with pytest.raises(OmnigentError) as raised:
        _build_codex_spawn_env(spec, workdir=None)

    message = str(raised.value).lower()
    assert "codex" in message
    assert "chat" in message
    assert "responses" in message
    assert "openrouter.ai/api/v1" in message


def test_codex_accepts_explicit_responses_wire_at_same_provider_url(config_home: Path) -> None:
    """The chat-wire guard does not reject a Responses-capable route by vendor name."""
    _write_config(
        config_home,
        {
            "providers": {
                "openrouter": {
                    "kind": "gateway",
                    "default": True,
                    "openai": _key_family(
                        "https://openrouter.ai/api/v1",
                        "sk-or-test",
                        "openai/gpt-5",
                        wire_api="responses",
                    ),
                }
            }
        },
    )
    spec = _make_spec(harness="codex")

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://openrouter.ai/api/v1"
    assert env["HARNESS_CODEX_WIRE_API"] == "responses"


def test_codex_falls_back_to_first_available_openai_credential(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A configured-but-not-default openai credential routes the codex head at spawn.

    The headline fix: a user who configured an openai-family credential via
    ``omnigent setup`` (a Databricks workspace, or any key/gateway) but never
    marked it ``default`` would otherwise launch Debby's GPT (codex) head with NO
    credential — codex's own "Invalid API key". The spawn-env builder now falls
    back to the first credential that can serve the head's family, so the head
    launches. This lives in the RUNNER — every launch surface (CLI, web UI, a
    remote host) funnels through the spawn-env build — and resolves per spawn:
    nothing is written to the user's config.

    HOME is isolated and OPENROUTER cleared so the only openai-family credential
    in play is the configured-but-not-default one (no ambient login/key shadows
    the fallback).
    """
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    config = {
        "providers": {
            "vendor-openai": {  # configured, but NOT marked default
                "kind": "key",
                "openai": _key_family(
                    "https://openai.example.com/v1",
                    "sk-oai-secret",
                    "gpt-default-model",
                ),
            }
        }
    }
    _write_config(config_home, config)
    before = (config_home / "config.yaml").read_text()
    spec = _make_spec(harness="codex")  # unpinned, no auth — like Debby's GPT head

    env = _build_codex_spawn_env(spec, workdir=None)

    # The fallback credentialed the head — full gateway wiring, same as a default.
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://openai.example.com/v1"
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    # Resolved per spawn — the user's config is NOT mutated (no default written).
    assert (config_home / "config.yaml").read_text() == before
    # The fallback is spawn-only: the readout-style resolver (flag off, the
    # default) still returns nothing, so /model won't show an unchosen default.
    assert _resolve_provider_for_build(spec, harness_type="codex") is None


def test_claude_sdk_falls_back_to_first_available_anthropic_credential(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A configured-but-not-default anthropic credential routes the BRAIN head at spawn.

    The brain-head counterpart to the codex fallback — Debby's Claude head /
    Polly's claude-sdk brain, the most-used surface. With an anthropic
    credential configured but never marked default, the spawn-env builder falls
    back to it via the same `first_available_provider`, so the brain launches
    instead of hitting api.anthropic.com with no key. Resolved per spawn; the
    config is not mutated; the readout resolver (`for_launch=False`) still
    returns `None`. HOME is isolated so a real CLI login can't shadow the test.
    """
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    config = {
        "providers": {
            "vendor-anthropic": {  # configured, but NOT marked default
                "kind": "key",
                "anthropic": _key_family(
                    "https://anthropic.example.com/v1",
                    "sk-ant-secret",
                    "claude-default-model",
                ),
            }
        }
    }
    _write_config(config_home, config)
    before = (config_home / "config.yaml").read_text()
    spec = _make_spec(harness="claude-sdk")  # unpinned, no auth — like Debby's Claude head

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"
    assert (config_home / "config.yaml").read_text() == before
    assert _resolve_provider_for_build(spec, harness_type="claude-sdk") is None


@pytest.mark.parametrize("model", ["databricks-claude-opus-4-8", "system.ai.claude-opus-4-8"])
def test_databricks_model_id_alone_launches_claude_sdk_on_the_gateway(
    config_home: Path, model: str
) -> None:
    """A spec with no auth whose model is a Databricks id launches through Databricks.

    sys_session_send localizes a gateway child's model to the ``system.ai.``
    spelling, so that spelling must route like the legacy one.
    """
    spec = _make_spec(harness="claude-sdk", model=model)

    provider = _resolve_provider_for_build(spec, harness_type="claude-sdk", for_launch=True)
    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert provider is not None and provider.kind == "databricks"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"


@pytest.fixture
def managed_claude_settings(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Use an isolated enterprise Claude credential instead of host settings."""
    settings = config_home / "managed-settings.json"
    settings.write_text(json.dumps({"apiKeyHelper": "printf %s managed-token"}))
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (settings,))
    return settings


@pytest.mark.parametrize("configured_subscription", [True, False])
@pytest.mark.parametrize("credential", ["helper", "gateway"])
def test_claude_sdk_managed_credential_beats_unselected_saved_key(
    config_home: Path,
    managed_claude_settings: Path,
    configured_subscription: bool,
    credential: str,
) -> None:
    """An unpinned SDK parent keeps the CLI's managed auth and model."""
    if credential == "gateway":
        managed_claude_settings.write_text(json.dumps({"env": {"CLAUDE_CODE_USE_GATEWAY": "1"}}))
    providers: dict[str, object] = {
        "anthropic": {
            "kind": "key",
            "anthropic": _key_family(
                "https://api.anthropic.com", "saved-key", "unrelated-saved-model"
            ),
        }
    }
    if configured_subscription:
        providers["claude-subscription"] = {"kind": "subscription", "cli": "claude"}
    _write_config(config_home, {"providers": providers})
    before = (config_home / "config.yaml").read_text()
    spec = _make_spec(harness="claude-sdk")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert not any(key.startswith("HARNESS_CLAUDE_SDK_GATEWAY") for key in env)
    assert "HARNESS_CLAUDE_SDK_API_KEY_HELPER" not in env
    assert "HARNESS_CLAUDE_SDK_MODEL" not in env
    for for_launch in (True, False):
        provider = _resolve_provider_for_build(
            spec, harness_type="claude-sdk", for_launch=for_launch
        )
        assert provider is not None
        assert provider.kind == "subscription"
        assert provider.cli == "claude"
    assert (config_home / "config.yaml").read_text() == before


def test_claude_sdk_managed_fallback_preserves_spec_model(
    config_home: Path, managed_claude_settings: Path
) -> None:
    """Letting the CLI own auth must not remove an explicitly pinned model."""
    _write_config(
        config_home,
        {
            "providers": {
                "anthropic": {
                    "kind": "key",
                    "anthropic": _key_family(
                        "https://api.anthropic.com", "saved-key", "unrelated-saved-model"
                    ),
                },
                "claude-subscription": {"kind": "subscription", "cli": "claude"},
            }
        },
    )
    spec = _make_spec(harness="claude-sdk", model="managed-pinned-model")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "managed-pinned-model"
    assert "HARNESS_CLAUDE_SDK_GATEWAY" not in env


@pytest.mark.parametrize("harness", ["claude-native", "native-claude"])
def test_claude_sdk_managed_fallback_does_not_change_native_resolution(
    config_home: Path, managed_claude_settings: Path, harness: str
) -> None:
    """Native Claude retains its own fallback despite sharing the SDK adapter."""
    _write_config(
        config_home,
        {"providers": {"claude-subscription": {"kind": "subscription", "cli": "claude"}}},
    )

    assert (
        _resolve_provider_for_build(
            _make_spec(harness=harness), harness_type="claude-sdk", actual_harness=harness
        )
        is None
    )


@pytest.mark.parametrize("selection", ["named", "default"])
def test_claude_sdk_explicit_provider_beats_managed_fallback(
    config_home: Path, managed_claude_settings: Path, selection: str
) -> None:
    """Managed CLI credentials do not override an intentional provider choice."""
    key_provider: dict[str, object] = {
        "kind": "key",
        "anthropic": _key_family("https://selected.example.com", "selected-key", "selected-model"),
    }
    if selection == "default":
        key_provider["default"] = ["anthropic"]
    _write_config(config_home, {"providers": {"selected": key_provider}})
    spec = _make_spec(
        harness="claude-sdk",
        auth=ProviderAuth(name="selected") if selection == "named" else None,
    )

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://selected.example.com"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s selected-key"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "selected-model"


def test_claude_sdk_managed_url_without_credentials_keeps_saved_key_fallback(
    config_home: Path, managed_claude_settings: Path
) -> None:
    """A managed endpoint alone cannot authenticate the SDK parent."""
    managed_claude_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://managed.example.com"}})
    )
    _write_config(
        config_home,
        {
            "providers": {
                "anthropic": {
                    "kind": "key",
                    "anthropic": _key_family(
                        "https://api.anthropic.com", "saved-key", "saved-model"
                    ),
                },
                "claude-subscription": {"kind": "subscription", "cli": "claude"},
            }
        },
    )

    env = _build_claude_sdk_spawn_env(_make_spec(harness="claude-sdk"), workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s saved-key"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "saved-model"


def test_for_launch_gates_legacy_databricks_synthesis(config_home: Path) -> None:
    """
    A legacy Databricks credential is folded into a synthesized provider only
    for a launch.

    A legacy ``executor.profile`` resolves to a synthesized ``databricks``
    provider when ``for_launch=True`` (the spawn-env builders), but the readout
    resolver (``for_launch=False``, the default — used by ``/model`` / cost)
    returns ``None``. This locks the new gating so the readout never presents a
    synthesized provider for a legacy profile the way a launch routes one.
    """
    _write_config(config_home, {})
    spec = _make_spec(harness="codex", model="some-model", profile="legacy-profile")

    # Readout: strict — the legacy profile is NOT synthesized into a provider.
    assert _resolve_provider_for_build(spec, harness_type="codex") is None
    # Launch: the legacy profile resolves to a synthesized databricks provider.
    launch = _resolve_provider_for_build(spec, harness_type="codex", for_launch=True)
    assert launch is not None
    assert launch.kind == "databricks"
    assert launch.profile == "legacy-profile"


def test_openai_agents_uses_openai_global_default(config_home: Path) -> None:
    """
    A ``default: true`` openai provider routes the openai-agents-sdk harness.

    Unlike the gateway harnesses, openai-agents takes the API key directly
    (``HARNESS_OPENAI_AGENTS_API_KEY``) with no ``DATABRICKS`` enable flag.
    Failure means the openai-agents builder's early-return provider branch is
    not firing, or the key/base_url/model are mis-emitted.
    """
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="openai-agents")

    env = _build_openai_agents_sdk_spawn_env(spec)

    assert env["HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL"] == "https://openai.example.com/v1"
    # Static key → passed directly (not as an auth command) for this harness.
    assert env["HARNESS_OPENAI_AGENTS_API_KEY"] == "sk-oai-secret"
    assert env["HARNESS_OPENAI_AGENTS_MODEL"] == "gpt-default-model"
    # No DATABRICKS enable flag for this harness (executor takes key directly).
    assert "HARNESS_OPENAI_AGENTS_DATABRICKS" not in env


@pytest.mark.parametrize(
    ("use_responses", "expected"),
    [("False", "false"), ("True", "true")],
)
def test_openai_agents_provider_preserves_use_responses_flag(
    config_home: Path, use_responses: str, expected: str
) -> None:
    """The provider early-return path also interprets stringified flags."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(
        harness="openai-agents",
        model="gpt-test",
        use_responses=use_responses,
    )

    env = _build_openai_agents_sdk_spawn_env(spec)

    assert env["HARNESS_OPENAI_AGENTS_USE_RESPONSES"] == expected


def test_pi_uses_anthropic_global_default(config_home: Path) -> None:
    """
    A ``default: true`` anthropic provider routes the pi harness.

    pi consumes both families: it emits a JSON ``BASE_URLS`` object keyed by
    pi's own family names. With only the anthropic family configured, the
    JSON carries just the ``claude`` key. Failure means pi's both-families
    handling regressed or the JSON keying is wrong.
    """
    _write_config(config_home, _anthropic_default_config())
    spec = _make_spec(harness="pi")

    env = _build_pi_spawn_env(spec, workdir=None)

    assert env["HARNESS_PI_GATEWAY"] == "true"
    # pi keys the base-URL JSON by its own family names ("claude" / "openai").
    assert env["HARNESS_PI_GATEWAY_BASE_URLS"] == (
        '{"claude": "https://anthropic.example.com/v1"}'
    )
    assert env["HARNESS_PI_GATEWAY_HOST"] == "https://anthropic.example.com"
    assert env["HARNESS_PI_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"
    assert env["HARNESS_PI_MODEL"] == "claude-default-model"


def test_pi_gateway_routing_log_reports_the_resolved_base_url(
    config_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """
    The runner's routing log reports pi's plural ``_BASE_URLS`` key.

    pi's generic-provider path emits only ``HARNESS_PI_GATEWAY_BASE_URLS``
    (per-family JSON), so a log that reads just the singular
    ``HARNESS_PI_GATEWAY_BASE_URL`` says ``base_url=None`` on a run that
    routed fine. Failure means that fallback is gone and the line is
    misleading again.
    """
    from omnigent.runner.app import _build_spawn_env_from_spec

    _write_config(config_home, _anthropic_default_config())

    with caplog.at_level(logging.INFO, logger="omnigent.runner.app"):
        env = _build_spawn_env_from_spec(_make_spec(harness="pi"), "pi")

    assert env is not None
    assert "HARNESS_PI_GATEWAY_BASE_URL" not in env  # only the plural key is set
    line = next(
        rec.getMessage() for rec in caplog.records if "gateway routing" in rec.getMessage()
    )
    # Compare against the env value itself: the line must carry the plural
    # key's URLs, not just some host substring.
    assert f"base_url={env['HARNESS_PI_GATEWAY_BASE_URLS']}" in line


def test_pi_threads_generic_openai_wire_api(config_home: Path) -> None:
    """Pi routes a generic OpenAI provider using configured wire metadata."""
    config = _openai_default_config()
    provider = config["providers"]["vendor-openai"]
    provider["openai"] = _key_family(
        "https://openai.example.com/v1",
        "sk-oai-secret",
        "gpt-default-model",
        wire_api="responses",
    )
    _write_config(config_home, config)

    env = _build_pi_spawn_env(_make_spec(harness="pi"), workdir=None)

    assert env["HARNESS_PI_GATEWAY_OPENAI_WIRE_API"] == "responses"


# ── Named ProviderAuth selection ───────────────────────────────────────────


def test_named_provider_auth_selects_provider_over_global_default(config_home: Path) -> None:
    """
    ``executor.auth: {type: provider, name: X}`` selects X over the default.

    The config has TWO anthropic ``key`` providers: a ``default: true`` one
    and a non-default ``named`` one. A spec naming the non-default provider
    must route through it, proving the named branch beats the global-default
    branch. Failure means the named ProviderAuth lookup is ignored and the
    global default wins (wrong endpoint + key).
    """
    config: dict[str, object] = {
        "providers": {
            "vendor-default": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family(
                    "https://default.example.com/v1", "sk-default", "default-model"
                ),
            },
            "vendor-named": {
                "kind": "key",
                "anthropic": _key_family(
                    "https://named.example.com/v1", "sk-named", "named-model"
                ),
            },
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="claude-sdk", auth=ProviderAuth(name="vendor-named"))

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # The NAMED provider, not the default, supplies the endpoint + key.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://named.example.com/v1"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-named"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "named-model"


def test_named_provider_auth_missing_provider_fails_loud(config_home: Path) -> None:
    """
    A ProviderAuth naming an undeclared provider raises a clear error.

    Failure (no raise) means a typo'd / unconfigured provider name would
    silently fall through to ambient credentials instead of failing loud.
    """
    _write_config(config_home, _anthropic_default_config())
    spec = _make_spec(harness="claude-sdk", auth=ProviderAuth(name="does-not-exist"))

    with pytest.raises(HarnessConfigurationError, match="does-not-exist") as raised:
        _build_claude_sdk_spawn_env(spec, workdir=None)
    assert "executor.auth.name" in raised.value.client_message
    assert "does-not-exist" not in raised.value.client_message


def test_named_provider_auth_survives_inference_config_overlay(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    ``executor.auth: {type: provider, name: X}`` finds the local provider even
    when ``OMNIGENT_INFERENCE_CONFIG`` is active and would otherwise displace it.

    Regression guard for OMNI-11616.  The Databricks App server sets
    ``OMNIGENT_INFERENCE_CONFIG`` with its own server-side providers.
    ``load_runtime_inference_config`` overlays those providers on top of the
    user's ``~/.omnigent/config.yaml``, wiping the user's custom gateway entry.
    A custom agent spec that explicitly names this provider via
    ``executor.auth: {type: provider, name: databricks-uc-gateway}`` must still
    be routed through it — the overlay should not prevent the user's own
    explicitly-declared provider from being used.

    The fix in ``_resolve_provider_for_build``: when the provider is absent from
    the overlay config, fall back to the raw local config and try there.  This
    lets the explicit ``ProviderAuth`` win; server harness-bindings (the
    ``resolve_bound_provider`` early-return path) still take precedence.
    """
    import json

    # User's ~/.omnigent/config.yaml has their custom gateway provider.
    _write_config(
        config_home,
        {
            "providers": {
                "databricks-uc-gateway": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": (
                            "https://fevm-srijit-nair-ci-demo.cloud.databricks.com"
                            "/ai-gateway/anthropic"
                        ),
                        "auth_command": (
                            "env -u DATABRICKS_CONFIG_PROFILE "
                            "databricks auth token -p ci-demo | jq -r .access_token"
                        ),
                        "models": {"default": "databricks-claude-sonnet-4-5"},
                    },
                }
            }
        },
    )

    # The managed sandbox sets OMNIGENT_INFERENCE_CONFIG with server-side
    # providers that do NOT include 'databricks-uc-gateway'.
    server_inference = {
        "providers": {
            "some-server-gateway": {
                "kind": "gateway",
                "anthropic": {
                    "base_url": "https://server.databricks.com/ai-gateway/anthropic",
                    "auth_command": "echo server-token",
                    "models": {"default": "server-model"},
                },
            }
        },
        "inference": {},
    }
    inference_path = tmp_path / "inference.json"
    inference_path.write_text(json.dumps(server_inference))
    monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(inference_path))

    spec = _make_spec(harness="claude-sdk", auth=ProviderAuth(name="databricks-uc-gateway"))

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # The user's custom gateway provider must win.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert (
        env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"]
        == "https://fevm-srijit-nair-ci-demo.cloud.databricks.com/ai-gateway/anthropic"
    )
    assert "databricks auth token -p ci-demo" in env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"]
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "databricks-claude-sonnet-4-5"
    # The server's gateway must not have leaked in.
    assert "server.databricks.com" not in env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"]


# ── Per-family selection through the spawn path ─────────────────────────────


def test_per_family_defaults_route_independently(config_home: Path) -> None:
    """
    An anthropic default and an openai default coexist and route per-family.

    With BOTH a ``default: true`` anthropic provider and a ``default: true``
    openai provider configured, claude-sdk must get the anthropic base_url
    and codex must get the openai base_url — proving per-family selection
    flows all the way through the spawn path. Failure means the harness→family
    resolution is wrong (e.g. claude-sdk picking the openai default).
    """
    config: dict[str, object] = {
        "providers": {
            "vendor-anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family(
                    "https://anthropic.example.com/v1", "sk-ant", "claude-model"
                ),
            },
            "vendor-openai": {
                "kind": "key",
                "default": True,
                "openai": _key_family("https://openai.example.com/v1", "sk-oai", "gpt-model"),
            },
        }
    }
    _write_config(config_home, config)

    claude_env = _build_claude_sdk_spawn_env(_make_spec(harness="claude-sdk"), workdir=None)
    codex_env = _build_codex_spawn_env(_make_spec(harness="codex"), workdir=None)

    # claude-sdk resolves the anthropic family's default, not the openai one.
    assert claude_env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    assert claude_env["HARNESS_CLAUDE_SDK_MODEL"] == "claude-model"
    # codex resolves the openai family's default, not the anthropic one.
    assert codex_env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://openai.example.com/v1"
    assert codex_env["HARNESS_CODEX_MODEL"] == "gpt-model"


# ── Spec model overrides the family default ────────────────────────────────


def test_spec_model_beats_family_default(config_home: Path) -> None:
    """
    A spec-level model wins over the provider family's ``models.default``.

    Failure means the provider branch clobbers an explicit ``executor.model``
    with the family default — the spec must always win for the model.
    """
    _write_config(config_home, _anthropic_default_config())
    spec = _make_spec(harness="claude-sdk", model="spec-chosen-model")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # The provider branch fired (gateway base_url is set) — so this is not a
    # vacuous pass where the model is simply the spec's because no provider
    # ran. The base_url proves the provider was selected despite a spec model.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    # Spec model wins; the family default ("claude-default-model") is ignored.
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "spec-chosen-model"


# ── Catalog default model fallback (no spec model, no provider default) ─────


def _key_family_no_model(base_url: str, api_key: str) -> dict[str, object]:
    """
    Build a provider-family block with NO ``models.default``.

    Mirrors the reported bug: a ``key`` provider with only ``base_url`` +
    credential and no ``models`` block.

    :param base_url: Family endpoint base URL, e.g.
        ``"https://api.anthropic.com"``.
    :param api_key: Inline static key value, e.g. ``"sk-ant-secret"``.
    :returns: A family mapping with no ``models`` key.
    """
    return {"base_url": base_url, "api_key": api_key}


@pytest.mark.parametrize(
    ("provider_name", "catalog_family"),
    [("anthropic", "claude"), ("openai", "openai")],
)
def test_catalog_default_fails_clearly_when_discovery_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
    catalog_family: str,
) -> None:
    """Known-family runtime defaults fail clearly without catalog data."""
    from omnigent.errors import OmnigentError

    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda _provider: [])

    with pytest.raises(
        OmnigentError,
        match=r"Set 'executor.model'.*provider 'models.default'.*retry",
    ):
        _resolve_catalog_default_model(
            provider_name,
            catalog_family,
            context=f"provider family {provider_name!r}",
        )


def test_claude_sdk_falls_back_to_catalog_default_model(config_home: Path) -> None:
    """
    An anthropic ``key`` provider with no ``models.default`` resolves a
    catalog default model instead of failing loud.

    This is the reported bug: the spec sets no model and the provider's
    anthropic family declares no ``models.default``. Rather than raising,
    the builder must emit ``HARNESS_CLAUDE_SDK_MODEL`` equal to the bundled
    catalog's default anthropic model — proving the gateway path still gets
    a real model. The base_url assertion proves the provider branch fired
    (not a vacuous pass).
    """
    config: dict[str, object] = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family_no_model("https://api.anthropic.com", "sk-ant-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="claude-sdk")  # no auth, no model, no provider default

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    catalog_default = _CATALOG_DEFAULTS[("anthropic", "claude")]
    # The provider branch fired (gateway base_url set) AND the model came
    # from the catalog, not from a provider/spec default and not a failure.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://api.anthropic.com"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == catalog_default
    # The generic provider routes through the vendor-neutral GATEWAY
    # transport: enable flag + a real bearer-token command are emitted,
    # and crucially NO Databricks-branded transport var leaks (the
    # "inherited wart" this rename removed). The only Databricks-named
    # var that may ever appear is the profile, which is absent here
    # because this is a key provider, not a databricks-kind one.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"
    assert not any(k.startswith("HARNESS_CLAUDE_SDK_DATABRICKS") for k in env)


def test_codex_falls_back_to_catalog_default_model(config_home: Path) -> None:
    """
    An openai ``key`` provider with no ``models.default`` resolves the
    catalog default for the codex harness.

    Proves the openai-family fallback path: codex must emit
    ``HARNESS_CODEX_MODEL`` equal to the catalog's default openai model
    (a ``gpt-*`` flagship, not an audio/realtime specialty variant).
    """
    config: dict[str, object] = {
        "providers": {
            "openai": {
                "kind": "key",
                "default": True,
                "openai": _key_family_no_model("https://api.openai.com/v1", "sk-oai-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="codex")

    env = _build_codex_spawn_env(spec, workdir=None)

    catalog_default = _CATALOG_DEFAULTS[("openai", "openai")]
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://api.openai.com/v1"
    assert env["HARNESS_CODEX_MODEL"] == catalog_default


def test_openai_agents_falls_back_to_catalog_default_model(config_home: Path) -> None:
    """
    An openai ``key`` provider with no ``models.default`` resolves the
    catalog default for the openai-agents-sdk harness.

    Proves the analogous fallback in :func:`_apply_provider_to_openai_agents`.
    """
    config: dict[str, object] = {
        "providers": {
            "openai": {
                "kind": "key",
                "default": True,
                "openai": _key_family_no_model("https://api.openai.com/v1", "sk-oai-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="openai-agents")

    env = _build_openai_agents_sdk_spawn_env(spec)

    catalog_default = _CATALOG_DEFAULTS[("openai", "openai")]
    assert env["HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL"] == "https://api.openai.com/v1"
    assert env["HARNESS_OPENAI_AGENTS_MODEL"] == catalog_default


def test_qwen_uses_openai_global_default(config_home: Path) -> None:
    """
    A ``default: true`` openai provider routes the qwen harness.

    Qwen consumes the openai family (OpenAI-compatible wire), so it should
    emit env vars for gateway configuration.
    """
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="qwen")

    env = _build_qwen_spawn_env(spec, workdir=None)

    # qwen uses OpenAI-compatible provider routing via HARNESS_QWEN_GATEWAY
    assert env["HARNESS_QWEN_GATEWAY"] == "true"
    # The base URL host is the origin of the gateway endpoint
    assert env["HARNESS_QWEN_GATEWAY_HOST"] == "https://openai.example.com"
    assert env["HARNESS_QWEN_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    # Model comes from provider's default_model
    assert env["HARNESS_QWEN_MODEL"] == "gpt-default-model"


def test_goose_spawn_env_forwards_model_and_no_gateway(config_home: Path) -> None:
    """The headless goose builder forwards a spec model as ``HARNESS_GOOSE_MODEL``
    and wires NO provider/gateway credential (Goose owns its own auth)."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="goose", model="claude-haiku-4-5")

    env = _build_goose_spawn_env(spec, workdir=None)

    assert env["HARNESS_GOOSE_MODEL"] == "claude-haiku-4-5"
    # Unlike qwen, goose emits no gateway/provider env (uses goose configure).
    assert not any(k.startswith("HARNESS_GOOSE_GATEWAY") for k in env)
    assert "OPENAI_API_KEY" not in env and "GOOSE_PROVIDER" not in env


def test_goose_spawn_env_drops_databricks_model(config_home: Path) -> None:
    """A ``databricks-*`` model isn't a valid Goose model id, so it's dropped
    (provider/model then come from the user's goose config)."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="goose", model="databricks-claude-opus-4-8")

    env = _build_goose_spawn_env(spec, workdir=None)

    assert "HARNESS_GOOSE_MODEL" not in env


def test_goose_spawn_env_no_model_is_empty(config_home: Path) -> None:
    """With no spec model, goose falls back entirely to its ambient config."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="goose")

    env = _build_goose_spawn_env(spec, workdir=None)

    assert "HARNESS_GOOSE_MODEL" not in env


def test_qwen_falls_back_to_catalog_default_model(config_home: Path) -> None:
    """
    An openai ``key`` provider with no ``models.default`` resolves the
    catalog default for the qwen harness.

    Proves the analogous fallback in :func:`_build_qwen_spawn_env`.
    """
    config: dict[str, object] = {
        "providers": {
            "openai": {
                "kind": "key",
                "default": True,
                "openai": _key_family_no_model("https://api.openai.com/v1", "sk-oai-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="qwen")

    env = _build_qwen_spawn_env(spec, workdir=None)

    catalog_default = _CATALOG_DEFAULTS[("openai", "openai")]
    # qwen uses the single gateway base URL (not JSON object like pi)
    assert env["HARNESS_QWEN_GATEWAY_BASE_URL"] == "https://api.openai.com/v1"
    assert env["HARNESS_QWEN_MODEL"] == catalog_default


def test_pi_falls_back_to_catalog_default_model(config_home: Path) -> None:
    """
    An anthropic ``key`` provider with no ``models.default`` resolves the
    catalog default for the pi harness (anthropic auth-source family).

    pi prefers the anthropic family for auth, so the model fallback must
    come from the anthropic catalog default.
    """
    config: dict[str, object] = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family_no_model("https://api.anthropic.com", "sk-ant-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="pi")

    env = _build_pi_spawn_env(spec, workdir=None)

    catalog_default = _CATALOG_DEFAULTS[("anthropic", "claude")]
    assert env["HARNESS_PI_MODEL"] == catalog_default


def test_provider_default_beats_catalog_default(config_home: Path) -> None:
    """
    A provider's ``models.default`` still wins over the catalog default.

    The catalog fallback is the LAST resort: when the provider declares a
    ``models.default`` it must be used unchanged, never overridden by the
    catalog. Failure means the precedence (provider default > catalog
    default) regressed.
    """
    _write_config(config_home, _anthropic_default_config())  # declares "claude-default-model"
    spec = _make_spec(harness="claude-sdk")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # The provider's explicit default is used, not the catalog's.
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "claude-default-model"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] != _CATALOG_DEFAULTS[("anthropic", "claude")]


def test_spec_model_beats_catalog_default(config_home: Path) -> None:
    """
    A spec-level model still wins when the provider has no ``models.default``.

    The spec model is the highest-precedence source; the catalog fallback
    must not fire when the spec already named a model.
    """
    config: dict[str, object] = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": _key_family_no_model("https://api.anthropic.com", "sk-ant-secret"),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="claude-sdk", model="spec-chosen-model")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # Provider branch fired (base_url set) but the spec model wins.
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://api.anthropic.com"
    assert env["HARNESS_CLAUDE_SDK_MODEL"] == "spec-chosen-model"


# ── databricks-kind provider routes through the profile/ucode path ──────────


def test_databricks_kind_default_routes_through_profile(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A ``databricks``-kind default routes via the profile/ucode path.

    A databricks-kind provider carries a ``profile`` (no inline families), so
    the provider branch must set ``HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE`` to
    that profile and the enable flag — NOT a raw gateway base_url. ucode
    enrichment is stubbed to a no-op so the test asserts only the profile
    wiring this branch owns. Failure means a databricks-kind provider stopped
    delegating to the existing ucode path (breaking nessie / the Databricks
    coding agent).
    """
    config: dict[str, object] = {
        "providers": {
            "dbx": {
                "kind": "databricks",
                "default": True,
                "profile": "my-dbx-profile",
            }
        }
    }
    _write_config(config_home, config)
    # Stub ucode enrichment: it would otherwise read ~/.databrickscfg + ucode
    # state for the profile. We assert the profile wiring this branch owns,
    # independent of whether ucode state exists on the test machine.
    import omnigent.runtime.workflow as workflow_mod

    def _noop_ucode(env: dict[str, str], profile: str | None, *, harness_type: str) -> None:
        # Record the profile passed through so the test can confirm delegation.
        if profile is not None:
            env["_TEST_UCODE_PROFILE"] = profile

    monkeypatch.setattr(workflow_mod, "configure_agent_harness_with_ucode", _noop_ucode)
    spec = _make_spec(harness="claude-sdk")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    # The profile is set (not a raw gateway base_url) and delegated to ucode.
    assert env["HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE"] == "my-dbx-profile"
    assert env["_TEST_UCODE_PROFILE"] == "my-dbx-profile"
    # No raw gateway base_url for a databricks-kind provider.
    assert "HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL" not in env


# ── Backwards-compat: no provider configured ───────────────────────────────


def test_no_provider_api_key_path_unchanged(config_home: Path) -> None:
    """
    With NO provider configured, the existing api_key path is untouched.

    A spec with ``ApiKeyAuth`` and no ``providers:`` block must still emit
    ``HARNESS_CLAUDE_SDK_API_KEY_HELPER`` and NO provider gateway vars.
    Failure means the provider branch is firing when it shouldn't (and
    swallowing the api_key path), or provider vars leak in.
    """
    _write_config(config_home, {})  # empty config — no providers
    spec = _make_spec(harness="claude-sdk", model=None, auth=ApiKeyAuth(api_key="sk-direct"))

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    # Existing api_key path emits exactly what it did before.
    assert env["HARNESS_CLAUDE_SDK_API_KEY_HELPER"] == "printf %s sk-direct"
    # No provider gateway vars leak in (the provider branch did not fire).
    assert "HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL" not in env
    assert "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND" not in env
    # api_key auth does not trigger Databricks routing.
    assert "HARNESS_CLAUDE_SDK_GATEWAY" not in env


def test_codex_legacy_databricks_profile_fails_without_broker_policy(
    config_home: Path,
) -> None:
    """A legacy Databricks route still runs only through the signer."""
    _write_config(config_home, {})
    spec = _make_spec(harness="codex", model="some-model", profile="legacy-profile")

    with pytest.raises(OmnigentError, match="configured provider state"):
        _build_codex_spawn_env(spec, workdir=None)


@pytest.mark.parametrize(
    "failure_kind,repair",
    [
        ("auth_command", "remove that environment override"),
        ("worker_egress", "use model_egress"),
        ("profile", "Set the Databricks provider's 'profile'"),
        ("state", "Codex setup"),
    ],
)
def test_codex_signer_configuration_failures_keep_fixed_repair_guidance(
    monkeypatch: pytest.MonkeyPatch, failure_kind: str, repair: str
) -> None:
    from omnigent.onboarding.provider_config import ProviderEntry
    from omnigent.runtime import workflow

    monkeypatch.delenv("HARNESS_CODEX_GATEWAY_AUTH_COMMAND", raising=False)
    monkeypatch.setattr(workflow, "get_workspace_url_for_profile", lambda profile: None)
    policy = OSEnvSandboxSpec(type="linux_bwrap")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=policy))
    provider = ProviderEntry(
        name="test-provider",
        kind="databricks",
        profile=None if failure_kind == "profile" else "test-profile",
    )
    if failure_kind == "auth_command":
        monkeypatch.setenv("HARNESS_CODEX_GATEWAY_AUTH_COMMAND", "private-command")
    elif failure_kind == "worker_egress":
        policy.egress_rules = ["POST provider.example.test/**"]

    with pytest.raises(CodexSignerConfigurationError) as raised:
        _apply_codex_provider_env({}, spec, provider)
    assert raised.value.code == ErrorCode.INVALID_INPUT
    assert raised.value.http_status == 400
    assert str(raised.value) == raised.value.client_message
    assert repair in raised.value.client_message
    assert "provider.example.test" not in raised.value.client_message
    assert "private-command" not in raised.value.client_message


def test_legacy_profile_still_suppresses_global_default_provider(config_home: Path) -> None:
    """
    A legacy ``profile`` on the spec suppresses the global-default provider.

    A spec declaring the deprecated ``executor.config["profile"]`` is an
    explicit spec-level auth declaration: the no-auth global-default provider
    branch must NOT override it. Failure means a user's global default
    silently hijacks a spec that pinned a legacy profile.
    """
    _write_config(config_home, _openai_default_config())  # global default exists
    spec = _make_spec(harness="codex", model="some-model", profile="legacy-profile")

    with pytest.raises(OmnigentError, match="configured provider state"):
        _build_codex_spawn_env(spec, workdir=None)


def test_codex_spec_databricks_auth_routes_via_synthesized_provider(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A spec ``executor.auth: {type: databricks}`` on codex routes via the
    synthesized-provider path.

    The codex / pi / qwen builders' legacy ``else``-branch was removed; a spec
    ``DatabricksAuth`` now resolves (for a launch) to a synthesized
    ``databricks`` provider that the one databricks apply branch wires. A
    nonexistent profile keeps ucode a no-op, so this deterministically asserts
    the gateway + profile wiring the fold owns (no ``~/.databrickscfg`` needed).
    """
    _write_config(config_home, {})
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    endpoint = "https://workspace.databricks.com/ai-gateway/codex/v1"
    spec = _make_spec(
        harness="codex",
        model="databricks-gpt-5",
        auth=DatabricksAuth(profile="test-dbx-ws"),
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
        model_egress=[
            "POST workspace.databricks.com/ai-gateway/codex/v1/responses",
        ],
    )
    with (
        patch(
            "omnigent.runtime.workflow.get_workspace_url_for_profile",
            return_value="https://workspace.databricks.com",
        ),
        patch(
            "omnigent.runtime.workflow.read_ucode_state",
            return_value=UcodeWorkspaceState(
                workspace_url="https://workspace.databricks.com",
                agents={
                    "codex": UcodeAgentState(
                        model="databricks-gpt-5",
                        base_url=endpoint,
                        auth_command="sh -c arbitrary",
                    )
                },
            ),
        ) as read_provider_state,
    ):
        env = _build_codex_spawn_env(spec, workdir=None)
        read_provider_state.return_value = SimpleNamespace(
            workspace_host="https://provider.example.test",
            agent=lambda name: SimpleNamespace(
                base_url="https://provider.example.test/private-route"
            ),
        )
        with pytest.raises(
            CodexSignerConfigurationError, match="supported trusted model endpoint"
        ) as raised:
            _build_codex_spawn_env(spec, workdir=None)
        assert isinstance(raised.value.__cause__, ValueError)
        assert "Codex setup" in raised.value.client_message
        assert "provider.example.test" not in raised.value.client_message
        assert "private-route" not in raised.value.client_message

    assert env["HARNESS_CODEX_DATABRICKS_PROFILE"] == "test-dbx-ws"
    assert env["HARNESS_CODEX_SIGNER_PROVIDER"] == "databricks-ucode-v1"
    assert env["HARNESS_CODEX_SIGNER_ENDPOINT"] == endpoint
    assert env["HARNESS_CODEX_MODEL_EGRESS"] == (
        '["POST workspace.databricks.com/ai-gateway/codex/v1/responses"]'
    )
    assert "HARNESS_CODEX_GATEWAY" not in env
    assert "HARNESS_CODEX_GATEWAY_AUTH_COMMAND" not in env

    from omnigent.inner import codex_harness
    from omnigent.inner.codex_executor import CodexExecutor
    from omnigent.inner.model_signer import SignerLaunchConfig

    harness_env = {
        **env,
        "OMNIGENT_CODEX_PATH": "/bin/true",
        "DATABRICKS_CONFIG_FILE": "/private/profile.ini",
        "HARNESS_CODEX_DIRECT_GATEWAY_AUTH": "true",
        "HARNESS_CODEX_GATEWAY_AUTH_CONFIG": "not-json",
        "HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE": "/private/profile.ini",
    }
    with monkeypatch.context() as env_patch:
        for name in tuple(os.environ):
            env_patch.delenv(name)
        for name, value in harness_env.items():
            env_patch.setenv(name, value)
        executor = codex_harness._build_codex_executor()

    assert isinstance(executor, CodexExecutor)
    signer = executor._app_session_factory.keywords["signer_launch_config"]
    assert isinstance(signer, SignerLaunchConfig)
    assert signer.endpoint == endpoint
    assert "DATABRICKS_CONFIG_FILE" not in executor._env
    generated = "\n".join(executor._codex_config_overrides)
    assert 'auth={command="sh"' not in generated
    assert "sh -c arbitrary" not in generated


def test_codex_databricks_broker_contains_specs_that_do_not_opt_in(config_home: Path) -> None:
    """An absent OS environment gains worker containment without OS tools."""
    from omnigent.inner.sandbox import _default_sandbox_for_platform
    from omnigent.onboarding.ucode_state import UcodeAgentState, UcodeWorkspaceState

    _write_config(config_home, {})
    endpoint = "https://workspace.databricks.com/ai-gateway/codex/v1"
    spec = _make_spec(
        harness="codex",
        model="databricks-gpt-5",
        auth=DatabricksAuth(profile="test-dbx-ws"),
        os_env=None,
    )
    with (
        patch(
            "omnigent.runtime.workflow.get_workspace_url_for_profile",
            return_value="https://workspace.databricks.com",
        ),
        patch(
            "omnigent.runtime.workflow.read_ucode_state",
            return_value=UcodeWorkspaceState(
                workspace_url="https://workspace.databricks.com",
                agents={"codex": UcodeAgentState(model="databricks-gpt-5", base_url=endpoint)},
            ),
        ),
    ):
        env = _build_codex_spawn_env(spec, workdir=None)

    platform_type = _default_sandbox_for_platform().type
    assert json.loads(env["HARNESS_CODEX_OS_ENV"])["sandbox"]["type"] == platform_type
    assert env.get("HARNESS_CODEX_SIGNER_PROVIDER")
    assert json.loads(env["HARNESS_CODEX_MODEL_EGRESS"]) == [
        "POST workspace.databricks.com/ai-gateway/codex/v1/responses"
    ]
    assert spec.os_env is None


_DIRECT_CATALOG_MODEL = "databricks-gpt-test"


@pytest.fixture
def direct_codex_provider(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, Path]]:
    import urllib.request

    from omnigent.onboarding import providers
    from tests.test_gateway_inference import isolate_gateway_state

    host = "https://workspace.example.test"
    _write_config(
        config_home,
        {"providers": {"dbx": {"kind": "databricks", "profile": "test", "default": True}}},
    )
    for name in tuple(os.environ):
        if name.startswith("DATABRICKS_"):
            monkeypatch.delenv(name)
    profile = config_home / "profile.ini"
    profile.write_text(f"[test]\nhost = {host}\n", encoding="utf-8")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(profile))
    monkeypatch.setattr("omnigent.onboarding.databricks_config._DATABRICKSCFG_PATH", profile)
    # Restore the module-wide catalog stubs and supply a local cache instead.
    monkeypatch.setattr(
        "omnigent.runtime.workflow._resolve_catalog_default_model", _resolve_catalog_default_model
    )
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model", _real_catalog_resolver
    )
    monkeypatch.delenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", raising=False)
    cache = config_home / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    catalog_path = cache / "omnigent" / "model-catalog" / "databricks.json"
    catalog_path.parent.mkdir(parents=True)
    catalog_path.write_text(
        json.dumps(
            {
                "cache_schema_version": 1,
                "catalog_schema_version": 1,
                "source_url": providers._catalog_source_url("databricks"),
                "fetched_at": time.time(),
                "catalog": {
                    "schema_version": 1,
                    "models": {_DIRECT_CATALOG_MODEL: {"mode": "chat"}},
                },
            }
        )
    )

    def no_catalog_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("catalog access must use the test cache")

    monkeypatch.setattr(urllib.request, "urlopen", no_catalog_network)
    with providers._catalog_cache_lock:
        providers._catalog_cache.clear()
    try:
        yield host, isolate_gateway_state(monkeypatch, config_home)
    finally:
        with providers._catalog_cache_lock:
            providers._catalog_cache.clear()


def _write_gateway_state(path: Path, host: str, agent: dict[str, object]) -> None:
    path.write_text(json.dumps({"workspaces": {host: {"agents": {"codex": agent}}}}))


@pytest.mark.parametrize("sandbox_setting", ["unset", "auto"])
def test_codex_databricks_broker_contains_declared_os_env(
    direct_codex_provider: tuple[str, Path], sandbox_setting: str
) -> None:
    from omnigent.inner.sandbox import _default_sandbox_for_platform
    from omnigent.spec.parser import _parse_os_env_sandbox

    host, state_path = direct_codex_provider
    _write_gateway_state(
        state_path,
        host,
        {
            "model": "test-model",
            "base_url": f"{host}/ai-gateway/codex/v1",
        },
    )
    sandbox = _parse_os_env_sandbox({"type": "auto"}) if sandbox_setting == "auto" else None
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=sandbox))
    env = _build_codex_spawn_env(spec)
    platform_type = _default_sandbox_for_platform().type
    assert json.loads(env["HARNESS_CODEX_OS_ENV"])["sandbox"]["type"] == platform_type
    assert spec.os_env is not None and spec.os_env.sandbox is not None
    assert spec.os_env.sandbox.type == platform_type
    assert env.get("HARNESS_CODEX_SIGNER_PROVIDER")
    assert json.loads(env["HARNESS_CODEX_MODEL_EGRESS"]) == [
        "POST workspace.example.test/ai-gateway/codex/v1/responses"
    ]


@pytest.mark.posix_only
async def test_codex_explicit_none_uses_direct_gateway_without_version_gate(
    direct_codex_provider: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import asyncio

    from omnigent.inner import codex_harness
    from omnigent.inner.executor import TurnComplete
    from tests._helpers.mcp_disabled_servers import isolate_codex_system_layers

    host, state_path = direct_codex_provider
    auth = {
        "command": "gateway-token-helper",
        "args": ["--use-pat"],
        "timeout_ms": 120000,
        "refresh_interval_ms": 60000,
    }
    _write_gateway_state(
        state_path,
        host,
        {
            "model": "test-model",
            "base_url": f"{host}/custom/v1",
            "auth_command": "gateway-token-helper --use-pat",
            "auth": auth,
        },
    )
    request_log = tmp_path / "requests.jsonl"
    fake_codex = tmp_path / "codex"
    fake_codex.write_text(
        f"#!{sys.executable}\nlog_path = {str(request_log)!r}\n"
        + """import json, sys
if "--version" in sys.argv:
    print("codex-cli 0.100.0")
    raise SystemExit
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    with open(log_path, "a", encoding="utf-8") as log:
        log.write(json.dumps(request) + "\\n")
    method = request.get("method")
    result = {}
    if method == "thread/start":
        result = {"thread": {"id": "thread-1"}}
    elif method == "turn/start":
        result = {"turn": {"id": "turn-1"}}
    print(json.dumps({"id": request["id"], "result": result}), flush=True)
    if method == "turn/start":
        print(json.dumps({"method": "item/completed", "params": {"turnId": "turn-1",
            "item": {"id": "answer", "type": "agentMessage", "phase": "final_answer",
                     "text": "done"}}}), flush=True)
        print(json.dumps({"method": "turn/completed", "params": {
            "turn": {"id": "turn-1", "status": "completed"}}}), flush=True)
""",
        encoding="utf-8",
    )
    fake_codex.chmod(0o755)
    isolate_codex_system_layers(monkeypatch, tmp_path / "system")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    spec = _parse_bundle(
        tmp_path / "agent",
        """\
        spec_version: 1
        name: direct
        executor: {type: omnigent, config: {harness: codex}}
        os_env: {sandbox: {type: none}}
        prompt: Test
    """,
    )
    env = _build_codex_spawn_env(spec, cwd=tmp_path)
    assert json.loads(env["HARNESS_CODEX_OS_ENV"])["sandbox"]["type"] == "none"
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/custom/v1"
    assert not any(
        name in env
        for name in (
            "HARNESS_CODEX_SIGNER_PROVIDER",
            "HARNESS_CODEX_SIGNER_ENDPOINT",
            "HARNESS_CODEX_MODEL_EGRESS",
            "HARNESS_CODEX_BROKERED_GATEWAY",
        )
    )
    with monkeypatch.context() as child:
        for name in tuple(os.environ):
            if name.startswith("HARNESS_CODEX_"):
                child.delenv(name)
        for name, value in env.items():
            child.setenv(name, value)
        child.setenv("OMNIGENT_CODEX_PATH", str(fake_codex))
        executor = codex_harness._build_codex_executor()
        config = tomllib.loads("\n".join(executor._codex_config_overrides))
        assert config["model_provider"] == "omnigent_databricks"
        assert config["model_providers"]["omnigent_databricks"]["auth"] == auth

        async def collect() -> list[object]:
            return [
                event
                async for event in executor.run_turn(
                    [{"role": "user", "content": "hello", "session_id": "test"}], [], ""
                )
            ]

        try:
            events = await asyncio.wait_for(collect(), timeout=20)
        finally:
            await executor.close()
    assert any(isinstance(event, TurnComplete) and event.response == "done" for event in events)
    requests = [json.loads(line) for line in request_log.read_text().splitlines()]
    start = next(request for request in requests if request["method"] == "thread/start")
    assert start["params"]["sandbox"] == "danger-full-access"


def test_codex_explicit_null_selects_direct_gateway(
    direct_codex_provider: tuple[str, Path], tmp_path: Path
) -> None:
    host, state_path = direct_codex_provider
    _write_gateway_state(
        state_path,
        host,
        {
            "model": "test-model",
            "base_url": f"{host}/v1",
            "auth_command": "saved-command",
        },
    )
    spec = _parse_bundle(
        tmp_path / "agent",
        """\
        spec_version: 1
        name: direct
        executor: {type: omnigent, config: {harness: codex}}
        os_env: {sandbox: {type: null}}
        prompt: Test
    """,
    )
    env = _build_codex_spawn_env(spec)
    assert json.loads(env["HARNESS_CODEX_OS_ENV"])["sandbox"]["type"] == "none"
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/v1"
    assert "HARNESS_CODEX_SIGNER_PROVIDER" not in env


@pytest.mark.parametrize(
    "saved_field",
    [None, "base_url", "auth_command"],
    ids=[
        "no-state",
        "base-url-only",
        "auth-only",
    ],
)
def test_codex_explicit_none_falls_back_to_profile(
    direct_codex_provider: tuple[str, Path], saved_field: str | None
) -> None:
    from omnigent.inner.codex_executor import _databricks_codex_auth_command

    host, state_path = direct_codex_provider
    if saved_field is not None:
        value = f"{host}/other/v1" if saved_field == "base_url" else "saved-command"
        _write_gateway_state(state_path, host, {saved_field: value})
    else:
        assert not state_path.exists()
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/ai-gateway/codex/v1"
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == _databricks_codex_auth_command(
        host, "test"
    )
    assert env["HARNESS_CODEX_MODEL"] == _DIRECT_CATALOG_MODEL


@pytest.mark.parametrize("saved_auth", [False, True])
def test_codex_direct_gateway_overrides_inherited_gateway_settings(
    direct_codex_provider: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, saved_auth: bool
) -> None:
    from omnigent.inner.codex_executor import _databricks_codex_auth_command

    host, state_path = direct_codex_provider
    if saved_auth:
        _write_gateway_state(
            state_path,
            host,
            {
                "base_url": f"{host}/v1",
                "auth_command": "saved-command",
                "auth": {"command": "saved", "refresh_interval_ms": 5000},
            },
        )
    for name in (
        "HARNESS_CODEX_GATEWAY_HOST",
        "HARNESS_CODEX_GATEWAY_BASE_URL",
        "HARNESS_CODEX_GATEWAY_AUTH_COMMAND",
        "HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS",
        "HARNESS_CODEX_GATEWAY_AUTH_CONFIG",
    ):
        monkeypatch.setenv(name, "stale")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_harness_spawn_env(_build_codex_spawn_env(spec))
    assert env["HARNESS_CODEX_GATEWAY_HOST"] == host
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == (
        f"{host}/v1" if saved_auth else f"{host}/ai-gateway/codex/v1"
    )
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == (
        "saved-command" if saved_auth else _databricks_codex_auth_command(host, "test")
    )
    assert env["HARNESS_CODEX_GATEWAY_AUTH_REFRESH_INTERVAL_MS"] == ("5000" if saved_auth else "")
    assert env["HARNESS_CODEX_GATEWAY_AUTH_CONFIG"] == (
        json.dumps({"command": "saved", "refresh_interval_ms": 5000}) if saved_auth else ""
    )


def test_codex_direct_route_survives_unreadable_provider_state(
    direct_codex_provider: tuple[str, Path],
) -> None:
    host, state_path = direct_codex_provider
    state_path.write_bytes(b"\xff")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_MODEL"] == _DIRECT_CATALOG_MODEL
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/ai-gateway/codex/v1"


def test_codex_direct_uses_selected_workspace_for_gateway_and_model(
    direct_codex_provider: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    selected_host, state_path = direct_codex_provider
    other_host = "https://other.example.test"
    home_profile = tmp_path / ".databrickscfg"
    home_profile.write_text(f"[test]\nhost = {other_host}\n", encoding="utf-8")
    monkeypatch.setattr("omnigent.onboarding.databricks_config._DATABRICKSCFG_PATH", home_profile)
    state_path.write_text(
        json.dumps(
            {
                "workspaces": {
                    selected_host: {
                        "agents": {
                            "codex": {
                                "model": "selected-model",
                                "base_url": f"{selected_host}/v1",
                                "auth_command": "selected-command",
                            }
                        }
                    },
                    other_host: {
                        "agents": {
                            "codex": {
                                "model": "other-model",
                                "base_url": f"{other_host}/v1",
                                "auth_command": "other-command",
                            }
                        }
                    },
                }
            }
        )
    )
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY_HOST"] == selected_host
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{selected_host}/v1"
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "selected-command"
    assert env["HARNESS_CODEX_MODEL"] == "selected-model"


def test_codex_direct_ignores_malformed_unselected_profile(
    direct_codex_provider: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    host, state_path = direct_codex_provider
    home_profile = tmp_path / ".databrickscfg"
    home_profile.write_text("[test]\nhost = %private-profile-value\n", encoding="utf-8")
    monkeypatch.setattr("omnigent.onboarding.databricks_config._DATABRICKSCFG_PATH", home_profile)
    _write_gateway_state(
        state_path,
        host,
        {
            "model": "selected-model",
            "base_url": f"{host}/v1",
            "auth_command": "saved-command",
        },
    )
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    assert env["HARNESS_CODEX_GATEWAY_HOST"] == host
    assert env["HARNESS_CODEX_MODEL"] == "selected-model"


def test_codex_direct_rejects_invalid_selected_profile_interpolation(
    direct_codex_provider: tuple[str, Path],
) -> None:
    profile = Path(os.environ["DATABRICKS_CONFIG_FILE"])
    profile.write_text("[test]\nhost = %private-profile-value\n", encoding="utf-8")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    with pytest.raises(HarnessConfigurationError) as raised:
        _build_codex_spawn_env(spec)
    assert "profile configuration is malformed" in str(raised.value)
    assert "private-profile-value" not in str(raised.value)
    assert raised.value.__suppress_context__


def test_codex_direct_rejects_invalid_profile_line(
    direct_codex_provider: tuple[str, Path],
) -> None:
    host, _ = direct_codex_provider
    profile = Path(os.environ["DATABRICKS_CONFIG_FILE"])
    profile.write_text(f"[test]\nhost = {host}\nfixture-secret\n", encoding="utf-8")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    with pytest.raises(HarnessConfigurationError) as raised:
        _build_codex_spawn_env(spec)
    assert "profile configuration is malformed" in str(raised.value)
    assert "fixture-secret" not in str(raised.value)
    assert raised.value.__suppress_context__


@pytest.mark.parametrize(
    ("requested", "saved", "expected"),
    [
        ("requested-model", "saved-model", "requested-model"),
        (None, "saved-model", "saved-model"),
        (None, None, _DIRECT_CATALOG_MODEL),
    ],
)
def test_codex_direct_model_matches_brokered_precedence(
    direct_codex_provider: tuple[str, Path],
    requested: str | None,
    saved: str | None,
    expected: str,
) -> None:
    host, state_path = direct_codex_provider
    _write_gateway_state(
        state_path,
        host,
        {
            "model": saved,
            "base_url": f"{host}/ai-gateway/codex/v1",
            "auth_command": "saved-command",
        },
    )
    spec = _make_spec(
        harness="codex",
        model=requested,
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")),
    )
    env = _build_codex_spawn_env(spec)
    jailed = _make_spec(
        harness="codex",
        model=requested,
        os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="linux_bwrap")),
    )
    jailed_env = _build_codex_spawn_env(jailed)
    assert env["HARNESS_CODEX_MODEL"] == jailed_env["HARNESS_CODEX_MODEL"] == expected
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert jailed_env.get("HARNESS_CODEX_SIGNER_PROVIDER")


def test_codex_direct_missing_host_fails_before_configuring_route(
    direct_codex_provider: tuple[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.onboarding.provider_config import ProviderEntry

    monkeypatch.delenv("DATABRICKS_CONFIG_FILE")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = {"EXISTING": "value"}
    with pytest.raises(HarnessConfigurationError, match="workspace host"):
        _apply_codex_provider_env(
            env, spec, ProviderEntry(name="dbx", kind="databricks", profile="test")
        )
    assert env == {"EXISTING": "value"}


@pytest.mark.parametrize("mode", ["absolute", "relative", "unset"])
def test_codex_direct_profile_file_reaches_worker_only_when_selected(
    direct_codex_provider: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mode: str,
) -> None:
    from omnigent.inner import codex_harness

    profile = Path(os.environ["DATABRICKS_CONFIG_FILE"])
    if mode == "relative":
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("DATABRICKS_CONFIG_FILE", profile.name)
    elif mode == "unset":
        (tmp_path / ".databrickscfg").write_text(profile.read_text())
        monkeypatch.delenv("DATABRICKS_CONFIG_FILE")
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    with monkeypatch.context() as child:
        child.chdir(worker_dir)
        for name in tuple(os.environ):
            if name.startswith("HARNESS_CODEX_"):
                child.delenv(name)
        child.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "different.ini"))
        for name, value in env.items():
            child.setenv(name, value)
        child.setenv("OMNIGENT_CODEX_PATH", "/bin/true")
        executor = codex_harness._build_codex_executor()
    if mode == "unset":
        assert env["HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE"] == ""
        assert "DATABRICKS_CONFIG_FILE" not in executor._env
    else:
        assert env["HARNESS_CODEX_GATEWAY_PROFILE_CONFIG_FILE"] == str(profile)
        assert executor._env["DATABRICKS_CONFIG_FILE"] == str(profile)


@pytest.mark.posix_only
def test_codex_direct_profile_fallback_supports_pat(
    direct_codex_provider: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import subprocess

    from databricks.sdk.config import Config

    from omnigent.inner import codex_harness

    host, _ = direct_codex_provider
    cfg = Path(os.environ["DATABRICKS_CONFIG_FILE"])
    cfg.write_text(f"[test]\nhost = {host}\nauth_type = pat\ntoken = selected-token\n")
    (tmp_path / ".databrickscfg").write_text(
        "[test]\nhost = https://other.example.test\nauth_type = pat\ntoken = home-token\n"
    )
    monkeypatch.setattr(Config, "_resolve_host_metadata", lambda self: None)

    def no_network(*args: object, **kwargs: object) -> None:
        raise AssertionError("PAT profile must not require network access")

    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    monkeypatch.setattr(socket.socket, "connect", no_network)
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    env = _build_codex_spawn_env(spec)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_cli = bindir / "databricks"
    fake_cli.write_text("#!/bin/sh\necho '{}'\n")
    fake_cli.chmod(0o755)
    startup = tmp_path / "startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        "import socket\n"
        "from databricks.sdk.config import Config\n"
        "Config._resolve_host_metadata = lambda self: None\n"
        "def no_network(*args, **kwargs):\n"
        "    raise AssertionError('network disabled')\n"
        "socket.getaddrinfo = no_network\n"
        "socket.socket.connect = no_network\n"
    )
    merged = _build_harness_spawn_env(env)
    with monkeypatch.context() as child:
        for name in tuple(os.environ):
            if name.startswith("HARNESS_CODEX_"):
                child.delenv(name)
        for name, value in merged.items():
            if name.startswith("HARNESS_CODEX_") or name == "DATABRICKS_CONFIG_FILE":
                child.setenv(name, value)
        child.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / ".databrickscfg"))
        child.setenv("OMNIGENT_CODEX_PATH", "/bin/true")
        executor = codex_harness._build_codex_executor()
    child_env = dict(executor._env)
    assert child_env["HOME"] == str(tmp_path)
    child_env["PATH"] = (
        f"{bindir}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}"
    )
    child_env["PYTHONPATH"] = f"{startup}{os.pathsep}{os.environ.get('PYTHONPATH', '')}"
    result = subprocess.run(
        ["sh", "-c", env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"]],
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert result.stdout.strip() == "selected-token"
    assert "home-token" not in result.stdout
    assert child_env["DATABRICKS_CONFIG_FILE"] == str(cfg)


@pytest.mark.parametrize(
    ("name", "value", "conflicts"),
    [
        pytest.param("HARNESS_CODEX_SIGNER_PROVIDER", "true", True, id="signer-provider"),
        pytest.param("HARNESS_CODEX_SIGNER_ENDPOINT", "true", True, id="signer-endpoint"),
        pytest.param("HARNESS_CODEX_MODEL_EGRESS", "true", True, id="model-egress"),
        pytest.param("HARNESS_CODEX_BROKERED_GATEWAY", "true", True, id="broker-enabled"),
        pytest.param("HARNESS_CODEX_MODEL_PROVIDER", "true", True, id="model-provider"),
        pytest.param("HARNESS_CODEX_BROKERED_GATEWAY", "", False, id="broker-empty"),
        pytest.param("HARNESS_CODEX_BROKERED_GATEWAY", "false", False, id="broker-false"),
        pytest.param("HARNESS_CODEX_BROKERED_GATEWAY", "0", False, id="broker-zero"),
    ],
)
def test_codex_direct_route_handles_inherited_settings(
    direct_codex_provider: tuple[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str,
    conflicts: bool,
) -> None:
    host, state_path = direct_codex_provider
    _write_gateway_state(
        state_path,
        host,
        {
            "base_url": f"{host}/v1",
            "auth_command": "saved-command",
        },
    )
    monkeypatch.setenv(name, value)
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    if conflicts:
        with pytest.raises(HarnessConfigurationError) as raised:
            _build_codex_spawn_env(spec)
        assert name in str(raised.value)
        assert "unset it" in str(raised.value)
    else:
        env = _build_harness_spawn_env(_build_codex_spawn_env(spec))
        assert env["HARNESS_CODEX_GATEWAY"] == "true"
        assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/v1"


@pytest.mark.parametrize("conflict", ["model_egress", "broker_gateway"])
def test_codex_explicit_none_rejects_broker_only_settings(
    direct_codex_provider: tuple[str, Path], conflict: str
) -> None:
    spec = _make_spec(harness="codex", os_env=OSEnvSpec(sandbox=OSEnvSandboxSpec(type="none")))
    if conflict == "model_egress":
        spec.model_egress = ["POST workspace.example.test/ai-gateway/codex/v1/responses"]
    else:
        spec.executor.config["broker_gateway"] = True
    with pytest.raises(HarnessConfigurationError, match=f"{conflict} requires"):
        _build_codex_spawn_env(spec)


def test_debby_gpt_explicit_none_uses_direct_databricks_route(
    direct_codex_provider: tuple[str, Path],
) -> None:
    host, state_path = direct_codex_provider
    _write_gateway_state(
        state_path,
        host,
        {
            "model": "test-model",
            "base_url": f"{host}/v1",
            "auth_command": "saved-command",
        },
    )
    bundle = Path(__file__).resolve().parents[2] / "omnigent/resources/examples/debby/agents/gpt"
    spec = parse(bundle)
    env = _build_codex_spawn_env(spec)
    assert spec.os_env is not None and spec.os_env.sandbox is not None
    assert spec.os_env.sandbox.type == "none"
    assert env["HARNESS_CODEX_GATEWAY"] == "true"
    assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == f"{host}/v1"
    assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "saved-command"
    assert env["HARNESS_CODEX_MODEL"] == "test-model"
    assert "HARNESS_CODEX_SIGNER_PROVIDER" not in env


def test_codex_databricks_broker_rejects_ordinary_egress_rules(
    config_home: Path,
) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    _write_config(config_home, {})
    spec = _make_spec(
        harness="codex",
        model="databricks-gpt-5",
        auth=DatabricksAuth(profile="test-dbx-ws"),
        os_env=OSEnvSpec(
            sandbox=OSEnvSandboxSpec(
                type="linux_bwrap",
                egress_rules=["GET api.github.com/repos/company/**"],
            )
        ),
        model_egress=[
            "POST workspace.databricks.com/ai-gateway/codex/v1/responses",
        ],
    )

    with pytest.raises(
        OmnigentError,
        match=r"does not support os_env\.sandbox\.egress_rules",
    ):
        _build_codex_spawn_env(spec, workdir=None)


# ── cli-config kind: model_provider pinning ─────────────────────────────────


def _cli_config_default_config() -> dict[str, object]:
    """A config whose codex default is a config.toml-pinned provider.

    :returns: A config mapping with one ``default: true`` cli-config entry.
    """
    return {
        "providers": {
            "codex-databricks": {
                "kind": "cli-config",
                "cli": "codex",
                "model_provider": "Databricks",
                "display_name": "Databricks Unity Gateway",
                "default": True,
            }
        }
    }


@pytest.mark.parametrize("model", [None, "system.ai.example-model"])
def test_codex_cli_config_default_pins_model_provider(
    config_home: Path, model: str | None
) -> None:
    """A ``default: true`` cli-config provider pins codex's model_provider.

    The entry routes by name only — the provider table + credential live in
    the user's ~/.codex/config.toml, which the executor bridges into the
    session CODEX_HOME — so the spawn env must carry exactly the pin and
    none of the gateway transport vars. Failure on the pin means an adopted
    isaac-style provider launches codex on its built-in (unauthenticated)
    path; a leaked gateway var means the executor would expect a base
    URL/auth command that was never resolved.
    """
    _write_config(config_home, _cli_config_default_config())
    spec = _make_spec(harness="codex", model=model)

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_MODEL_PROVIDER"] == "Databricks"
    # No gateway transport: the provider's endpoint/auth come from the
    # bridged config.toml, not from spawn-env vars.
    assert "HARNESS_CODEX_GATEWAY" not in env
    assert "HARNESS_CODEX_GATEWAY_BASE_URL" not in env
    assert "HARNESS_CODEX_GATEWAY_AUTH_COMMAND" not in env
    assert env.get("HARNESS_CODEX_MODEL") == model


def test_codex_subscription_default_pins_builtin_openai(config_home: Path) -> None:
    """A codex ``subscription`` default pins the built-in ``openai`` provider.

    The executor bridges the user's ~/.codex/config.toml, whose custom
    default model_provider (e.g. a Databricks Unity Gateway) would
    otherwise silently hijack a Subscription selection. Failure means
    "Subscription" stops meaning "ChatGPT login" on machines with a custom
    config.toml default.
    """
    _write_config(
        config_home,
        {"providers": {"codex-sub": {"kind": "subscription", "cli": "codex", "default": True}}},
    )
    spec = _make_spec(harness="codex")

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_MODEL_PROVIDER"] == "openai"
    # Subscription still emits no gateway transport (the CLI login is auth).
    assert "HARNESS_CODEX_GATEWAY" not in env


def test_openai_agents_cli_config_default_fails_loud(config_home: Path) -> None:
    """A cli-config default cannot drive the openai-agents-sdk harness.

    The pinned provider exists only inside ~/.codex/config.toml, which only
    the codex CLI reads. Failure (no exception) means openai-agents would
    launch with no credential at all and die opaquely at the first request.
    """
    from omnigent.errors import OmnigentError

    _write_config(config_home, _cli_config_default_config())
    spec = _make_spec(harness="openai-agents")

    with pytest.raises(OmnigentError, match=r"cli-config.*codex"):
        _build_openai_agents_sdk_spawn_env(spec)


def test_pi_cli_config_databricks_default_routes_gateway(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cli-config Databricks gateway default routes the pi (gateway) harness.

    Unlike openai-agents (which fails loud), pi CAN consume a cli-config
    Databricks Unity Gateway — the gateway's Anthropic Messages surface is one Pi
    speaks. The gateway-harness pi path must translate it into the
    ``HARNESS_PI_GATEWAY_*`` transport (the same vars an inline gateway emits),
    pointing at the gateway's ``/anthropic`` surface — NOT raise the
    "can only drive the 'codex' harness" error.
    """
    _isolate_home_with_codex_config(config_home, monkeypatch)
    _write_config(config_home, _cli_config_default_config())
    spec = _make_spec(harness="pi")

    env = _build_pi_spawn_env(spec, workdir=None)

    assert env["HARNESS_PI_GATEWAY"] == "true"
    # The gateway's codex /codex/v1 base_url is rewritten to the /anthropic
    # surface Pi speaks natively, registered under pi's "claude" family key.
    assert env["HARNESS_PI_GATEWAY_BASE_URLS"] == (
        '{"claude": "https://example.ai-gateway.cloud.databricks.com/anthropic"}'
    )
    assert env["HARNESS_PI_GATEWAY_HOST"] == "https://example.ai-gateway.cloud.databricks.com"
    # The bearer-token command comes from the codex [model_providers.X.auth]
    # table (the "!" Pi-models.json prefix is stripped for the transport var).
    # The fixture's [auth] declares command="jq" with no args, so it is "jq".
    assert env["HARNESS_PI_GATEWAY_AUTH_COMMAND"] == "jq"
    # No spec/override model: use the Databricks Claude catalog selection.
    assert env["HARNESS_PI_MODEL"] == _CATALOG_DEFAULTS[("databricks", "claude")]


def test_pi_gateway_default_pi_scope_unresolved_credential_names_var(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``kind: gateway`` provider with ``default: pi`` names the missing env var on failure.

    When a ``kind: gateway`` provider is the pi default via an explicit
    ``default: pi`` scope and its ``api_key_ref: env:VAR`` cannot resolve
    (the env var is unset in the runner), the error must name the missing
    variable. The original credential-resolution error from ``resolve_secret``
    is surfaced rather than a generic message that omits the variable name.
    """
    from omnigent.errors import OmnigentError

    monkeypatch.delenv("MY_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("OMNIGENT_MY_GATEWAY_TOKEN", raising=False)
    config: dict[str, object] = {
        "providers": {
            "my-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "api_key_ref": "env:MY_GATEWAY_TOKEN",
                    "base_url": "https://example.com/v1",
                    "models": {"default": "some-model-id"},
                },
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="pi")

    with pytest.raises(OmnigentError, match="MY_GATEWAY_TOKEN"):
        _build_pi_spawn_env(spec, workdir=None)


def test_pi_gateway_default_pi_scope_resolved_credential_succeeds(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``kind: gateway`` provider with ``default: pi`` routes pi when the credential resolves.

    When ``MY_GATEWAY_TOKEN`` is exported, ``_build_pi_spawn_env`` must
    populate the openai family's gateway transport vars correctly for a
    provider that only claims the ``pi`` default scope (not ``openai``).
    """
    monkeypatch.setenv("MY_GATEWAY_TOKEN", "sk-gw-secret")
    config: dict[str, object] = {
        "providers": {
            "my-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "api_key_ref": "env:MY_GATEWAY_TOKEN",
                    "base_url": "https://example.com/v1",
                    "models": {"default": "some-model-id"},
                },
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="pi")

    env = _build_pi_spawn_env(spec, workdir=None)

    assert env["HARNESS_PI_GATEWAY"] == "true"
    assert env["HARNESS_PI_GATEWAY_BASE_URLS"] == '{"openai": "https://example.com/v1"}'
    assert env["HARNESS_PI_GATEWAY_HOST"] == "https://example.com"
    assert env["HARNESS_PI_GATEWAY_AUTH_COMMAND"] == "printf %s sk-gw-secret"
    assert env["HARNESS_PI_MODEL"] == "some-model-id"


_DISMISSIBLE_CODEX_CONFIG_TOML = """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Databricks Unity Gateway"
base_url = "https://example.ai-gateway.cloud.databricks.com/codex/v1"

[model_providers.Databricks.auth]
command = "jq"
"""


def _isolate_home_with_codex_config(config_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point ``$HOME`` at the config home and write a custom codex config there.

    :param config_home: The isolated ``OMNIGENT_CONFIG_HOME`` directory,
        reused as ``$HOME`` so ambient detection reads a controlled
        ``~/.codex/config.toml`` instead of the developer's real one.
    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setenv("HOME", str(config_home))
    codex_dir = config_home / ".codex"
    codex_dir.mkdir()
    (codex_dir / "config.toml").write_text(_DISMISSIBLE_CODEX_CONFIG_TOML)


def test_codex_dismissed_config_provider_pins_openai(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no provider resolved and the config provider dismissed, pin openai.

    The executor bridges ~/.codex/config.toml into the session CODEX_HOME,
    so an unpinned no-provider launch would still route through the file's
    custom default — the very credential the user Removed (the reported
    "harness codex still says hi" bug). The dismissal must hold at run time
    via an explicit openai pin.
    """
    _isolate_home_with_codex_config(config_home, monkeypatch)
    _write_config(config_home, {"dismissed_detections": ["codex-databricks"]})
    spec = _make_spec(harness="codex")

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_MODEL_PROVIDER"] == "openai"
    # Still no gateway transport — this is a neutralizing pin, not a route.
    assert "HARNESS_CODEX_GATEWAY" not in env


@pytest.mark.parametrize("model", [None, "databricks-example-model", "system.ai.example-model"])
@pytest.mark.parametrize("active_profile", [False, True])
def test_codex_undismissed_config_provider_routes_via_detection(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, model: str | None, active_profile: bool
) -> None:
    """Selecting a model preserves a compatible detected Codex gateway default."""
    _isolate_home_with_codex_config(config_home, monkeypatch)
    if active_profile:
        config_path = config_home / ".codex/config.toml"
        config_path.write_text(
            'profile = "work"\n'
            + _DISMISSIBLE_CODEX_CONFIG_TOML.replace(
                'model_provider = "Databricks"', 'model_provider = "openai"', 1
            )
            + '\n[profiles.work]\nmodel_provider = "Databricks"\n'
        )
    spec = _make_spec(harness="codex", model=model)

    env = _build_codex_spawn_env(spec, workdir=None)

    assert env["HARNESS_CODEX_MODEL_PROVIDER"] == "Databricks"
    assert env.get("HARNESS_CODEX_MODEL") == model
    assert "HARNESS_CODEX_GATEWAY" not in env
    assert "HARNESS_CODEX_DATABRICKS_PROFILE" not in env


@pytest.mark.parametrize(
    "scenario",
    [
        "dismissed",
        "unrelated-endpoint",
        "missing-config",
        "missing-auth",
        "subscription",
        "different-home",
        "saved-same-name",
        "model-egress",
    ],
)
def test_codex_model_does_not_adopt_incompatible_detection(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    """A model hint cannot select an unrelated, removed, or unbridged credential."""
    import tomllib

    _isolate_home_with_codex_config(config_home, monkeypatch)
    config_path = config_home / ".codex/config.toml"
    text = config_path.read_text()
    endpoint = tomllib.loads(text)["model_providers"]["Databricks"]["base_url"]
    if scenario == "unrelated-endpoint":
        config_path.write_text(text.replace(endpoint, "https://gateway.example.com/codex/v1"))
    elif scenario == "dismissed":
        _write_config(config_home, {"dismissed_detections": ["codex-databricks"]})
    elif scenario == "missing-config":
        config_path.unlink()
    elif scenario == "missing-auth":
        config_path.write_text(text.split("[model_providers.Databricks.auth]")[0])
    elif scenario == "subscription":
        config_path.write_text('model_provider = "openai"\n')
        (config_path.parent / "auth.json").write_text('{"tokens":{"access_token":"test"}}')
    elif scenario == "different-home":
        monkeypatch.setenv("CODEX_HOME", str(config_home / "other-codex"))
    elif scenario == "saved-same-name":
        config = _cli_config_default_config()
        config["providers"]["codex-databricks"]["default"] = False
        _write_config(config_home, config)
    spec = _make_spec(
        harness="codex",
        model="system.ai.example-model",
        model_egress=["POST gateway.example.com/codex/v1/responses"]
        if scenario == "model-egress"
        else None,
    )

    with pytest.raises(CodexSignerConfigurationError, match="profile"):
        _build_codex_spawn_env(spec, workdir=None)


@pytest.mark.parametrize("auth_source", ["spec", "global", "legacy"])
def test_codex_explicit_profile_wins_over_detected_model_provider(
    config_home: Path, monkeypatch: pytest.MonkeyPatch, auth_source: str
) -> None:
    """Ambient gateway detection must not replace a selected workspace profile."""
    _isolate_home_with_codex_config(config_home, monkeypatch)
    if auth_source == "global":
        _write_config(config_home, {"auth": {"type": "databricks", "profile": "selected"}})
    spec = _make_spec(
        harness="codex",
        model="system.ai.example-model",
        auth=DatabricksAuth(profile="selected") if auth_source == "spec" else None,
        profile="selected" if auth_source == "legacy" else None,
    )

    provider = _resolve_provider_for_build(spec, harness_type="codex", for_launch=True)

    assert provider is not None
    assert provider.kind == "databricks"
    assert provider.profile == "selected"


@pytest.mark.parametrize(
    ("harness", "for_launch", "actual_harness", "expected_kind"),
    [
        ("codex", False, None, None),
        ("codex", True, "codex-native", "databricks"),
        ("pi", True, None, "databricks"),
    ],
)
def test_detected_codex_model_provider_only_changes_headless_launch(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    for_launch: bool,
    actual_harness: str | None,
    expected_kind: str | None,
) -> None:
    """Readouts, native sessions, and other harnesses retain their existing resolution."""
    _isolate_home_with_codex_config(config_home, monkeypatch)
    spec = _make_spec(harness=harness, model="system.ai.example-model")

    provider = _resolve_provider_for_build(
        spec, harness_type=harness, for_launch=for_launch, actual_harness=actual_harness
    )

    assert (provider.kind if provider else None) == expected_kind


# ── Kimi Code CLI spawn-env ────────────────────────────────────────────────


def test_kimi_spawn_env_threads_spec_model_only(config_home: Path) -> None:
    """The kimi builder only emits ``HARNESS_KIMI_MODEL`` (when set) and
    ``HARNESS_KIMI_CWD`` (when workdir given). Upstream kimi has no per-spawn
    provider override, so no HARNESS_KIMI_GATEWAY_* / _DATABRICKS_PROFILE
    env vars are emitted — provider routing lives in ``~/.kimi-code/config.toml``."""
    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="kimi", model="kimi-k2-turbo")

    env = _build_kimi_spawn_env(spec, cwd=None)

    assert env == {"HARNESS_KIMI_MODEL": "kimi-k2-turbo"}


def test_kimi_cwd_threads_through_as_subprocess_cwd(config_home: Path, tmp_path: Path) -> None:
    """``cwd`` (the session workspace) lands in ``HARNESS_KIMI_CWD`` so kimi's
    subprocess operates on the user's project — NOT the /tmp agent bundle dir.

    Regression: the builder previously threaded the bundle ``workdir`` here, so
    `omni --harness kimi` / web kimi sessions ran kimi out of the bundle dir and
    it reported only ``kimi.yaml`` instead of the repo. Mirrors pi's cwd."""
    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="kimi")

    env = _build_kimi_spawn_env(spec, cwd=tmp_path)

    assert env["HARNESS_KIMI_CWD"] == str(tmp_path)


def test_kimi_no_provider_emits_no_gateway_vars(config_home: Path) -> None:
    """With no provider configured and no spec auth, kimi uses its own
    ``kimi login`` credentials — no HARNESS_KIMI_GATEWAY_* leaks in.

    A regression here would either steal an ambient OPENAI_API_KEY (mis-billing)
    or point at a stale URL the user never configured. Upstream kimi reads its
    provider config from ``~/.kimi-code/config.toml``; Omnigent never injects."""
    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="kimi")

    env = _build_kimi_spawn_env(spec, cwd=None)

    assert "HARNESS_KIMI_MODEL" not in env
    assert "HARNESS_KIMI_GATEWAY_BASE_URL" not in env
    assert "HARNESS_KIMI_GATEWAY_API_KEY" not in env
    assert "HARNESS_KIMI_GATEWAY_PROVIDER" not in env
    assert "HARNESS_KIMI_DATABRICKS_PROFILE" not in env


def test_kimi_ignores_global_default_provider(config_home: Path) -> None:
    """An openai default provider does NOT inject creds into the kimi env.

    Counterpart to the other harnesses: their spawn-env builders adopt the
    global default. For kimi we DO NOT — upstream has no per-spawn provider
    override flag, so silently injecting a key the executor can't pass to the
    subprocess would be misleading (and would mis-bill the user against an
    OpenAI key when their ``~/.kimi-code/config.toml`` actually points at
    Moonshot). The builder emits no gateway vars regardless of what's
    configured."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="kimi")

    env = _build_kimi_spawn_env(spec, cwd=None)

    assert "HARNESS_KIMI_GATEWAY_BASE_URL" not in env
    assert "HARNESS_KIMI_GATEWAY_API_KEY" not in env


@pytest.mark.parametrize(
    "auth",
    [
        ApiKeyAuth(api_key="sk-secret"),
        DatabricksAuth(profile="my-profile"),
        ProviderAuth(name="vendor-named"),
    ],
)
def test_kimi_declared_auth_raises(
    config_home: Path,
    auth: ApiKeyAuth | DatabricksAuth | ProviderAuth,
) -> None:
    """A kimi spec that declares any ``executor.auth`` fails loud.

    Upstream kimi has no per-spawn provider override (no ``--config-file`` /
    ``--mcp-config-file``), so declared auth can't be threaded. Silently
    launching against whatever ambient ``~/.kimi-code/config.toml`` resolves to
    would be a confused-deputy / mis-attribution risk, so the builder raises
    instead. The typed error allows only this fixed guidance through to clients."""
    from omnigent.errors import KimiAuthConfigurationError

    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="kimi", auth=auth)

    with pytest.raises(KimiAuthConfigurationError, match=r"kimi.*does not support"):
        _build_kimi_spawn_env(spec, cwd=None)


def test_kimi_os_env_serialized(config_home: Path) -> None:
    """``spec.os_env`` is serialized into ``HARNESS_KIMI_OS_ENV`` so the wrap
    can rebuild the sandbox spec and confine kimi's in-process Bash/edit/read
    tools — parity with every sibling builder. Without this the executor's
    sandbox launcher never engages and kimi runs unconfined."""
    import json as _json

    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    _write_config(config_home, {"providers": {}})
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="darwin_seatbelt"),
        fork=False,
    )
    spec = _make_spec(harness="kimi", os_env=os_env)

    env = _build_kimi_spawn_env(spec, cwd=None)

    assert "HARNESS_KIMI_OS_ENV" in env
    decoded = _json.loads(env["HARNESS_KIMI_OS_ENV"])
    assert decoded["sandbox"]["type"] == "darwin_seatbelt"


# ── Hermes Agent CLI spawn-env ────────────────────────────────────────────


def test_hermes_spawn_env_threads_spec_model_and_skills(config_home: Path) -> None:
    """The hermes builder emits the model plus the skills filter, and no
    gateway vars: Hermes owns its file-based auth (``hermes setup`` /
    ``hermes model``) and has no per-spawn provider override to configure.

    Regression: hermes had no builder at all, so a spec model never reached the
    subprocess and it silently ran on whatever default Hermes had configured."""
    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="hermes", model="hermes-4-405b")

    env = _build_hermes_spawn_env(spec, cwd=None, workdir=None)

    assert env == {
        "HARNESS_HERMES_MODEL": "hermes-4-405b",
        "HARNESS_HERMES_SKILLS_FILTER": '"all"',
    }


def test_hermes_ignores_global_default_provider(config_home: Path) -> None:
    """An openai default provider injects no creds into the hermes env.

    Same reasoning as kimi: Hermes reads credentials from its own
    ``auth.json`` / ``.env`` under ``HERMES_HOME``, so injecting an ambient key
    the executor cannot pass through would mis-bill the user against a
    provider their Hermes install never uses."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness="hermes")

    env = _build_hermes_spawn_env(spec, cwd=None, workdir=None)

    assert "HARNESS_HERMES_GATEWAY_BASE_URL" not in env
    assert "HARNESS_HERMES_GATEWAY_API_KEY" not in env
    assert "HARNESS_HERMES_DATABRICKS_PROFILE" not in env


def test_hermes_os_env_serialized(config_home: Path) -> None:
    """``spec.os_env`` is serialized into ``HARNESS_HERMES_OS_ENV`` so the wrap
    rebuilds the sandbox spec instead of falling back to ``sandbox=none``.

    This is what makes a sandbox picked in the web session dialog actually
    confine hermes — without it the harness ran unconfined while the UI
    reported a sandbox."""
    import json as _json

    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec

    _write_config(config_home, {"providers": {}})
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="linux_bwrap"),
        fork=False,
    )
    spec = _make_spec(harness="hermes", os_env=os_env)

    env = _build_hermes_spawn_env(spec, cwd=None, workdir=None)

    assert "HARNESS_HERMES_OS_ENV" in env
    decoded = _json.loads(env["HARNESS_HERMES_OS_ENV"])
    assert decoded["sandbox"]["type"] == "linux_bwrap"


def test_hermes_omits_reserved_bundle_dir(config_home: Path, tmp_path: Path) -> None:
    """``workdir`` is accepted for signature parity but not threaded.

    ``HARNESS_HERMES_BUNDLE_DIR`` is reserved in the wrap — there is no
    ``hermes chat`` flag for it — so emitting it would set a var the executor
    cannot pass on. Locks the deliberate omission so a future reader doesn't
    "fix" it without wiring the argv side."""
    _write_config(config_home, {"providers": {}})
    spec = _make_spec(harness="hermes")

    env = _build_hermes_spawn_env(spec, cwd=None, workdir=tmp_path)

    assert "HARNESS_HERMES_BUNDLE_DIR" not in env


# ---------------------------------------------------------------------------
# harness.<canonical>.command → OMNIGENT_<NAME>_PATH (spawn-env builders)
# ---------------------------------------------------------------------------


def _call_builder(builder: object, spec: AgentSpec) -> dict[str, str]:  # type: ignore[explicit-any]
    """Invoke a spawn-env builder, papering over the ``workdir`` signature split.

    ``_build_kimi_spawn_env`` takes only ``cwd``; the others accept ``workdir``
    too. Pass ``cwd=None`` / ``workdir=None`` as appropriate so the path-override
    tests don't depend on the bundle-dir plumbing.
    """
    import inspect

    params = inspect.signature(builder).parameters  # type: ignore[arg-type]
    kwargs: dict[str, object] = {"cwd": None}
    if "workdir" in params:
        kwargs["workdir"] = None
    return builder(spec, **kwargs)  # type: ignore[operator, return-value]


@pytest.mark.parametrize(
    ("harness", "builder", "env_var"),
    [
        ("codex", _build_codex_spawn_env, "OMNIGENT_CODEX_PATH"),
        ("pi", _build_pi_spawn_env, "OMNIGENT_PI_PATH"),
        ("kimi", _build_kimi_spawn_env, "OMNIGENT_KIMI_PATH"),
        ("goose", _build_goose_spawn_env, "OMNIGENT_GOOSE_PATH"),
        ("qwen", _build_qwen_spawn_env, "OMNIGENT_QWEN_PATH"),
        ("hermes", _build_hermes_spawn_env, "OMNIGENT_HERMES_PATH"),
    ],
)
def test_spawn_env_threads_config_command_to_path(
    config_home: Path,
    harness: str,
    builder: object,
    env_var: str,
) -> None:
    """A config ``harness.<canonical>.command`` lands as ``OMNIGENT_<NAME>_PATH``."""
    cfg = _openai_default_config()
    cfg["harness"] = {harness: {"command": "/custom/bin"}}
    _write_config(config_home, cfg)
    spec = _make_spec(harness=harness)

    env = _call_builder(builder, spec)

    assert env[env_var] == "/custom/bin"


@pytest.mark.parametrize(
    ("harness", "builder", "env_var"),
    [
        ("codex", _build_codex_spawn_env, "OMNIGENT_CODEX_PATH"),
        ("pi", _build_pi_spawn_env, "OMNIGENT_PI_PATH"),
        ("kimi", _build_kimi_spawn_env, "OMNIGENT_KIMI_PATH"),
        ("goose", _build_goose_spawn_env, "OMNIGENT_GOOSE_PATH"),
        ("qwen", _build_qwen_spawn_env, "OMNIGENT_QWEN_PATH"),
        ("hermes", _build_hermes_spawn_env, "OMNIGENT_HERMES_PATH"),
    ],
)
def test_spawn_env_ambient_env_wins_over_config_command(
    monkeypatch: pytest.MonkeyPatch,
    config_home: Path,
    harness: str,
    builder: object,
    env_var: str,
) -> None:
    """The ambient ``OMNIGENT_<NAME>_PATH`` env var wins over config ``command``."""
    cfg = _openai_default_config()
    cfg["harness"] = {harness: {"command": "/config/bin"}}
    _write_config(config_home, cfg)
    monkeypatch.setenv(env_var, "/ambient/bin")
    spec = _make_spec(harness=harness)

    env = _call_builder(builder, spec)

    # The builder does not override the ambient env var; config is skipped.
    assert env_var not in env or env[env_var] != "/config/bin"


@pytest.mark.parametrize(
    ("harness", "builder"),
    [
        ("codex", _build_codex_spawn_env),
        ("pi", _build_pi_spawn_env),
        ("kimi", _build_kimi_spawn_env),
        ("goose", _build_goose_spawn_env),
        ("qwen", _build_qwen_spawn_env),
    ],
)
def test_spawn_env_no_command_emits_no_path(
    config_home: Path,
    harness: str,
    builder: object,
) -> None:
    """With no config ``command`` and no ambient env var, no ``*_PATH`` is emitted."""
    _write_config(config_home, _openai_default_config())
    spec = _make_spec(harness=harness)

    env = _call_builder(builder, spec)

    suffix = harness.upper()
    # Neither the canonical OMNIGENT_* nor the legacy HARNESS_* is emitted.
    assert f"OMNIGENT_{suffix}_PATH" not in env
    assert f"HARNESS_{suffix}_PATH" not in env


@pytest.mark.parametrize(
    ("harness", "builder"),
    [
        ("codex", _build_codex_spawn_env),
        ("pi", _build_pi_spawn_env),
        ("kimi", _build_kimi_spawn_env),
        ("goose", _build_goose_spawn_env),
        ("qwen", _build_qwen_spawn_env),
    ],
)
def test_spawn_env_legacy_env_wins_over_config_command(
    monkeypatch: pytest.MonkeyPatch,
    config_home: Path,
    harness: str,
    builder: object,
) -> None:
    """A deprecated ``HARNESS_<NAME>_PATH`` env var wins over config ``command``.

    Per ``env > config``, the legacy env var must not be shadowed by config.
    """
    from omnigent.harness_startup_config import _LEGACY_PATH_WARNED

    legacy_var = f"HARNESS_{harness.upper()}_PATH"
    _LEGACY_PATH_WARNED.discard(legacy_var)
    monkeypatch.delenv(f"OMNIGENT_{harness.upper()}_PATH", raising=False)
    monkeypatch.setenv(legacy_var, "/legacy/bin")
    cfg = _openai_default_config()
    cfg["harness"] = {harness: {"command": "/config/bin"}}
    _write_config(config_home, cfg)
    spec = _make_spec(harness=harness)

    env = _call_builder(builder, spec)

    # The builder must not set OMNIGENT_* from config when the legacy env wins.
    assert f"OMNIGENT_{harness.upper()}_PATH" not in env


# ── Ambient-isolation controls ─────────────────────────────────────────────


def test_live_ollama_cannot_shadow_codex_fallback(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_ambient_probes: SimpleNamespace,
) -> None:
    """A live Ollama on the probe port must not shadow the configured openai fallback.

    Ambient detection connects to the local Ollama port and synthesizes a
    provider from a successful connect; that provider would outrank the
    configured-but-not-default openai credential the codex head falls back to.
    A real listener is bound and the probe pointed at it, so the calibration
    assertion proves the isolation patch is what suppresses detection rather
    than the port being coincidentally dead on this machine.
    """
    listener = socket.socket()
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        host, port = listener.getsockname()
        # The probe reads these module globals at call time.
        monkeypatch.setattr(ambient, "_OLLAMA_HOST", host)
        monkeypatch.setattr(ambient, "_OLLAMA_PORT", port)

        # Calibration: the unpatched probe sees the live listener.
        assert real_ambient_probes.ollama_reachable() is True
        # Isolation: the autouse patch, not a dead port, suppresses detection.
        assert ambient._ollama_reachable() is False

        monkeypatch.setenv("HOME", str(config_home))
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        config = {
            "providers": {
                "vendor-openai": {  # configured, but NOT marked default
                    "kind": "key",
                    "openai": _key_family(
                        "https://openai.example.com/v1",
                        "sk-oai-secret",
                        "gpt-default-model",
                    ),
                }
            }
        }
        _write_config(config_home, config)
        spec = _make_spec(harness="codex")

        env = _build_codex_spawn_env(spec, workdir=None)

        assert env["HARNESS_CODEX_GATEWAY"] == "true"
        assert env["HARNESS_CODEX_GATEWAY_BASE_URL"] == "https://openai.example.com/v1"
        assert env["HARNESS_CODEX_GATEWAY_AUTH_COMMAND"] == "printf %s sk-oai-secret"
    finally:
        listener.close()


def test_claude_cli_login_cannot_shadow_claude_sdk_fallback(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_ambient_probes: SimpleNamespace,
) -> None:
    """A Keychain-backed Claude CLI login must not shadow the anthropic fallback.

    On macOS the login detector falls back to ``claude auth status``, which
    reads the Keychain and so reports a login regardless of ``$HOME``; the
    resulting subscription provider would outrank the configured-but-not-default
    anthropic credential the brain head falls back to. ``sys.platform`` is
    pinned to darwin so the macOS-only branch is exercised on every CI OS, and
    the calibration assertion proves the unpatched detector would report the
    simulated login.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    # ``_claude_login_detected`` imports this name from the module at call
    # time, so the module attribute is the seam.
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda *args, **kwargs: True)
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Calibration: file check misses under the isolated HOME, so the darwin
    # CLI fallback fires and the unpatched detector reports a login.
    assert real_ambient_probes.claude_login_detected() is True
    # Isolation: the patched detector never consults the CLI.
    assert ambient._claude_login_detected() is False

    config = {
        "providers": {
            "vendor-anthropic": {  # configured, but NOT marked default
                "kind": "key",
                "anthropic": _key_family(
                    "https://anthropic.example.com/v1",
                    "sk-ant-secret",
                    "claude-default-model",
                ),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="claude-sdk")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"


def test_stale_login_cache_cannot_shadow_claude_sdk_fallback(
    config_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    real_ambient_probes: SimpleNamespace,
) -> None:
    """A TTL-cached login verdict from an earlier test must not shadow the fallback.

    An earlier test's ambient sweep can run ``claude auth status`` while a
    vendor key sits in the environment; the CLI reports a login for that key
    and the positive verdict is TTL-cached per ``(key, binary)``, outliving the
    test that produced it. A later test with an isolated ``$HOME`` would then
    consume the stale positive and route through a subscription provider
    instead of its configured anthropic credential. The fixture boundary must
    make that cache unreachable.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    # Prime the cache under the key production writes: (family, resolved
    # binary path). Binary resolution is stubbed so the cache is hit — and the
    # status subprocess never spawns — on machines with no claude install.
    fake_binary = "/fake/bin/claude"
    monkeypatch.setattr(
        harness_install, "shutil", SimpleNamespace(which=lambda _name: fake_binary)
    )
    harness_install._LOGIN_PROBE_CACHE[("anthropic", fake_binary)] = time.monotonic() + 3600.0
    monkeypatch.setenv("HOME", str(config_home))
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    # Calibration: the unpatched detector consumes the stale positive.
    assert real_ambient_probes.claude_login_detected() is True
    # Isolation: the patched detector never reaches the cache.
    assert ambient._claude_login_detected() is False

    config = {
        "providers": {
            "vendor-anthropic": {  # configured, but NOT marked default
                "kind": "key",
                "anthropic": _key_family(
                    "https://anthropic.example.com/v1",
                    "sk-ant-secret",
                    "claude-default-model",
                ),
            }
        }
    }
    _write_config(config_home, config)
    spec = _make_spec(harness="claude-sdk")

    env = _build_claude_sdk_spawn_env(spec, workdir=None)

    assert env["HARNESS_CLAUDE_SDK_GATEWAY"] == "true"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"] == "https://anthropic.example.com/v1"
    assert env["HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"] == "printf %s sk-ant-secret"


def test_genie_spawn_env_carries_no_model_or_provider(config_home: Path, tmp_path: Path) -> None:
    """
    Genie runs on the workspace and model its own onboarding configured.

    Even with a Databricks default provider and a spec model, the spawn env names
    neither, so genie's usage stays on its own provider and billing.
    """
    _write_config(
        config_home,
        {"providers": {"dbx": {"kind": "databricks", "default": True, "profile": "my-dbx"}}},
    )
    spec = _make_spec(harness="genie", model="databricks-gpt-5-4-mini")

    env = _build_genie_spawn_env(spec, cwd=tmp_path / "ws", workdir=tmp_path / "bundle")

    assert env["HARNESS_GENIE_CWD"] == str(tmp_path / "ws")
    assert env["HARNESS_GENIE_BUNDLE_DIR"] == str(tmp_path / "bundle")
    assert "HARNESS_GENIE_SKILLS_FILTER" in env
    leaked = [
        key
        for key in env
        if any(part in key for part in ("MODEL", "GATEWAY", "PROFILE", "SIGNER", "EGRESS"))
    ]
    assert leaked == []
    assert not any(key.startswith("HARNESS_CODEX_") for key in env)
