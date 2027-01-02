"""Native Claude Code launch through a ``kind: foundry`` (Microsoft Foundry) provider."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from omnigent.harnesses.claude_native import main as claude_native
from omnigent.onboarding.provider_config import ProviderEntry, load_providers

_ENDPOINT = "https://team-foundry.services.ai.azure.com/anthropic"
_MODELS = {
    "default": "claude-sonnet-5-5",
    "opus": "claude-opus-5-5",
    "haiku": "claude-haiku-5-5",
}


def _entry(**extra: object) -> ProviderEntry:
    raw: dict[str, object] = {
        "kind": "foundry",
        "resource": "team-foundry",
        "anthropic": {"models": dict(_MODELS)},
        **extra,
    }
    return load_providers({"providers": {"foundry": raw}})["foundry"]


@pytest.fixture()
def _isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate provider config and ambient credentials."""
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in (
        "ANTHROPIC_API_KEY",
        "OMNIGENT_ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "OMNIGENT_OPENAI_API_KEY",
        "DATABRICKS_CONFIG_PROFILE",
        "CLAUDE_CODE_USE_GATEWAY",
    ):
        monkeypatch.delenv(var, raising=False)
    return tmp_path


def test_entra_config_runs_claude_code_in_foundry_mode() -> None:
    """Without a key, Foundry mode is on, deployments are pinned, and no secret is set."""
    cfg = claude_native._foundry_config_for_native_claude(_entry())

    assert cfg is not None
    assert cfg.env == {
        "CLAUDE_CODE_USE_FOUNDRY": "1",
        "ANTHROPIC_FOUNDRY_BASE_URL": _ENDPOINT,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-opus-5-5",
        "ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-sonnet-5-5",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5",
    }
    # Claude Code's Azure credential chain authenticates; no helper, no key.
    assert cfg.api_key_helper is None
    assert cfg.model == "claude-sonnet-5-5"
    assert set(cfg.routable_models) == {
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-haiku-5-5",
    }
    # Inherited Foundry credentials and other transports must not win over Entra ID.
    assert set(claude_native.native_claude_auth_env_unset(cfg)) >= {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "ANTHROPIC_FOUNDRY_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_GATEWAY",
    }


def test_api_key_rides_foundry_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A configured key reaches Claude Code as ANTHROPIC_FOUNDRY_API_KEY and stays set."""
    monkeypatch.setenv("TEST_FOUNDRY_KEY", "foundry-key-value")
    cfg = claude_native._foundry_config_for_native_claude(
        _entry(api_key_ref="env:TEST_FOUNDRY_KEY")
    )

    assert cfg is not None
    assert cfg.env["ANTHROPIC_FOUNDRY_API_KEY"] == "foundry-key-value"
    unset = claude_native.native_claude_auth_env_unset(cfg)
    assert "ANTHROPIC_FOUNDRY_API_KEY" not in unset
    assert "ANTHROPIC_FOUNDRY_AUTH_TOKEN" in unset


def test_foundry_config_treats_models_as_deployment_names() -> None:
    """Deployment names are not canonical ids, and logs name the Foundry origin."""
    cfg = claude_native._foundry_config_for_native_claude(_entry())

    assert cfg is not None
    assert not claude_native._serves_canonical_anthropic_ids(cfg)
    assert claude_native.claude_launch_endpoint_label(cfg) == (
        "the Microsoft Foundry resource at https://team-foundry.services.ai.azure.com"
    )


def test_spec_less_launch_resolves_foundry_default(_isolated_config: Path) -> None:
    """A Foundry default in config.yaml drives the bare ``omnigent claude`` terminal env."""
    (_isolated_config / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "foundry": {
                        "kind": "foundry",
                        "resource": "team-foundry",
                        "default": True,
                        "anthropic": {"models": dict(_MODELS)},
                    }
                }
            }
        )
    )

    cfg = claude_native.resolve_native_claude_config(spec=None, refresh_models=False)
    assert cfg is not None
    terminal_env = claude_native.build_native_claude_terminal_env(cfg)

    assert terminal_env["CLAUDE_CODE_USE_FOUNDRY"] == "1"
    assert terminal_env["ANTHROPIC_FOUNDRY_BASE_URL"] == _ENDPOINT
    assert terminal_env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-sonnet-5-5"
    assert "ANTHROPIC_BASE_URL" not in terminal_env
    assert "ANTHROPIC_FOUNDRY_API_KEY" not in terminal_env
