"""
Tests for ``_build_copilot_spawn_env`` in ``omnigent/runtime/workflow.py``.

The spawn-env builder maps ``spec`` fields to the ``HARNESS_COPILOT_*`` env
vars the copilot harness wrap reads at first-turn time. An explicit ``api_key``
auth maps to ``HARNESS_COPILOT_GITHUB_TOKEN`` (the GitHub token), a stored
``copilot:`` block or an ambient ``GH_TOKEN`` is the no-auth fallback, and a
Databricks selection (spec auth, default provider, or a Databricks model id)
routes the session through the Unity Gateway for the provider's profile.

This is a unit test — no subprocess spawn. End-to-end verification of the
spawn-env → wrap → executor path lives in the harness e2e tests.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

import omnigent.runtime.workflow as workflow_module
from omnigent.errors import HarnessConfigurationError, OmnigentError
from omnigent.onboarding import copilot_auth, harness_readiness
from omnigent.runtime.workflow import _build_copilot_spawn_env
from omnigent.spec.types import (
    AgentSpec,
    ApiKeyAuth,
    DatabricksAuth,
    ExecutorSpec,
    LLMConfig,
    ProviderAuth,
)

_REAL_CREDENTIAL_SOURCE = harness_readiness._databricks_credential_source


@pytest.fixture(autouse=True)
def _isolate_global_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate the global config to an empty tmp dir and clear ambient GitHub
    tokens so the no-auth / DatabricksAuth cases are deterministic."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    # No machine-global Databricks profile or gh login, unless a test opts in.
    monkeypatch.setattr(harness_readiness, "_databricks_credential_source", lambda: None)
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: None)
    return tmp_path


def _make_spec(
    *,
    model: str | None = "claude-haiku-4.5",
    name: str = "test-copilot",
    auth: ApiKeyAuth | DatabricksAuth | ProviderAuth | None = None,
) -> AgentSpec:
    """Build a minimal copilot :class:`AgentSpec` for the spawn-env tests."""
    config: dict[str, object] = {"harness": "copilot"}
    if model is not None:
        config["model"] = model
    return AgentSpec(
        spec_version=1,
        name=name,
        instructions="You are a test agent.",
        executor=ExecutorSpec(type="omnigent", config=config, model=model, auth=auth),
        llm=LLMConfig(model=model) if model is not None else None,
    )


def test_model_and_name_threaded() -> None:
    env = _build_copilot_spawn_env(_make_spec(model="gpt-5-mini", name="cop"))
    assert env["HARNESS_COPILOT_MODEL"] == "gpt-5-mini"
    assert env["HARNESS_COPILOT_AGENT_NAME"] == "cop"
    # skills filter is always set (parity with peer builders).
    assert "HARNESS_COPILOT_SKILLS_FILTER" in env


def test_api_key_auth_maps_to_github_token() -> None:
    env = _build_copilot_spawn_env(_make_spec(auth=ApiKeyAuth(api_key="gho_fromspec")))
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_fromspec"


def test_databricks_auth_routes_through_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(
        _make_spec(model="databricks-claude-sonnet-4-6", auth=DatabricksAuth(profile="oss"))
    )
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == "oss"
    assert env["HARNESS_COPILOT_MODEL"] == "databricks-claude-sonnet-4-6"
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in env


def test_no_auth_falls_back_to_ambient_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(auth=None))
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_ambient"


def test_no_auth_prefers_copilot_specific_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # COPILOT_GITHUB_TOKEN wins over GH_TOKEN (the CLI/SDK precedence order).
    monkeypatch.setenv("GH_TOKEN", "gho_gh")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "gho_copilot")
    env = _build_copilot_spawn_env(_make_spec(auth=None))
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_copilot"


def test_no_auth_prefers_stored_block_over_ambient(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"copilot": {"github_token_ref": "env:STORED_COPILOT"}})
    )
    monkeypatch.setenv("STORED_COPILOT", "gho_stored")
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(auth=None))
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_stored"


def test_github_host_threaded_when_configured(tmp_path: Path) -> None:
    """A configured GHE host must survive the spawn-env → wrap → executor hop."""
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"copilot": {"github_host": "acme.ghe.com"}})
    )
    env = _build_copilot_spawn_env(_make_spec(auth=None))
    assert env["HARNESS_COPILOT_GITHUB_HOST"] == "acme.ghe.com"


def test_github_host_absent_when_unconfigured() -> None:
    assert "HARNESS_COPILOT_GITHUB_HOST" not in _build_copilot_spawn_env(_make_spec())


def test_no_token_anywhere_leaves_token_unset() -> None:
    """With no token, the wrap must be free to fall back to the harness host's
    own ``gh`` login rather than receiving an empty value."""
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in _build_copilot_spawn_env(_make_spec(auth=None))


def test_bundle_dir_threaded(tmp_path: Path) -> None:
    env = _build_copilot_spawn_env(_make_spec(), workdir=tmp_path)
    assert env["HARNESS_COPILOT_BUNDLE_DIR"] == str(tmp_path)


def test_catalog_default_fills_missing_gateway_model(monkeypatch: pytest.MonkeyPatch) -> None:
    families: list[tuple[str, str]] = []

    def _catalog_model(provider_name: str, *, family: str) -> SimpleNamespace:
        families.append((provider_name, family))
        return SimpleNamespace(model_id="databricks-catalog-default")

    monkeypatch.setattr(workflow_module, "resolve_catalog_model", _catalog_model)
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=DatabricksAuth(profile="oss")))
    assert env["HARNESS_COPILOT_MODEL"] == "databricks-catalog-default"
    assert families == [("databricks", "claude")]


def _write_default_databricks_provider(config_home: Path) -> None:
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {"providers": {"dbx": {"kind": "databricks", "profile": "oss", "default": True}}}
        )
    )


def _use_catalog_default(monkeypatch: pytest.MonkeyPatch, model_id: str) -> None:
    monkeypatch.setattr(
        workflow_module,
        "resolve_catalog_model",
        lambda provider_name, *, family: SimpleNamespace(model_id=model_id),
    )


@pytest.mark.parametrize(
    ("spec_model", "expected_model"),
    [("databricks-gpt-5-5", "databricks-gpt-5-5"), (None, "databricks-catalog-default")],
)
def test_default_databricks_provider_routes_no_auth_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spec_model: str | None,
    expected_model: str,
) -> None:
    _write_default_databricks_provider(tmp_path)
    _use_catalog_default(monkeypatch, "databricks-catalog-default")
    # An ambient token is often present for git; it must not beat the default provider.
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(model=spec_model, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == "oss"
    assert env["HARNESS_COPILOT_MODEL"] == expected_model
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in env


def test_default_databricks_provider_keeps_github_model_on_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_default_databricks_provider(tmp_path)
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(model="gpt-5-mini", auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_MODEL"] == "gpt-5-mini"
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_ambient"


@pytest.mark.parametrize(
    ("gh_login", "expect_gateway"),
    [(None, True), ("gho_cli", False)],
    ids=["without-github-login", "with-github-login"],
)
def test_unset_model_without_github_credential_uses_ambient_databricks(
    monkeypatch: pytest.MonkeyPatch, gh_login: str | None, expect_gateway: bool
) -> None:
    # Host readiness counts this profile as Copilot setup, so the launch must use it.
    monkeypatch.setattr(
        harness_readiness, "_databricks_credential_source", lambda: "Databricks profile ws"
    )
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: gh_login)
    _use_catalog_default(monkeypatch, "databricks-catalog-default")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    if expect_gateway:
        assert env["HARNESS_COPILOT_GATEWAY"] == "true"
        # The named profile that made readiness pass is the one forwarded.
        assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == "ws"
        assert env["HARNESS_COPILOT_MODEL"] == "databricks-catalog-default"
    else:
        assert env["HARNESS_COPILOT_GATEWAY"] == ""
        assert "HARNESS_COPILOT_MODEL" not in env


def test_unset_model_with_ambient_token_ignores_ambient_databricks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        harness_readiness, "_databricks_credential_source", lambda: "Databricks profile ws"
    )
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_ambient"


@pytest.mark.parametrize(
    ("model", "with_default_provider"),
    [
        ("claude-haiku-4.5", True),
        ("databricks-claude-sonnet-4-6", True),
        ("databricks-claude-sonnet-4-6", False),
    ],
)
def test_stored_copilot_token_keeps_github_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model: str, with_default_provider: bool
) -> None:
    config: dict[str, object] = {"copilot": {"github_token_ref": "env:STORED_COPILOT"}}
    if with_default_provider:
        config["providers"] = {"dbx": {"kind": "databricks", "profile": "oss", "default": True}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setenv("STORED_COPILOT", "gho_stored")
    env = _build_copilot_spawn_env(_make_spec(model=model, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_stored"


def test_databricks_model_routes_through_default_profile() -> None:
    env = _build_copilot_spawn_env(_make_spec(model="databricks-claude-sonnet-4-6", auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    # Empty rather than absent, so the runner's own profile can't leak in.
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == ""
    assert env["HARNESS_COPILOT_MODEL"] == "databricks-claude-sonnet-4-6"


def test_api_key_auth_keeps_github_backend_for_databricks_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A runner launched from a gateway session inherits these; the launch must override them.
    monkeypatch.setenv("HARNESS_COPILOT_GATEWAY", "true")
    monkeypatch.setenv("HARNESS_COPILOT_DATABRICKS_PROFILE", "inherited")
    env = _build_copilot_spawn_env(
        _make_spec(model="databricks-claude-sonnet-4-6", auth=ApiKeyAuth(api_key="gho_fromspec"))
    )
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_fromspec"


def test_provider_auth_naming_databricks_provider_routes_through_gateway(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"dbx": {"kind": "databricks", "profile": "ws"}}})
    )
    env = _build_copilot_spawn_env(
        _make_spec(model="databricks-claude-sonnet-4-6", auth=ProviderAuth(name="dbx"))
    )
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == "ws"


@pytest.mark.parametrize(
    "auth",
    [DatabricksAuth(profile="ws"), ProviderAuth(name="dbx"), None],
    ids=["databricks-auth", "provider-auth", "legacy-profile"],
)
def test_databricks_selection_rejects_github_model_id(
    tmp_path: Path, auth: DatabricksAuth | ProviderAuth | None
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"dbx": {"kind": "databricks", "profile": "ws"}}})
    )
    spec = _make_spec(model="claude-haiku-4.5", auth=auth)
    if auth is None:
        spec.executor.profile = "ws"
    with pytest.raises(HarnessConfigurationError, match="not a Databricks"):
        _build_copilot_spawn_env(spec)


_COMPATIBLE_PROVIDER = {
    "kind": "gateway",
    "anthropic": {
        "base_url": "https://llm.example.com",
        "api_key_ref": "env:ROUTER_KEY",
        "models": {"default": "claude-sonnet-4-6"},
    },
    "openai": {
        "base_url": "https://llm.example.com/v1",
        "api_key_ref": "env:ROUTER_KEY",
        "wire_api": "chat",
        "models": {"default": "gpt-5-5"},
    },
}


@pytest.mark.parametrize(
    ("model", "endpoint", "provider_type", "wire_api"),
    [
        ("claude-sonnet-4-6", "https://llm.example.com", "anthropic", None),
        ("gpt-5-5", "https://llm.example.com/v1", "openai", "completions"),
        (None, "https://llm.example.com/v1", "openai", "completions"),
    ],
    ids=["claude-model", "gpt-model", "provider-default"],
)
def test_provider_auth_naming_compatible_provider_routes_through_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    endpoint: str,
    provider_type: str,
    wire_api: str | None,
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"router": _COMPATIBLE_PROVIDER}})
    )
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    # A runner launched from another provider session inherits this.
    monkeypatch.setenv("HARNESS_COPILOT_PROVIDER_WIRE_API", "responses")
    env = _build_copilot_spawn_env(_make_spec(model=model, auth=ProviderAuth(name="router")))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_PROVIDER_BASE_URL"] == endpoint
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == provider_type
    assert env["HARNESS_COPILOT_PROVIDER_AUTH_COMMAND"] == "printf %s fixture-key"
    # Empty rather than absent, so an inherited wire API can't leak in.
    assert env["HARNESS_COPILOT_PROVIDER_WIRE_API"] == (wire_api or "")
    assert env["HARNESS_COPILOT_MODEL"] == (model or "gpt-5-5")
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in env


def test_claude_model_uses_the_only_family_an_openai_gateway_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    openai_only = {"kind": "gateway", "openai": _COMPATIBLE_PROVIDER["openai"]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": {"router": openai_only}}))
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    env = _build_copilot_spawn_env(
        _make_spec(model="anthropic/claude-sonnet-4.5", auth=ProviderAuth(name="router"))
    )
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == "openai"
    assert env["HARNESS_COPILOT_PROVIDER_BASE_URL"] == "https://llm.example.com/v1"
    assert env["HARNESS_COPILOT_MODEL"] == "anthropic/claude-sonnet-4.5"


def test_no_model_uses_the_family_that_has_a_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    openai_without_default = {
        key: value for key, value in _COMPATIBLE_PROVIDER["openai"].items() if key != "models"
    }
    provider = {**_COMPATIBLE_PROVIDER, "openai": openai_without_default}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": {"router": provider}}))
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=ProviderAuth(name="router")))
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == "anthropic"
    assert env["HARNESS_COPILOT_PROVIDER_BASE_URL"] == "https://llm.example.com"
    assert env["HARNESS_COPILOT_MODEL"] == "claude-sonnet-4-6"


def test_provider_without_an_anthropic_or_openai_family_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gemini_only = {
        "kind": "key",
        "gemini": {"base_url": "https://llm.example.com", "api_key_ref": "env:ROUTER_KEY"},
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": {"router": gemini_only}}))
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    with pytest.raises(HarnessConfigurationError, match="no anthropic or openai family"):
        _build_copilot_spawn_env(
            _make_spec(model="gemini-3-pro", auth=ProviderAuth(name="router"))
        )


def test_provider_model_alias_resolves_to_concrete_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    aliased = {
        "kind": "gateway",
        "anthropic": {
            "base_url": "https://llm.example.com",
            "api_key_ref": "env:ROUTER_KEY",
            "models": {"default": "sonnet", "sonnet": "claude-sonnet-4-6"},
        },
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": {"router": aliased}}))
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=ProviderAuth(name="router")))
    assert env["HARNESS_COPILOT_MODEL"] == "claude-sonnet-4-6"
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == "anthropic"
    # An explicit alias picks the family that defines it, even next to an openai family.
    both = {**aliased, "openai": _COMPATIBLE_PROVIDER["openai"]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"providers": {"router": both}}))
    env = _build_copilot_spawn_env(_make_spec(model="sonnet", auth=ProviderAuth(name="router")))
    assert env["HARNESS_COPILOT_MODEL"] == "claude-sonnet-4-6"
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == "anthropic"


def test_setup_provider_choice_routes_through_named_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"router": _COMPATIBLE_PROVIDER},
                "copilot": {
                    "github_token_ref": "env:GH_TOKEN",
                    "backend": "provider",
                    "provider": "router",
                },
            }
        )
    )
    monkeypatch.setenv("ROUTER_KEY", "fixture-key")
    monkeypatch.setenv("GH_TOKEN", "gho_stored")
    env = _build_copilot_spawn_env(_make_spec(model="claude-haiku-4-5", auth=None))
    assert env["HARNESS_COPILOT_PROVIDER_TYPE"] == "anthropic"
    assert env["HARNESS_COPILOT_MODEL"] == "claude-haiku-4-5"
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in env


def test_setup_provider_choice_naming_missing_provider_fails(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"copilot": {"backend": "provider", "provider": "gone"}})
    )
    with pytest.raises(OmnigentError, match=r"copilot\.provider"):
        _build_copilot_spawn_env(_make_spec(auth=None))


def test_provider_auth_naming_subscription_provider_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump({"providers": {"sub": {"kind": "subscription", "cli": "claude"}}})
    )
    with pytest.raises(HarnessConfigurationError, match=r"routes only through"):
        _build_copilot_spawn_env(_make_spec(auth=ProviderAuth(name="sub")))


def test_provider_auth_naming_missing_provider_is_rejected() -> None:
    with pytest.raises(HarnessConfigurationError, match="not configured"):
        _build_copilot_spawn_env(_make_spec(auth=ProviderAuth(name="absent")))


def _write_copilot_config(config_home: Path, copilot: dict[str, object]) -> None:
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"dbx": {"kind": "databricks", "profile": "oss"}},
                "copilot": copilot,
            }
        )
    )


def test_setup_databricks_choice_outranks_stored_github_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No ``default:`` on the provider: the Copilot-specific selection alone routes.
    _write_copilot_config(
        tmp_path,
        {
            "github_token_ref": "env:GH_TOKEN",
            "backend": "databricks",
            "databricks_provider": "dbx",
        },
    )
    monkeypatch.setenv("GH_TOKEN", "gho_stored")
    _use_catalog_default(monkeypatch, "databricks-catalog-default")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == "oss"
    assert "HARNESS_COPILOT_GITHUB_TOKEN" not in env


def test_setup_databricks_choice_keeps_github_model_on_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_copilot_config(
        tmp_path,
        {
            "github_token_ref": "env:GH_TOKEN",
            "backend": "databricks",
            "databricks_provider": "dbx",
        },
    )
    monkeypatch.setenv("GH_TOKEN", "gho_stored")
    env = _build_copilot_spawn_env(_make_spec(model="gpt-5-mini", auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_stored"


def test_setup_github_choice_ignores_default_databricks_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {"dbx": {"kind": "databricks", "profile": "oss", "default": True}},
                "copilot": {"backend": "github"},
            }
        )
    )
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_ambient"


def test_setup_databricks_choice_with_missing_provider_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_copilot_config(tmp_path, {"backend": "databricks", "databricks_provider": "gone"})
    monkeypatch.setenv("GH_TOKEN", "gho_ambient")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == ""
    assert env["HARNESS_COPILOT_GITHUB_TOKEN"] == "gho_ambient"


def test_unset_model_with_environment_credentials_forwards_no_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Environment credentials have no profile name; the gateway resolves them itself.
    monkeypatch.setattr(
        harness_readiness,
        "_databricks_credential_source",
        lambda: "Databricks environment variables",
    )
    _use_catalog_default(monkeypatch, "databricks-catalog-default")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == ""


@pytest.mark.parametrize(
    ("selector", "expected_profile"), [("team-b", "team-b"), (None, "team-a")]
)
def test_ambient_fallback_honors_databricks_config_profile_over_first_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    selector: str | None,
    expected_profile: str,
) -> None:
    # A real two-profile config: A is first, B is selected by the ambient selector.
    cfg = tmp_path / "databrickscfg"
    cfg.write_text(
        "[team-a]\nhost = https://a.example.com\ntoken = synthetic-a\n\n"
        "[team-b]\nhost = https://b.example.com\ntoken = synthetic-b\n"
    )
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg))
    for var in ("DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CONFIG_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    if selector is not None:
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", selector)
    monkeypatch.setattr(
        harness_readiness, "_databricks_credential_source", _REAL_CREDENTIAL_SOURCE
    )
    _use_catalog_default(monkeypatch, "databricks-catalog-default")
    env = _build_copilot_spawn_env(_make_spec(model=None, auth=None))
    assert env["HARNESS_COPILOT_GATEWAY"] == "true"
    assert env["HARNESS_COPILOT_DATABRICKS_PROFILE"] == expected_profile
