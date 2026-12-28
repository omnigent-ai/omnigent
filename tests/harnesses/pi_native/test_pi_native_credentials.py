"""Tests for omnigent.harnesses.pi_native.credentials (native Pi provider wiring)."""

from __future__ import annotations

import json
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from omnigent.harnesses.pi_native import auth_command
from omnigent.harnesses.pi_native import credentials as creds
from omnigent.inner._proc import process_alive
from omnigent.onboarding.providers import ModelInfo
from tests._helpers.pi_native import seed_pi_own_login_catalog
from tests._helpers.providers import isolate_provider_resolution


@pytest.fixture(autouse=True)
def _isolate_host_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda provider_name, *, family, **kwargs: SimpleNamespace(
            model_id=f"catalog-{provider_name}-{family}-default"
        ),
    )
    # The resolver consults Pi's own login catalog (~/.pi/agent by default);
    # point it at an empty dir so a developer's real login can't flip outcomes.
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(tmp_path / "pi-agent"))


def _databricks_config() -> dict[str, object]:
    """A config whose default provider is a Databricks profile (serves pi)."""
    return {
        "providers": {
            "databricks": {"kind": "databricks", "default": True, "profile": "demo-staging"},
        }
    }


def test_resolves_databricks_default_to_anthropic_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Databricks default → Pi anthropic-messages gateway provider.

    The Databricks profile is marked default for the anthropic/openai surfaces
    (not ``pi`` directly), so the resolver must fall back to the Anthropic
    surface — which Pi speaks natively — and build a gateway provider with a
    bearer-token refresh command.
    """
    from omnigent.inner import databricks_executor

    def _host(profile: str | None) -> str:
        return "https://wkspc.example.com/"

    monkeypatch.setattr(databricks_executor, "_read_databrickscfg_host", _host)
    monkeypatch.setattr(creds, "_run_auth_command", lambda command: None)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://wkspc.example.com/ai-gateway/anthropic"
    assert provider.model == "catalog-databricks-claude-default"
    assert provider.auth_header is True
    # apiKey is a "!command" so Pi refreshes the gateway token per request.
    assert provider.api_key.startswith("!")
    assert "demo-staging" in provider.api_key


def test_databricks_unresolvable_host_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """No host for the profile → fall back to Pi's own login (None)."""
    from omnigent.inner import databricks_executor

    def _no_host(profile: str | None) -> None:
        return None

    monkeypatch.setattr(databricks_executor, "_read_databrickscfg_host", _no_host)
    assert creds.resolve_pi_native_provider(config_loader=_databricks_config) is None


def test_databricks_unresolvable_credentials_sets_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired token → provider still resolves but carries a re-auth warning.

    Pi launches fine (its ``!command`` apiKey may recover), but a silent dead
    session is worse than a visible notice — so the resolver flags it.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )

    def _boom(profile: str | None):
        raise OSError("refresh token is invalid")

    monkeypatch.setattr(creds, "resolve_databricks_workspace", _boom)
    monkeypatch.setattr(creds, "_run_auth_command", lambda command: None)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.credential_warning is not None
    assert "demo-staging" in provider.credential_warning
    assert "databricks auth login" in provider.credential_warning


def test_databricks_sdk_probe_failure_with_working_auth_command_has_no_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SDK probe fails but Pi's apiKey command mints a token -> no false warning.

    The SDK rejects a ``databricks`` wrapper shim on PATH that the apiKey
    command runs fine, so the command decides whether the session works.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )

    def _boom(profile: str | None):
        raise OSError("databricks-sdk could not mint a token")

    monkeypatch.setattr(creds, "resolve_databricks_workspace", _boom)
    commands: list[str] = []

    def _auth(command: str) -> str:
        commands.append(command)
        return "cmd-tok"

    monkeypatch.setattr(creds, "_run_auth_command", _auth)
    fetched: list[tuple[str, str]] = []

    def _fetch(host: str, token: str):
        fetched.append((host, token))
        return [], [], [], []

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _fetch)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.credential_warning is None
    assert commands == [provider.api_key.removeprefix("!")]
    assert fetched == [("https://wkspc.example.com", "cmd-tok")]


def test_databricks_model_list_failure_has_no_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Creds resolve but the model-list fetch fails → benign, no warning."""
    from omnigent.inner import databricks_executor
    from omnigent.runtime.credentials import databricks as rt_databricks

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: rt_databricks.WorkspaceCreds(
            host="https://wkspc.example.com", token="tok"
        ),
    )

    def _fetch_boom(host: str, token: str):
        raise RuntimeError("network blip")

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _fetch_boom)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.credential_warning is None


def test_key_provider_resolves_to_inline_family() -> None:
    """A key-kind provider with an anthropic family → inline Pi provider."""
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test-literal",
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="claude-sonnet-4-6", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.api_key == "sk-test-literal"
    assert provider.auth_header is False
    assert provider.model == "claude-sonnet-4-6"


def test_inline_databricks_gateway_enumerates_all_families(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An inline gateway on a Databricks Unity Gateway surfaces every family.

    The web UI's credential flow writes a single-family ``openai-gateway`` when
    the Databricks Unity Gateway is entered for Codex, and pins it as Pi's default
    when nothing else serves Pi. Pi must not be capped to that one family: the
    gateway fronts a workspace serving Claude, GPT and Gemini, so the resolver
    enumerates the workspace and exposes all of them — Claude on Pi's native
    Anthropic surface, GPT/Gemini as additional providers — while the configured
    default stays the launch model.
    """
    canned = (
        [{"id": "system.ai.claude-opus-5"}],  # claude → anthropic surface
        [{"id": "system.ai.gpt-5"}],  # gpt → responses surface
        [],  # completions
        [{"id": "system.ai.gemini-3-flash"}],  # gemini → mlflow surface
    )
    monkeypatch.setattr(creds, "_fetch_pi_model_lists", lambda host, token: canned)
    config = {
        "providers": {
            "openai-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
                    "api_key": "gw-token",
                    "wire_api": "responses",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    # Claude on the native Anthropic surface — not a single-family OpenAI config.
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://wkspc.cloud.databricks.com/ai-gateway/anthropic"
    assert [m["id"] for m in provider.extra_models] == ["system.ai.claude-opus-5"]
    # GPT and Gemini surface as additional providers (the openai-only bug hid these).
    assert set(provider.additional_providers) == {"omnigent-openai", "omnigent-mlflow"}
    # The configured default is still what Pi launches with, served by its surface.
    assert provider.model == "system.ai.gpt-5"
    rendered = provider.to_models_config()["providers"]
    assert [m["id"] for m in rendered["omnigent-openai"]["models"]] == ["system.ai.gpt-5"]


def _databricks_openai_gateway_config(**family_extra: object) -> dict[str, object]:
    return {
        "providers": {
            "openai-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
                    "api_key": "gw-token",
                    "wire_api": "responses",
                    "models": {"default": "system.ai.gpt-5", **family_extra},
                },
            }
        }
    }


def test_inline_databricks_gateway_keeps_configured_model_when_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed workspace listing keeps the configured model on its own surface.

    A token without Unity Catalog access (or an unreachable workspace) must not
    swap the working OpenAI config for a Claude default the gateway may reject.
    """

    def _boom(host: str, token: str):
        raise RuntimeError("403 from unity-catalog/model-services")

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _boom)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_openai_gateway_config)

    assert provider is not None
    assert provider.api == "openai-responses"
    assert provider.base_url == "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1"
    assert provider.model == "system.ai.gpt-5"
    assert not provider.additional_providers


def test_inline_mlflow_gemini_keeps_chat_route_when_discovery_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inline gateways keep their configured wire when discovery is unavailable."""
    monkeypatch.setattr(creds, "_fetch_pi_model_lists", lambda *_: ([], [], [], []))
    monkeypatch.setattr(creds, "_is_databricks_ai_gateway_url", lambda _: True)
    base_url = "https://workspace.example.test/ai-gateway/mlflow/v1"
    config = {
        "providers": {
            "gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": base_url,
                    "api_key": "synthetic-key",
                    "wire_api": "chat",
                    "models": {"default": "system.ai.gemini-example"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.api == "openai-completions"
    assert provider.base_url == base_url
    assert provider.model == "system.ai.gemini-example"
    assert not provider.additional_providers


def test_inline_databricks_gateway_respects_curated_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A configured multi-model tier map is a shortlist; it is not widened."""

    def _unexpected(host: str, token: str):
        raise AssertionError("a curated tier map must not trigger enumeration")

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _unexpected)

    provider = creds.resolve_pi_native_provider(
        config_loader=lambda: _databricks_openai_gateway_config(mini="system.ai.gpt-5-mini")
    )

    assert provider is not None
    assert provider.api == "openai-responses"
    assert provider.curated_models is True
    assert [m["id"] for m in provider.extra_models] == ["system.ai.gpt-5", "system.ai.gpt-5-mini"]


def test_inline_databricks_gateway_enumerates_only_the_selected_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Family priority is unchanged: a working first family is never overridden.

    With no override the Anthropic family leads, so a vendor-direct Anthropic
    key wins and the OpenAI family's Databricks gateway is never listed. A GPT
    override selects the OpenAI family, and only then is the gateway enumerated.
    """
    listings: list[str] = []

    def _listing(host: str, token: str):
        listings.append(host)
        return ([{"id": "system.ai.claude-opus-5"}], [{"id": "system.ai.gpt-5"}], [], [])

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _listing)
    config = {
        "providers": {
            "mixed": {
                "kind": "gateway",
                "default": "pi",
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-ant",
                    "models": {"default": "claude-opus-4-8"},
                },
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
                    "api_key": "gw-token",
                    "wire_api": "responses",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    default = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert default is not None
    assert default.base_url == "https://api.anthropic.com"
    assert not default.additional_providers
    assert listings == []

    override = creds.resolve_pi_native_provider(
        model="system.ai.gpt-5", config_loader=lambda: config
    )
    assert override is not None
    assert override.base_url == "https://wkspc.cloud.databricks.com/ai-gateway/anthropic"
    assert override.model == "system.ai.gpt-5"
    assert "omnigent-openai" in override.additional_providers
    assert listings == ["https://wkspc.cloud.databricks.com"]


def test_inline_databricks_gateway_leaves_unused_family_secret_unresolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later family's unset secret is not expanded when an earlier family wins."""
    monkeypatch.delenv("OMNIGENT_TEST_UNSET_GATEWAY_KEY", raising=False)
    config = {
        "providers": {
            "mixed": {
                "kind": "gateway",
                "default": "pi",
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-ant",
                    "models": {"default": "claude-opus-4-8"},
                },
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
                    "api_key": "$OMNIGENT_TEST_UNSET_GATEWAY_KEY",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.api_key == "sk-ant"


def test_inline_databricks_gateway_mlflow_url_derives_surfaces_from_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An MLflow-surface input still puts Claude on ``/ai-gateway/anthropic``."""
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [],
            [],
            [{"id": "system.ai.gemini-3-flash"}],
        ),
    )
    config = {
        "providers": {
            "oss-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/mlflow/v1",
                    "api_key": "gw-token",
                    "wire_api": "chat",
                    "models": {"default": "system.ai.gemini-3-flash"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.base_url == "https://wkspc.cloud.databricks.com/ai-gateway/anthropic"
    assert provider.model == "system.ai.gemini-3-flash"
    rendered = provider.to_models_config()["providers"]
    assert rendered["omnigent-mlflow"]["baseUrl"] == (
        "https://wkspc.cloud.databricks.com/ai-gateway/mlflow/v1"
    )
    assert [m["id"] for m in rendered["omnigent-mlflow"]["models"]] == ["system.ai.gemini-3-flash"]


def test_inline_databricks_gateway_partial_listing_keeps_default_on_declared_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default the listing omits stays on its configured surface, not a guessed one."""
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: ([{"id": "system.ai.claude-opus-5"}], [], [], []),
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_openai_gateway_config)

    assert provider is not None
    assert provider.model == "system.ai.gpt-5"
    rendered = provider.to_models_config()["providers"]
    assert "omnigent-mlflow" not in rendered
    assert rendered["omnigent-openai"]["baseUrl"] == (
        "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1"
    )
    assert [m["id"] for m in rendered["omnigent-openai"]["models"]] == ["system.ai.gpt-5"]


@pytest.mark.parametrize("default_listed", [True, False], ids=["listed", "omitted"])
def test_inline_databricks_gateway_keeps_configured_limits_on_default(
    monkeypatch: pytest.MonkeyPatch, default_listed: bool
) -> None:
    """Explicit ``context_window`` / ``max_output_tokens`` survive enumeration.

    They outrank the listing's metadata for the configured default, whether the
    workspace listed that default or the default had to be registered on its
    declared surface.
    """
    gpt = [{"id": "system.ai.gpt-5", "contextWindow": 128000, "maxTokens": 16384}]
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            gpt if default_listed else [],
            [],
            [],
        ),
    )
    config = _databricks_openai_gateway_config()
    config["providers"]["openai-gateway"]["openai"].update(
        {"context_window": 1_000_000, "max_output_tokens": 8192}
    )

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    rendered = provider.to_models_config()["providers"]
    entry = next(m for m in rendered["omnigent-openai"]["models"] if m["id"] == "system.ai.gpt-5")
    assert entry["contextWindow"] == 1_000_000
    assert entry["maxTokens"] == 8192


def test_inline_databricks_gateway_picking_omitted_default_keeps_its_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Selecting the configured default from the picker launches on its declared surface.

    With a partial listing the picker offers the omitted default under
    ``omnigent-openai``; resolving that explicit selection must register it there
    too, not on a surface guessed from its name.
    """
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: ([{"id": "system.ai.claude-opus-5"}], [], [], []),
    )
    config = _databricks_openai_gateway_config()

    options = creds.pi_native_model_options(config_loader=lambda: config)
    option = next(o for o in options if o["id"] == "omnigent-openai/system.ai.gpt-5")

    provider = creds.resolve_pi_native_provider(
        model=option["model"], config_loader=lambda: config
    )

    assert provider is not None
    assert provider.model == "system.ai.gpt-5"
    rendered = provider.to_models_config()["providers"]
    assert "omnigent-mlflow" not in rendered
    assert [m["id"] for m in rendered["omnigent-openai"]["models"]] == ["system.ai.gpt-5"]


def test_run_auth_command_uses_the_shell() -> None:
    """An inline ``auth_command`` may use shell syntax; the listing token honors it."""
    assert creds._run_auth_command("printf 'tok' | tr a-z A-Z") == "TOK"
    assert creds._run_auth_command("exit 3") is None


def test_run_auth_command_undecodable_output_is_a_failed_mint() -> None:
    """Non-UTF-8 output is a failed token mint, not an exception for the caller."""
    assert creds._run_auth_command("printf '\\xff\\xfe'") is None


def test_inline_databricks_gateway_failed_token_mint_keeps_the_provider() -> None:
    """A failing ``auth_command`` skips discovery but keeps the configured provider.

    Pi must not lose its provider (and fall to its own login) because the
    one-shot listing token could not be minted; the single-family config with
    the ``!command`` apiKey still launches, and Pi retries the command itself.
    """
    config = {
        "providers": {
            "openai-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
                    "auth_command": "printf '\\xff\\xfe'",
                    "wire_api": "responses",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.api == "openai-responses"
    assert provider.model == "system.ai.gpt-5"
    assert provider.api_key == "!printf '\\xff\\xfe'"
    assert not provider.additional_providers


def test_run_auth_command_timeout_kills_the_helper(tmp_path: Path) -> None:
    """A helper that stalls past the timeout does not outlive the call."""
    import shlex
    import sys
    import time

    from omnigent.inner._proc import process_alive

    pid_file = tmp_path / "helper.pid"
    helper = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"
    command = shlex.join([sys.executable, "-c", helper, str(pid_file)])

    assert creds._run_auth_command(command, timeout=1.0) is None

    pid = int(pid_file.read_text())
    deadline = time.monotonic() + 5
    while process_alive(pid) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not process_alive(pid)


def test_inline_databricks_gateway_listed_default_follows_the_workspace_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A default the workspace lists is served on the surface the listing reports.

    The entry's declared surface is a fallback for a default the listing omits;
    a listed model follows the workspace's own capability data, as on the
    cli-config and databricks-kind paths. Here a GPT default configured on the
    MLflow surface is listed as a Responses model and is registered there.
    """
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [],
        ),
    )
    config = {
        "providers": {
            "oss-gateway": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://wkspc.cloud.databricks.com/ai-gateway/mlflow/v1",
                    "api_key": "gw-token",
                    "wire_api": "chat",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.model == "system.ai.gpt-5"
    rendered = provider.to_models_config()["providers"]
    assert "omnigent-mlflow" not in rendered
    assert rendered["omnigent-openai"]["baseUrl"] == (
        "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1"
    )
    assert [m["id"] for m in rendered["omnigent-openai"]["models"]] == ["system.ai.gpt-5"]


def test_inline_databricks_gateway_unlisted_override_is_routed_like_databricks_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the configured default carries the entry's declared surface.

    Any other override the listing omits is routed exactly as the
    databricks-kind path routes it: by the model's family classification.
    """
    from omnigent.models.pi_model_compatibility import databricks_pi_surface_for_model

    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: ([{"id": "system.ai.claude-opus-5"}], [], [], []),
    )
    override = "system.ai.gpt-5-mini"
    expected_provider = creds._SURFACE_PROVIDER_IDS[databricks_pi_surface_for_model(override)]

    provider = creds.resolve_pi_native_provider(
        model=override, config_loader=_databricks_openai_gateway_config
    )

    assert provider is not None
    assert provider.model == override
    rendered = provider.to_models_config()["providers"]
    assert [m["id"] for m in rendered[expected_provider]["models"]] == [override]


def _refuse_host_metadata_probe(host: str) -> None:
    raise ConnectionError(f"offline test stub: refusing to probe {host}")


def _use_databricks_config_file(
    monkeypatch: pytest.MonkeyPatch, config_file: Path, contents: str | None
) -> None:
    """Resolve the Databricks workspace only from *config_file* (absent when ``None``).

    ``*.example.test`` hosts stand in for trusted Databricks domains.
    """
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    # Newer SDKs probe the host during Config() and retry an unreachable one for minutes.
    monkeypatch.setattr(
        "databricks.sdk.config.get_host_metadata", _refuse_host_metadata_probe, raising=False
    )
    for name in (
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
        "DATABRICKS_CONFIG_PROFILE",
        "DATABRICKS_CLIENT_ID",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_AUTH_TYPE",
    ):
        monkeypatch.delenv(name, raising=False)
    if contents is not None:
        config_file.write_text(contents)
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(config_file))


_WORKSPACE_PROFILE = "[DEFAULT]\nhost = https://wkspc.example.test\ntoken = dapi-profile\n"


@pytest.mark.parametrize(
    ("databricks_config", "listing", "expected_listing_calls"),
    [
        pytest.param(None, ([], [], [], []), [], id="no-profile"),
        pytest.param(
            _WORKSPACE_PROFILE + "workspace_id = 999\n",
            ([], [], [], []),
            [],
            id="profile-records-another-workspace",
        ),
        pytest.param(
            _WORKSPACE_PROFILE + "workspace_id = 123\n",
            ([], [], [], []),
            [("https://wkspc.example.test", "gw-token")],
            id="empty-listing",
        ),
        pytest.param(
            _WORKSPACE_PROFILE,
            None,
            [("https://wkspc.example.test", "gw-token")],
            id="listing-error",
        ),
    ],
)
def test_inline_dedicated_gateway_falls_back_to_single_family(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    databricks_config: str | None,
    listing: tuple[list, list, list, list] | None,
    expected_listing_calls: list[tuple[str, str]],
) -> None:
    """A dedicated host stays on its configured model unless its workspace lists more."""
    _use_databricks_config_file(monkeypatch, tmp_path / "databrickscfg", databricks_config)
    listing_calls: list[tuple[str, str]] = []

    def _listing(host: str, token: str):
        listing_calls.append((host, token))
        if listing is None:
            raise httpx.ConnectError("workspace unreachable")
        return listing

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _listing)
    config = {
        "providers": {
            "anthropic-gateway": {
                "kind": "gateway",
                "default": "pi",
                "anthropic": {
                    "base_url": "https://123.ai-gateway.example.test/anthropic",
                    "api_key": "gw-token",
                    "models": {"default": "system.ai.claude-opus-5"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://123.ai-gateway.example.test/anthropic"
    assert provider.model == "system.ai.claude-opus-5"
    assert not provider.additional_providers
    assert listing_calls == expected_listing_calls


@pytest.mark.parametrize(
    ("family", "surface_path", "default_model", "default_provider"),
    [
        ("anthropic", "/anthropic", "system.ai.claude-opus-5", "omnigent"),
        ("openai", "/codex/v1", "system.ai.gpt-5", "omnigent-openai"),
    ],
)
def test_inline_dedicated_gateway_with_profile_routes_each_family_to_its_surface(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    family: str,
    surface_path: str,
    default_model: str,
    default_provider: str,
) -> None:
    """Listed families launch on the dedicated host; Gemini uses the profile's workspace."""
    _use_databricks_config_file(
        monkeypatch,
        tmp_path / "databrickscfg",
        "[DEFAULT]\nhost = https://wkspc.example.test\ntoken = dapi-profile\n",
    )
    listing_calls: list[tuple[str, str]] = []

    def _listing(host: str, token: str):
        listing_calls.append((host, token))
        return (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [{"id": "system.ai.gemini-3-flash"}],
        )

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _listing)
    family_config = {"api_key": "gw-token", "models": {"default": default_model}}
    if family == "openai":
        family_config["wire_api"] = "responses"
    config = {
        "providers": {
            "gateway": {
                "kind": "gateway",
                "default": True,
                family: {
                    "base_url": f"https://123.ai-gateway.example.test{surface_path}",
                    **family_config,
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert listing_calls == [("https://wkspc.example.test", "gw-token")]
    assert provider is not None
    assert provider.model == default_model
    rendered = provider.to_models_config()["providers"]
    assert {pid: payload["baseUrl"] for pid, payload in rendered.items()} == {
        "omnigent": "https://123.ai-gateway.example.test/anthropic",
        "omnigent-openai": "https://123.ai-gateway.example.test/codex/v1",
        "omnigent-mlflow": "https://wkspc.example.test/ai-gateway/mlflow/v1",
    }
    assert default_model in [m["id"] for m in rendered[default_provider]["models"]]


def test_inline_dedicated_gateway_with_workspace_profile_offers_every_family(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A dedicated gateway host offers every family once a profile names its workspace."""
    _use_databricks_config_file(
        monkeypatch,
        tmp_path / "databrickscfg",
        "[DEFAULT]\nhost = https://wkspc.example.test\ntoken = dapi-test\n",
    )
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [{"id": "system.ai.gemini-3-flash"}],
        ),
    )
    config = {
        "providers": {
            "gateway": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://123.ai-gateway.example.test/codex/v1",
                    "api_key": "gw-token",
                    "wire_api": "responses",
                    "models": {"default": "system.ai.gpt-5"},
                },
            }
        }
    }

    options = creds.pi_native_model_options(
        config_loader=lambda: config,
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    )

    assert {o["model"] for o in options} == {
        "omnigent/system.ai.claude-opus-5",
        "omnigent-openai/system.ai.gpt-5",
        "omnigent-mlflow/system.ai.gemini-3-flash",
    }


def test_databricks_gateway_builder_derives_codex_surface_from_anthropic_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dedicated host's Anthropic URL yields ``/codex/v1``, not ``/anthropic/codex/v1``."""
    monkeypatch.setattr(
        creds, "_databricks_workspace_url_for_gateway", lambda url: "https://wkspc.example.com"
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda command: "tok")
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [],
        ),
    )

    provider = creds._databricks_gateway_pi_provider(
        gateway_base_url="https://123.ai-gateway.cloud.databricks.com/anthropic",
        model=None,
        auth_command="print-token",
    )

    codex_url = "https://123.ai-gateway.cloud.databricks.com/codex/v1"
    assert provider.base_url == "https://123.ai-gateway.cloud.databricks.com/anthropic"
    assert provider.databricks_surfaces[creds.DatabricksPiSurface.RESPONSES] == codex_url
    assert provider.additional_providers["omnigent-openai"]["baseUrl"] == codex_url


def test_inline_non_databricks_gateway_stays_single_family() -> None:
    """A non-Databricks gateway keeps single-family behavior (no enumeration)."""
    config = {
        "providers": {
            "openrouter": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": "sk-test",
                    "wire_api": "responses",
                    "models": {"default": "openai/gpt-4o"},
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)

    assert provider is not None
    assert provider.api == "openai-responses"
    assert provider.base_url == "https://openrouter.ai/api/v1"
    assert provider.model == "openai/gpt-4o"
    assert not provider.additional_providers


def test_managed_picker_prefix_is_not_part_of_provider_model() -> None:
    """A managed picker value resolves its provider-local model id."""
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test-literal",
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(
        model="omnigent/claude-opus-4-7", config_loader=lambda: config
    )

    assert provider is not None
    assert provider.model == "claude-opus-4-7"


def _openrouter_default_pi_config() -> dict[str, object]:
    return {
        "providers": {
            "openrouter": {
                "kind": "gateway",
                "default": "pi",
                "openai": {
                    "base_url": "https://openrouter.ai/api/v1",
                    "api_key": "sk-or-testkey",
                    "wire_api": "chat",
                },
            }
        }
    }


def test_pi_own_login_reference_classification(tmp_path: Path) -> None:
    seed_pi_own_login_catalog(tmp_path, "openai-codex", ["gpt-5.6-sol"])

    assert creds.pi_own_login_serves_reference("openai-codex/gpt-5.6-sol", tmp_path)
    assert not creds.pi_own_login_serves_reference("anthropic/claude-opus-5", tmp_path)
    assert not creds.pi_own_login_serves_reference("openai-codex/gpt-4o", tmp_path)
    assert not creds.pi_own_login_serves_reference("gpt-5.6-sol", tmp_path)
    assert not creds.pi_own_login_serves_reference("/gpt-5.6-sol", tmp_path)
    assert not creds.pi_own_login_serves_reference("openai-codex/", tmp_path)
    assert not creds.pi_own_login_serves_reference(None, tmp_path)
    assert not creds.pi_own_login_serves_reference("", tmp_path)


def test_pi_own_login_reference_matches_slash_bearing_model_id(tmp_path: Path) -> None:
    seed_pi_own_login_catalog(tmp_path, "openrouter", ["qwen/qwen3-coder"])

    assert creds.pi_own_login_serves_reference("openrouter/qwen/qwen3-coder", tmp_path)
    assert not creds.pi_own_login_serves_reference("openrouter/qwen", tmp_path)


@pytest.mark.parametrize("curated", [False, True])
@pytest.mark.parametrize(
    ("provider_id", "model_id"),
    [("openai-codex", "gpt-5.6-sol"), ("openai", "gpt-4o"), ("local-gateway", "custom-model")],
)
def test_resolve_prefers_pi_own_login_for_served_reference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, curated: bool, provider_id: str, model_id: str
) -> None:
    selected = f"{provider_id}/{model_id}"
    alternative = f"{provider_id}/picker-model"
    if provider_id == "local-gateway":
        (tmp_path / "models.json").write_text(
            json.dumps(
                {
                    "providers": {
                        provider_id: {
                            "apiKey": "synthetic",
                            "models": [{"id": model_id}, {"id": "picker-model"}],
                        }
                    }
                }
            )
        )
    else:
        seed_pi_own_login_catalog(tmp_path, provider_id, [model_id, "picker-model"])
    if curated:
        (tmp_path / "settings.json").write_text(json.dumps({"enabledModels": [alternative]}))
        # Resolver grammar has real-Pi coverage; this checks inventory versus picker use.
        monkeypatch.setattr(
            creds,
            "scope_models",
            lambda patterns, entries: [creds.ScopableModel(provider_id, "picker-model")],
        )
        assert [o["id"] for o in creds.pi_own_login_model_options(tmp_path)] == [alternative]
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))

    provider = creds.resolve_pi_native_provider(
        model=selected, config_loader=_openrouter_default_pi_config
    )

    assert provider is None


def test_resolve_keeps_gateway_routing_for_unserved_slash_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))

    provider = creds.resolve_pi_native_provider(
        model="openai/gpt-4o-mini", config_loader=_openrouter_default_pi_config
    )

    assert provider is not None
    assert provider.model == "openai/gpt-4o-mini"


def test_resolve_pi_own_login_collision_with_gateway_default_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A slash id served by both Pi's login and the gateway default goes to Pi's login.

    ``openai/gpt-4o-mini`` is also an OpenRouter id, so the host login decides
    the routing; the resolver must say so at WARNING level.
    """
    seed_pi_own_login_catalog(tmp_path, "openai", ["gpt-4o-mini"])
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.pi_native.credentials"):
        provider = creds.resolve_pi_native_provider(
            model="openai/gpt-4o-mini", config_loader=_openrouter_default_pi_config
        )

    assert provider is None
    assert any(
        rec.levelno == logging.WARNING and "openai/gpt-4o-mini" in rec.getMessage()
        for rec in caplog.records
    )


def test_resolve_configured_provider_prefix_wins_over_pi_own_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed_pi_own_login_catalog(tmp_path, "openrouter", ["gpt-4o-mini"])
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))

    provider = creds.resolve_pi_native_provider(
        model="openrouter/gpt-4o-mini", config_loader=_openrouter_default_pi_config
    )

    assert provider is not None
    assert provider.model == "gpt-4o-mini"


@pytest.mark.parametrize(
    ("provider_id", "model_id"), [("openai-codex", "gpt-5.6-sol"), ("openai", "gpt-4o")]
)
def test_resolve_managed_selection_stays_managed_despite_pi_own_login_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider_id: str, model_id: str
) -> None:
    """An explicit managed pick keeps managed routing even if Pi's login serves the same id."""
    seed_pi_own_login_catalog(tmp_path, provider_id, [model_id])
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))

    provider = creds.resolve_pi_native_provider(
        model=f"omnigent/{provider_id}/{model_id}", config_loader=_openrouter_default_pi_config
    )

    assert provider is not None
    assert provider.model == f"{provider_id}/{model_id}"


def test_subscription_default_returns_none() -> None:
    """A subscription (CLI-login) default isn't reusable by Pi → None."""
    config = {"providers": {"claude": {"kind": "subscription", "default": True, "cli": "claude"}}}
    assert creds.resolve_pi_native_provider(config_loader=lambda: config) is None


def test_pi_native_subscription_returns_none() -> None:
    """A pi subscription as the pi-surface default returns None.

    ``kind="subscription", cli="pi"`` signals "use Pi's own native auth".
    When it is configured as the pi-surface default,
    ``resolve_pi_native_provider`` returns ``None`` so Pi reads from its
    own ``~/.pi/agent`` without an Omnigent-managed ``models.json``.
    """
    config = {
        "providers": {"pi-subscription": {"kind": "subscription", "cli": "pi", "default": "pi"}}
    }
    assert creds.resolve_pi_native_provider(config_loader=lambda: config) is None


def test_no_providers_returns_none() -> None:
    """No configured providers → None (Pi uses its own login)."""
    assert creds.resolve_pi_native_provider(config_loader=dict) is None


def test_malformed_config_returns_none() -> None:
    """A loader that raises must not break launch — resolve to None."""

    def _boom() -> dict[str, object]:
        raise RuntimeError("bad config")

    assert creds.resolve_pi_native_provider(config_loader=_boom) is None


def test_unresolvable_secret_falls_back_to_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """A provider whose secret can't resolve → None, not a hard launch failure.

    A key-kind default whose ``api_key`` references an env var absent from the
    runner env makes ``entry.family()`` raise during resolution (not during the
    config load). The contract is "any resolution failure → fall back to Pi's
    own login", so the resolver must swallow it and return ``None`` rather than
    let the exception fail the Pi terminal launch.
    """
    monkeypatch.delenv("PI_NATIVE_AUDIT_UNSET_KEY", raising=False)
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "$PI_NATIVE_AUDIT_UNSET_KEY",
                },
            }
        }
    }
    assert creds.resolve_pi_native_provider(config_loader=lambda: config) is None


def test_to_models_config_shape() -> None:
    """The rendered models.json carries baseUrl/api/apiKey/models (+authHeader)."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://x/ai-gateway/anthropic",
        api="anthropic-messages",
        model="databricks-claude-sonnet-4-6",
        api_key="!get-token",
        auth_header=True,
    )
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]
    assert entry["baseUrl"] == "https://x/ai-gateway/anthropic"
    assert entry["api"] == "anthropic-messages"
    assert entry["apiKey"] == "!get-token"
    assert entry["authHeader"] is True
    assert entry["models"] == [
        {
            "id": "databricks-claude-sonnet-4-6",
            "reasoning": True,
            "compat": {"forceAdaptiveThinking": True},
        }
    ]


def test_to_models_config_attributes_unity_gateway_providers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gateway providers name Pi and Omnigent (plus ug for ug's own headers)."""
    monkeypatch.delenv("OMNIGENT_CI_PIPELINE", raising=False)
    monkeypatch.delenv("OMNIGENT_CI_CONTEXT", raising=False)
    ug_provider: creds._PiProviderPayload = {
        "baseUrl": "https://dbc-1.cloud.databricks.com/ai-gateway/codex/v1",
        "apiKey": "!get-token",
        "api": "openai-responses",
        "models": [{"id": "system.ai.gpt-5-5"}],
        "headers": {"User-Agent": "ucode/0.1.0 pi/0.80.0"},
    }
    other_provider: creds._PiProviderPayload = {
        "baseUrl": "https://openrouter.ai/api/v1",
        "apiKey": "sk-test",
        "api": "openai-completions",
        "models": [{"id": "qwen/qwen3"}],
    }
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://dbc-1.cloud.databricks.com/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.claude-sonnet-5",
        api_key="!get-token",
        auth_header=True,
        additional_providers={"ug-openai": ug_provider, "other": other_provider},
    )

    providers = provider.to_models_config()["providers"]

    assert providers["omnigent"]["headers"] == {
        "Databricks-Custom-Coding-Agent": "pi",
        "Databricks-Custom-Client-Surfaces": "omnigent",
    }
    assert providers["ug-openai"]["headers"] == {
        "User-Agent": "ucode/0.1.0 pi/0.80.0",
        "Databricks-Custom-Coding-Agent": "pi",
        "Databricks-Custom-Client-Surfaces": "omnigent, ug",
    }
    assert "headers" not in providers["other"]
    # The configured payload is shared across renders, so it stays unstamped.
    assert ug_provider["headers"] == {"User-Agent": "ucode/0.1.0 pi/0.80.0"}


def test_write_models_config_is_owner_only(tmp_path: Path) -> None:
    """models.json is written 0600 in a 0700 dir (it may hold a literal key)."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )
    agent_dir = tmp_path / "pi-agent"
    path = creds.write_pi_models_config(agent_dir, provider)

    assert path == agent_dir / "models.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(agent_dir.stat().st_mode) == 0o700
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["providers"]["omnigent"]["apiKey"] == "sk-secret"


@pytest.mark.parametrize(
    ("command", "kind", "token"),
    [
        ("printf 'private-token' | tr a-z A-Z", "ok", "PRIVATE-TOKEN"),
        ("printf private-token; echo private-error >&2; exit 7", "failed_exit", ""),
        ("printf '  '", "empty", ""),
        ("printf '\\377'", "invalid_output", ""),
        ("sleep 20", "timeout", ""),
        ("", "invalid_command", ""),
    ],
)
def test_generated_token_command_reports_only_safe_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, kind: str, token: str
) -> None:
    if os.name != "posix" or shutil.which("node") is None:
        pytest.skip("the native Pi token wrapper requires POSIX and Node")
    if kind == "timeout":
        monkeypatch.setattr(auth_command, "AUTH_TIMEOUT_MS", 500)
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="http://localhost/v1",
        api="openai-completions",
        model="mock-auth",
        api_key="!" + command,
        auth_header=True,
    )
    rendered = provider.to_models_config()
    agent = tmp_path / "agent with spaces"
    written = json.loads(creds.write_pi_models_config(agent, provider, rendered).read_text())
    assert rendered["providers"]["omnigent"]["apiKey"] == "!" + command
    wrapped = written["providers"]["omnigent"]["apiKey"]
    assert "private-token" not in wrapped
    result = subprocess.run(
        wrapped[1:],
        shell=True,
        capture_output=True,
        text=True,
        timeout=12,
        env={**os.environ, "OMNIGENT_PI_NATIVE_PID": "123"},
    )
    assert result.returncode == (0 if kind == "ok" else 1)
    assert result.stdout == token
    assert result.stderr == ""
    auth_dir = agent / auth_command.AUTH_DIR_NAME
    status = next(auth_dir.glob("*.result.json"))
    payload = json.loads(status.read_text())
    assert payload["kind"] == kind
    assert payload["piPid"] == 123
    assert "private-" not in status.read_text()
    for file in auth_dir.iterdir():
        assert stat.S_IMODE(file.stat().st_mode) == 0o600


def test_provider_launch_returns_env_and_args(tmp_path: Path) -> None:
    """pi_native_provider_launch writes config and returns the env + CLI args."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )
    agent_dir = tmp_path / "pi-agent"
    env, args, _warning = creds.pi_native_provider_launch(agent_dir, provider)

    assert env == {creds.PI_CODING_AGENT_DIR_ENV_VAR: str(agent_dir)}
    assert args == ["--provider", "omnigent", "--model", "claude-sonnet-4-6"]
    assert (agent_dir / "models.json").exists()


def test_provider_launch_passes_reasoning_effort_as_thinking(tmp_path: Path) -> None:
    """A session effort becomes ``--thinking <level>`` on the primary provider."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )

    _env, args, warning = creds.pi_native_provider_launch(tmp_path / "pi-agent", provider, "high")

    assert args[-2:] == ["--thinking", "high"]
    assert warning is None


@pytest.mark.parametrize(
    ("effort", "expected"),
    [("none", ["--thinking", "off"]), ("default", []), (None, [])],
)
def test_provider_launch_effort_edge_values(
    tmp_path: Path, effort: str | None, expected: list[str]
) -> None:
    """``none`` becomes pi's ``off``; a clear value omits the flag entirely."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )

    _env, args, warning = creds.pi_native_provider_launch(tmp_path / "pi-agent", provider, effort)

    assert args[4:] == expected
    assert warning is None


@pytest.mark.parametrize(
    ("effort", "expected"),
    [
        ("high", ["--thinking", "high"]),
        ("none", ["--thinking", "off"]),
        ("default", []),
        (None, []),
    ],
)
def test_provider_launch_gateway_routed_model_preserves_effort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, effort: str | None, expected: list[str]
) -> None:
    """Secondary providers use the same effort mapping as the primary."""
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-glm-5-2")
    monkeypatch.setattr(
        "omnigent.inner.pi_settings.prepare_managed_pi_agent_dir",
        lambda *_args, **_kwargs: None,
    )

    _env, args, warning = creds.pi_native_provider_launch(tmp_path / "pi-agent", provider, effort)

    assert args[4:] == expected
    assert warning is None


def test_pi_native_provider_launch_namespaced_model_uses_qualified_arg(
    tmp_path: Path,
) -> None:
    """A model id containing '/' is passed as 'provider/model' to avoid mis-routing.

    Pi's arg parser treats 'provider/model' in --model as a provider override.
    When the model id itself contains a slash (e.g. an OpenRouter-namespaced
    id like 'moonshotai/kimi-k2.5'), passing it bare as --model causes Pi to
    route to the builtin 'moonshotai' provider (which has no API key) rather
    than our custom 'omnigent' provider. The fix qualifies the arg as
    'omnigent/moonshotai/kimi-k2.5' so Pi's findExactModelReferenceMatch
    finds the canonical form under our provider.
    """
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://openrouter.ai/api/v1",
        api="openai-completions",
        model="moonshotai/kimi-k2.5",
        api_key="sk-or-secret",
        auth_header=False,
    )
    agent_dir = tmp_path / "pi-agent"
    _env, args, _warning = creds.pi_native_provider_launch(agent_dir, provider)

    assert args == ["--provider", "omnigent", "--model", "omnigent/moonshotai/kimi-k2.5"]


def test_provider_launch_accepts_provider_qualified_selection(tmp_path: Path) -> None:
    """A start-picker selection chooses its generated Pi provider and model."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
        additional_providers={
            "omnigent-openai": {
                "baseUrl": "https://api.openai.com/v1",
                "api": "openai-responses",
                "apiKey": "sk-openai",
                "models": [{"id": "gpt-5.6-sol"}],
            }
        },
    )

    _, args, _ = creds.pi_native_provider_launch(
        tmp_path / "pi-agent",
        provider,
        selection="omnigent-openai/gpt-5.6-sol",
    )

    assert args == [
        "--provider",
        "omnigent-openai",
        "--model",
        "gpt-5.6-sol",
    ]


@pytest.mark.parametrize(
    ("listing", "selection", "expected_provider"),
    [
        # A pre-upgrade selection named the single-family primary; the workspace
        # listing now serves the model from the Responses surface.
        (
            ([{"id": "system.ai.claude-opus-5"}], [{"id": "system.ai.gpt-5"}], [], []),
            "omnigent/system.ai.gpt-5",
            "omnigent-openai",
        ),
        # The picker offered the model on the Responses surface; discovery then
        # failed at launch and the single-family fallback owns it again.
        (None, "omnigent-openai/system.ai.gpt-5", "omnigent"),
    ],
    ids=["saved-primary-selection-after-discovery", "picker-selection-after-discovery-failure"],
)
def test_inline_databricks_gateway_selection_follows_the_model_across_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    listing: tuple[list, list, list, list] | None,
    selection: str,
    expected_provider: str,
) -> None:
    """A saved selection launches whichever provider serves its model now."""

    def _fetch(host: str, token: str):
        if listing is None:
            raise RuntimeError("workspace listing unavailable")
        return listing

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _fetch)
    config = _databricks_openai_gateway_config()

    provider = creds.resolve_pi_native_provider(model=selection, config_loader=lambda: config)
    assert provider is not None
    _, args, _ = creds.pi_native_provider_launch(
        tmp_path / "pi-agent", provider, selection=selection
    )

    assert args[:4] == ["--provider", expected_provider, "--model", "system.ai.gpt-5"]


def test_inline_databricks_gateway_default_preserves_requested_thinking(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A GPT default retains its effort after routing to a secondary provider."""
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [],
        ),
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_openai_gateway_config)
    assert provider is not None
    _, args, effort_warning = creds.pi_native_provider_launch(
        tmp_path / "pi-agent", provider, reasoning_effort="high"
    )

    assert args == [
        "--provider",
        "omnigent-openai",
        "--model",
        "system.ai.gpt-5",
        "--thinking",
        "high",
    ]
    assert effort_warning is None


def test_provider_launch_rejects_unavailable_qualified_selection(tmp_path: Path) -> None:
    """A stale picker value must not silently launch the provider default."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )
    agent_dir = tmp_path / "pi-agent"

    with pytest.raises(ValueError, match="not available"):
        creds.pi_native_provider_launch(
            agent_dir,
            provider,
            selection="omnigent-openai/gpt-missing",
        )

    assert not agent_dir.exists()


def test_key_provider_model_options_list_the_live_anthropic_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key/gateway provider's picker rows come from its live model listing.

    The pre-launch picker renders the resolved provider's ``models.json``;
    for key/gateway providers that config carried only the configured
    default (one row), so the picker offered exactly one model while the
    endpoint serves several. The listing must be fetched live via the
    model-catalog fetchers — the same lane the Databricks paths use — with
    the configured default still present (it launches offline).
    """
    config = {
        "providers": {
            "zai": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://gw.example.com/anthropic",
                    "api_key": "sk-test-literal",
                    "models": {"default": "glm-5.3"},
                },
            }
        }
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"id": "glm-5.3"}, {"id": "glm-5.3-flash"}, {"id": "glm-5.2"}]},
        )

    options = creds.pi_native_model_options(
        config_loader=lambda: config, transport=httpx.MockTransport(_handler)
    )

    assert {o["model"] for o in options} == {
        "omnigent/glm-5.3",
        "omnigent/glm-5.3-flash",
        "omnigent/glm-5.2",
    }


def test_key_provider_model_options_list_the_live_openai_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An openai-family key/gateway provider lists its /v1/models rows too."""
    config = {
        "providers": {
            "deepseek": {
                "kind": "key",
                "default": True,
                "openai": {
                    "base_url": "https://gw.example.com/v1",
                    "api_key": "sk-test-literal",
                    "wire_api": "chat",
                    "models": {"default": "deepseek-flash"},
                },
            }
        }
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"id": "deepseek-flash"}, {"id": "deepseek-v4-pro"}]},
        )

    options = creds.pi_native_model_options(
        config_loader=lambda: config, transport=httpx.MockTransport(_handler)
    )

    assert {o["model"] for o in options} == {
        "omnigent/deepseek-flash",
        "omnigent/deepseek-v4-pro",
    }


def test_key_provider_model_options_degrade_to_default_when_listing_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable listing endpoint degrades to the configured default.

    The launch picker must not hard-fail when the vendor's /models endpoint
    is offline or rejects the key: the configured default model still
    launches, exactly as it did before live listing existed.
    """

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    config = {
        "providers": {
            "zai": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://gw.example.com/anthropic",
                    "api_key": "sk-test-literal",
                    "models": {"default": "glm-5.3"},
                },
            }
        }
    }

    options = creds.pi_native_model_options(
        config_loader=lambda: config, transport=httpx.MockTransport(_handler)
    )

    assert {o["model"] for o in options} == {"omnigent/glm-5.3"}


def test_pi_native_model_options_lists_only_managed_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pre-launch choices come only from the provider built by ``omni setup``.

    The configured model is the one Pi opens without a selection, so its row
    alone is the default.
    """
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
        additional_providers={
            "omnigent-openai": {
                "baseUrl": "https://api.openai.com/v1",
                "api": "openai-responses",
                "apiKey": "sk-openai",
                "models": [{"id": "gpt-5.6-sol", "name": "GPT 5.6 Sol"}],
            }
        },
    )
    monkeypatch.setattr(creds, "resolve_pi_native_provider", lambda: provider)

    assert creds.pi_native_model_options() == [
        {
            "id": "omnigent-openai/gpt-5.6-sol",
            "model": "omnigent-openai/gpt-5.6-sol",
            "displayName": "GPT 5.6 Sol",
            "isDefault": False,
        },
        {
            "id": "omnigent/claude-sonnet-4-6",
            "model": "omnigent/claude-sonnet-4-6",
            "displayName": "claude-sonnet-4-6",
            "isDefault": True,
        },
    ]


def test_pi_native_model_options_default_row_is_the_no_selection_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exactly one row is the default: the model a launch without a selection opens.

    After enumeration the configured GPT default lives in the generated OpenAI
    provider, so the default row must follow it there instead of naming the
    primary provider, and it must agree with the launch's ``--provider``.
    """
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (
            [{"id": "system.ai.claude-opus-5"}],
            [{"id": "system.ai.gpt-5"}],
            [],
            [],
        ),
    )
    config = _databricks_openai_gateway_config()

    options = creds.pi_native_model_options(config_loader=lambda: config)
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    _, args, _ = creds.pi_native_provider_launch(tmp_path / "pi-agent", provider)

    assert [o["id"] for o in options if o["isDefault"]] == ["omnigent-openai/system.ai.gpt-5"]
    assert args[:4] == ["--provider", "omnigent-openai", "--model", "system.ai.gpt-5"]


def test_picker_leaves_output_cap_probes_to_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clients poll the picker, so only a launch may send the cap probes the gateway rejects."""
    from omnigent.models import model_catalog
    from omnigent.models.model_metadata import ModelMetadata

    model_id = "system.ai.kimi-k3"
    limits = ModelMetadata(context_window=1048576, max_output_tokens=1048576)
    monkeypatch.setattr(
        model_catalog,
        "catalog_model_entries",
        lambda provider: (model_catalog.ModelEntry(id=model_id, family=None, metadata=limits),),
    )
    probed: list[str] = []

    def _workspace(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model-services"):
            service = {
                "name": f"model-services/{model_id}",
                "supported_api_types": ["mlflow/v1/chat/completions"],
            }
            return httpx.Response(200, json={"model_services": [service]})
        probed.append(json.loads(request.content)["model"])
        return httpx.Response(400, text="max_tokens (100000000) cannot exceed 65536.")

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **_: real_client(transport=httpx.MockTransport(_workspace))
    )
    config = _databricks_openai_gateway_config()

    options = creds.pi_native_model_options(config_loader=lambda: config)
    assert any(str(option["id"]).endswith(model_id) for option in options)
    assert probed == []

    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    assert probed == [model_id]
    served = [
        model
        for payload in provider.additional_providers.values()
        for model in payload["models"]
        if model["id"] == model_id
    ]
    assert [model["maxTokens"] for model in served] == [65536]


def test_openai_chat_wire_api_resolves_to_completions(monkeypatch: pytest.MonkeyPatch) -> None:
    """An OpenAI family with wire_api: chat → openai-completions API.

    This tests the fix for the DeepInfra bug where pi-native was ignoring
    the wire_api setting and always using openai-responses. Providers like
    DeepInfra implement Chat Completions (/v1/openai/chat/completions) but
    not the Responses API (/v1/openai/responses returns 404).
    """
    # Set a fake API key in the environment for testing
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-deepinfra-key")

    config = {
        "providers": {
            "deepinfra": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://api.deepinfra.com/v1/openai",
                    "api_key": "$OPENAI_API_KEY",
                    "wire_api": "chat",
                    "models": {"default": "zai-org/GLM-4.7"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    # wire_api: chat should resolve to openai-completions, not openai-responses
    assert provider.api == "openai-completions", (
        f"Expected openai-completions but got {provider.api} "
        f"(wire_api:chat should use chat completions API, not responses)"
    )
    assert provider.base_url == "https://api.deepinfra.com/v1/openai"
    assert provider.model == "zai-org/GLM-4.7"
    assert provider.api_key == "sk-test-deepinfra-key"  # Resolved from environment
    assert provider.auth_header is False


def test_openai_responses_wire_api_default() -> None:
    """An OpenAI family without wire_api (or wire_api: responses) → openai-responses API.

    When wire_api is not set or set to "responses", the default behavior
    should be to use the OpenAI Responses API.
    """
    config = {
        "providers": {
            "openai-gateway": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test",
                    "models": {"default": "gpt-4o"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    # Default (no wire_api) should use openai-responses
    assert provider.api == "openai-responses"
    assert provider.base_url == "https://api.openai.com/v1"
    assert provider.model == "gpt-4o"


def test_openai_responses_wire_api_explicit() -> None:
    """An OpenAI family with wire_api: responses → openai-responses API.

    When wire_api is explicitly set to "responses", it should use the
    OpenAI Responses API.
    """
    config = {
        "providers": {
            "openai-gateway": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "responses",
                    "models": {"default": "gpt-4o"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    # Explicit wire_api: responses should use openai-responses
    assert provider.api == "openai-responses"
    assert provider.base_url == "https://api.openai.com/v1"
    assert provider.model == "gpt-4o"


def _cli_config_databricks_config() -> dict[str, object]:
    """A config whose default is a cli-config Databricks gateway (openai surface)."""
    return {
        "providers": {
            "codex-databricks": {
                "kind": "cli-config",
                "default": True,
                "cli": "codex",
                "model_provider": "Databricks",
                "display_name": "Databricks Unity Gateway",
            },
        }
    }


def _write_codex_config(home: Path, body: str) -> None:
    """Write a ``~/.codex/config.toml`` under *home* (the resolver reads $HOME)."""
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text(body, encoding="utf-8")


_DATABRICKS_CODEX_CONFIG = """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Databricks Unity Gateway"
base_url = "https://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1"
wire_api = "responses"

[model_providers.Databricks.auth]
command = "jq"
args = ["-r", ".access_token", "/Users/me/.databricks/model-serving-token.json"]
timeout_ms = 5000
"""


def test_cli_config_databricks_resolves_to_anthropic_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config Databricks default → Pi anthropic-messages gateway provider.

    The bug this fixes: previously the resolver returned ``None`` for
    ``cli-config``, silently dropping Pi to its own login. Now it reads the
    transport (base_url + auth command) from the pinned ``[model_providers.X]``
    table in ``~/.codex/config.toml``, rewrites the Codex base URL to the
    gateway's Anthropic surface, and emits a ``!command`` apiKey.
    """
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None
    assert provider.api == "anthropic-messages"
    # /codex/v1 rewritten to the /anthropic surface Pi speaks natively.
    assert (
        provider.base_url == "https://4242424242424242.ai-gateway.cloud.databricks.com/anthropic"
    )
    assert provider.model == "catalog-databricks-claude-default"
    assert provider.auth_header is True
    # apiKey is a "!command" rebuilt from the table's [X.auth] command + args
    # so Pi refreshes the gateway token per request.
    assert provider.api_key == (
        "!jq -r .access_token /Users/me/.databricks/model-serving-token.json"
    )


def test_cli_config_databricks_respects_model_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A session model override wins over the cli-config Databricks default."""
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(
        model="databricks-claude-opus-4-8",
        config_loader=_cli_config_databricks_config,
    )
    assert provider is not None
    assert provider.model == "databricks-claude-opus-4-8"
    assert (
        provider.base_url == "https://4242424242424242.ai-gateway.cloud.databricks.com/anthropic"
    )


def test_cli_config_preserves_auth_refresh_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG + "refresh_interval_ms = 900000\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(creds, "_run_auth_command", lambda _: None)
    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)
    assert provider is not None
    assert provider.auth_refresh_interval_ms == 900_000
    assert provider.auth_timeout_ms == 5_000
    agent_dir = tmp_path / "managed-pi"
    creds.write_pi_models_config(agent_dir, provider)
    configs = list((agent_dir / auth_command.AUTH_DIR_NAME).glob("auth-*.json"))
    assert configs
    for path in configs:
        configured = json.loads(path.read_text())
        assert configured["refreshIntervalMs"] == 900_000
        assert configured["refreshTimeoutMs"] == 5_000


def test_cli_config_missing_codex_table_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config entry whose codex table is absent → None (graceful fallback)."""
    # config.toml exists but defines no [model_providers.Databricks] table.
    _write_codex_config(tmp_path, 'model_provider = "Databricks"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    assert creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config) is None


def test_cli_config_non_databricks_gateway_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config provider that is NOT a Databricks gateway → None.

    Gateway detection is by base_url shape (``*.ai-gateway.*databricks*``), so a
    generic custom provider pointing elsewhere falls back to Pi's own login
    rather than being mistranslated as the Databricks Anthropic surface.
    """
    _write_codex_config(
        tmp_path,
        """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Some Other Proxy"
base_url = "https://proxy.example.com/v1"

[model_providers.Databricks.auth]
command = "printf"
args = ["%s", "sk-static"]
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    assert creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config) is None


def test_cli_config_databricks_warns_on_unresolvable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unresolvable cli-config Databricks logs a clear reason (not silent)."""
    _write_codex_config(tmp_path, 'model_provider = "Databricks"\n')
    monkeypatch.setenv("HOME", str(tmp_path))
    import logging

    with caplog.at_level(logging.INFO, logger="omnigent.harnesses.pi_native.credentials"):
        assert (
            creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config) is None
        )
    assert any("codex-databricks" in rec.getMessage() for rec in caplog.records)


def _codex_config_with_base_url(base_url: str) -> str:
    """A codex config.toml whose Databricks table points at *base_url*."""
    return f"""
model_provider = "Databricks"

[model_providers.Databricks]
name = "Databricks Unity Gateway"
base_url = "{base_url}"
wire_api = "responses"

[model_providers.Databricks.auth]
command = "jq"
args = ["-r", ".access_token", "/Users/me/.databricks/model-serving-token.json"]
timeout_ms = 5000
"""


# Look-alike base URLs from the security finding: each embeds the "databricks"
# and "ai-gateway" substrings somewhere in scheme+host+path, defeating the old
# substring scan, but NONE is a real Databricks Unity Gateway host. Routing any of
# them would leak the workspace bearer token to an attacker-controlled host.
_LOOKALIKE_GATEWAY_URLS = [
    # "ai-gateway" + "databricks" labels, but the real host is evil.test.
    "https://databricks-ai-gateway.evil.test/codex/v1",
    # Trusted suffix appears mid-host; the actual parent domain is .evil.test.
    "https://x.ai-gateway.cloud.databricks.com.evil.test/codex/v1",
    # Both substrings live in the path, not the host.
    "https://evil.test/databricks/ai-gateway/v1",
    # Right host shape but plaintext http (token must never go over http).
    "http://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1",
]


@pytest.mark.parametrize("gateway_url", _LOOKALIKE_GATEWAY_URLS)
def test_cli_config_lookalike_gateway_returns_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, gateway_url: str
) -> None:
    """A look-alike (non-Databricks) gateway URL → None, never forwards the token.

    The old detector matched the "databricks" and "ai-gateway" substrings
    anywhere in the full base_url, so these look-alikes all passed and the code
    would emit the workspace bearer token as the apiKey for an attacker host.
    The hardened detector parses the URL and validates the *hostname* against a
    trusted Databricks domain suffix allowlist, so each falls back to Pi login.
    """
    _write_codex_config(tmp_path, _codex_config_with_base_url(gateway_url))
    monkeypatch.setenv("HOME", str(tmp_path))
    assert creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config) is None


def test_real_gateway_still_resolves_after_hardening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The proven real gateway URL still resolves end-to-end after hardening.

    Guards against over-tightening: the canonical
    ``<workspace>.ai-gateway.cloud.databricks.com`` host must still translate to
    the Anthropic surface with the ``!command`` apiKey.
    """
    _write_codex_config(
        tmp_path,
        _codex_config_with_base_url(
            "https://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1"
        ),
    )
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None
    assert (
        provider.base_url == "https://4242424242424242.ai-gateway.cloud.databricks.com/anthropic"
    )
    assert provider.api == "anthropic-messages"
    assert provider.api_key == (
        "!jq -r .access_token /Users/me/.databricks/model-serving-token.json"
    )


# ── Cross-surface selection: a cli-config Databricks gateway must be reachable
#    and selectable for pi (the bug: the old pi filter excluded all cli-config) ──


def _cli_config_databricks_pinned_pi() -> dict[str, object]:
    """A config where the cli-config Databricks gateway is pinned ``default: [openai, pi]``.

    Alongside an anthropic key that defaults only the anthropic surface, the
    Databricks gateway explicitly claims the pi scope — which the parser now
    accepts for a Databricks cli-config gateway. ``resolve_pi_native_provider``
    must select the gateway (its explicit pi default wins the shared
    selection), NOT api.anthropic.com.
    """
    return {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": "anthropic",
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test-literal",
                },
            },
            "codex-databricks": {
                "kind": "cli-config",
                "default": ["openai", "pi"],
                "cli": "codex",
                "model_provider": "Databricks",
                "display_name": "Databricks Unity Gateway",
            },
        }
    }


def test_explicit_pi_pin_selects_cli_config_databricks_over_anthropic_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit ``default: pi`` on a cli-config Databricks gateway wins for pi.

    Even with an anthropic key present (its own anthropic-surface default), the
    Databricks gateway pinned to the pi scope must be the pi selection — proving
    the parser accepts ``default: [openai, pi]`` for a Databricks cli-config AND
    the shared selection routes pi to it (base_url is the gateway's /anthropic
    surface, NOT api.anthropic.com).
    """
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_pinned_pi)

    assert provider is not None
    assert (
        provider.base_url == "https://4242424242424242.ai-gateway.cloud.databricks.com/anthropic"
    )
    assert provider.api == "anthropic-messages"
    assert provider.auth_header is True
    assert provider.api_key == (
        "!jq -r .access_token /Users/me/.databricks/model-serving-token.json"
    )
    # NOT the anthropic key endpoint.
    assert provider.base_url != "https://api.anthropic.com"


def test_cli_config_databricks_as_sole_default_selected_for_pi(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config Databricks gateway as the only openai default is selected for pi.

    No explicit pi default and no anthropic default: the shared pi fallback
    reaches the openai default, and because it is a pi-consumable Databricks
    gateway, selection no longer skips it (the bug: the old filter excluded all
    cli-config from pi). Pi routes to the gateway's /anthropic surface.
    """
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None
    assert (
        provider.base_url == "https://4242424242424242.ai-gateway.cloud.databricks.com/anthropic"
    )


def test_non_databricks_cli_config_not_selected_for_pi_via_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A NON-Databricks cli-config openai default is NOT selected for pi (falls back).

    A generic (non-Databricks) cli-config provider cannot serve pi, so the pi
    fallback must skip it rather than select it (selecting it would just drop to
    Pi's own login). With no other pi-consumable default, resolution returns
    None.
    """
    _write_codex_config(
        tmp_path,
        """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Some Other Proxy"
base_url = "https://proxy.example.com/v1"

[model_providers.Databricks.auth]
command = "printf"
args = ["%s", "sk-static"]
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    # codex-databricks here points at a non-Databricks proxy → not pi-consumable.
    assert creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config) is None


@pytest.mark.parametrize(
    "gateway_url",
    [
        # Canonical AWS gateway.
        "https://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1",
        # Staging variant (still ends in .cloud.databricks.com).
        "https://wkspc.ai-gateway.staging.cloud.databricks.com/codex/v1",
        # Azure / GCP parent domains carrying the ai-gateway label.
        "https://wkspc.ai-gateway.azuredatabricks.net/codex/v1",
        "https://wkspc.ai-gateway.gcp.databricks.com/codex/v1",
    ],
)
def test_is_databricks_ai_gateway_url_accepts_real_hosts(gateway_url: str) -> None:
    """The hardened detector accepts genuine Databricks Unity Gateway hosts."""
    assert creds._is_databricks_ai_gateway_url(gateway_url) is True


@pytest.mark.parametrize(
    "gateway_url",
    [
        *_LOOKALIKE_GATEWAY_URLS,
        # ai-gateway label, databricks substring, but non-databricks suffix.
        "https://ai-gateway.databricks.evil.test/codex/v1",
        # Trusted suffix but no ai-gateway label (a non-gateway Databricks host).
        "https://wkspc.cloud.databricks.com/codex/v1",
        # ai-gateway only as a substring of a label, not a full label.
        "https://my-ai-gateway-proxy.cloud.databricks.com/codex/v1",
        # Garbage / no hostname.
        "not-a-url",
        "",
    ],
)
def test_is_databricks_ai_gateway_url_rejects_lookalikes(gateway_url: str) -> None:
    """The hardened detector rejects look-alike and malformed URLs."""
    assert creds._is_databricks_ai_gateway_url(gateway_url) is False


_WORKSPACE_HOST = "host = https://workspace.example.test\n"


@pytest.mark.parametrize(
    ("profile", "config_profile_env", "databricks_config", "expected"),
    [
        pytest.param("prod", None, None, "https://workspace.example.test", id="unrecorded"),
        pytest.param(
            "prod",
            None,
            f"[prod]\n{_WORKSPACE_HOST}workspace_id = 123\n",
            "https://workspace.example.test",
            id="recorded-match",
        ),
        pytest.param(
            "prod",
            None,
            f"[prod]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="recorded-mismatch",
        ),
        pytest.param(
            None,
            None,
            f"[DEFAULT]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="default-profile-mismatch",
        ),
        pytest.param(
            None,
            None,
            f"[DEFAULT]\n{_WORKSPACE_HOST}[other]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="unselected-profile-on-same-host-mismatch",
        ),
        pytest.param(
            "prod",
            None,
            f"[prod]\n{_WORKSPACE_HOST}workspace_id = 123\n"
            f"[other]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="profiles-on-same-host-disagree",
        ),
        pytest.param(
            None,
            None,
            "[__settings__]\ndefault_profile = prod\n"
            f"[prod]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="settings-default-profile-mismatch",
        ),
        pytest.param(
            None,
            "env",
            f"[DEFAULT]\n{_WORKSPACE_HOST}workspace_id = 123\n"
            f"[env]\n{_WORKSPACE_HOST}workspace_id = 999\n",
            None,
            id="env-profile-mismatch",
        ),
        pytest.param(
            None,
            None,
            "[DEFAULT]\nhost = https://other.example.test\nworkspace_id = 999\n",
            "https://workspace.example.test",
            id="default-profile-for-another-host-ignored",
        ),
        pytest.param(
            "prod",
            None,
            "[DEFAULT]\nhost = https://other.example.test\nworkspace_id = 999\n"
            f"[prod]\n{_WORKSPACE_HOST}",
            "https://workspace.example.test",
            id="named-profile-does-not-inherit-default-id",
        ),
        pytest.param(
            "prod",
            None,
            f"[prod]\n{_WORKSPACE_HOST}workspace_id = 12%3\n",
            None,
            id="malformed-recorded-id",
        ),
    ],
)
def test_workspace_url_for_dedicated_gateway_uses_matching_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    profile: str | None,
    config_profile_env: str | None,
    databricks_config: str | None,
    expected: str | None,
) -> None:
    """A dedicated gateway's workspace is unused if a profile on it records another workspace."""
    from omnigent.runtime.credentials import databricks as db_creds_mod

    _use_databricks_config_file(monkeypatch, tmp_path / "databrickscfg", databricks_config)
    if config_profile_env:
        monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", config_profile_env)

    def resolve(requested_profile: str | None) -> db_creds_mod.WorkspaceCreds:
        assert requested_profile == profile
        return db_creds_mod.WorkspaceCreds(
            host="https://workspace.example.test",
            token="unused",
        )

    monkeypatch.setattr(creds, "resolve_databricks_workspace", resolve)

    assert (
        creds._databricks_workspace_url_for_gateway(
            "https://123.ai-gateway.example.test/anthropic",
            profile=profile,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("gateway_url", "resolved_host", "expected"),
    [
        pytest.param(
            "https://123.ai-gateway.example.test/anthropic",
            "https://attacker.example",
            None,
            id="non-databricks-host",
        ),
        pytest.param(
            "https://123.ai-gateway.example.test/anthropic",
            "http://workspace.example.test",
            None,
            id="plain-http",
        ),
        pytest.param(
            "https://wkspc.ai-gateway.example.test/anthropic",
            "https://workspace.example.test",
            "https://workspace.example.test",
            id="non-numeric-gateway-label-skips-id-check",
        ),
    ],
)
def test_workspace_url_for_dedicated_gateway_checks_resolved_host(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gateway_url: str,
    resolved_host: str,
    expected: str | None,
) -> None:
    """The gateway token is only sent to an https workspace on a Databricks domain."""
    from omnigent.runtime.credentials import databricks as db_creds_mod

    _use_databricks_config_file(
        monkeypatch,
        tmp_path / "databrickscfg",
        f"[DEFAULT]\n{_WORKSPACE_HOST}workspace_id = 123\n",
    )
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda _profile: db_creds_mod.WorkspaceCreds(host=resolved_host, token="unused"),
    )

    assert creds._databricks_workspace_url_for_gateway(gateway_url) == expected


def test_workspace_url_for_generic_provider_is_none() -> None:
    """Generic compatible providers are not probed through Databricks APIs."""
    assert creds._databricks_workspace_url_for_gateway("https://api.anthropic.com/v1") is None


def test_anthropic_family_ignores_wire_api() -> None:
    """The Anthropic family always uses anthropic-messages, ignoring wire_api.

    The wire_api setting is only meaningful for the OpenAI family.
    """
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test",
                    "wire_api": "chat",  # Should be ignored for Anthropic
                    "models": {"default": "claude-4"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    # Anthropic should always use anthropic-messages, not affected by wire_api
    assert provider.api == "anthropic-messages"
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.model == "claude-4"
    assert provider.api_key == "sk-test"


def test_model_override_beats_databricks_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """A session model override wins over the Databricks gateway default.

    This is the spec-driven model-override path: the runner reads the agent
    spec's ``executor.model`` and threads it into ``resolve_pi_native_provider``,
    so the rendered ``models.json`` selects the requested model rather than the
    ``databricks-claude-sonnet-4-6`` default.
    """
    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda command: None)

    provider = creds.resolve_pi_native_provider(
        model="databricks-claude-opus-4-7", config_loader=_databricks_config
    )

    assert provider is not None
    assert provider.model == "databricks-claude-opus-4-7"
    # The override flows into the rendered models.json. When the live model
    # fetch fails (no real credentials in tests), only the selected model is
    # shown — no stale hardcoded list.
    cfg = provider.to_models_config()
    model_ids = [m["id"] for m in cfg["providers"]["omnigent"]["models"]]
    assert "databricks-claude-opus-4-7" in model_ids


def test_model_override_beats_inline_family_default() -> None:
    """A session model override wins over an inline family's default model."""
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test",
                    "models": {"default": "claude-sonnet-4-6"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="claude-opus-4-7", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.model == "claude-opus-4-7"
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "claude-opus-4-7"
    # The entry now carries full metadata (input, reasoning) rather than a bare id.
    assert entry.get("reasoning") is True


def test_databricks_prefixed_override_normalized_for_inline_anthropic() -> None:
    """A ``databricks-`` override against an inline Anthropic key provider strips.

    The spec's ``executor.model`` may be a Databricks-gateway id
    (``databricks-claude-opus-4-7``). That prefix only routes through the
    Databricks Unity Gateway; an inline vendor-direct provider (here a
    key-kind ``api.anthropic.com``) cannot route it. The resolver must
    mechanically strip the prefix so the rendered ``models.json`` selects the
    bare ``claude-opus-4-7`` id the endpoint understands.
    """
    config = {
        "providers": {
            "anthropic": {
                "kind": "key",
                "default": True,
                "anthropic": {
                    "base_url": "https://api.anthropic.com",
                    "api_key": "sk-test",
                    "models": {"default": "claude-sonnet-4-6"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="databricks-claude-opus-4-7", config_loader=lambda: config
    )
    assert provider is not None
    # The gateway prefix is stripped for the vendor-direct Anthropic endpoint.
    assert provider.model == "claude-opus-4-7"
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "claude-opus-4-7"
    assert entry.get("reasoning") is True


def test_databricks_prefixed_override_normalized_for_inline_openai() -> None:
    """A ``databricks-`` override against an inline OpenAI provider strips too.

    Same contract as the Anthropic case for the OpenAI family: a
    ``databricks-gpt-*`` id is a gateway spelling the vendor-direct OpenAI
    endpoint cannot route, so the prefix is stripped to the bare ``gpt-*`` id.
    Vendor-direct means key-kind; a gateway-kind provider passes the id
    through verbatim (it may front the very gateway that serves it).
    """
    config = {
        "providers": {
            "openai-direct": {
                "kind": "key",
                "default": True,
                "openai": {
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test",
                    "models": {"default": "gpt-4o"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="databricks-gpt-5-4", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "openai-responses"
    # The gateway prefix is stripped for the vendor-direct OpenAI endpoint.
    assert provider.model == "gpt-5-4"
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "gpt-5-4"
    # The entry now carries input metadata rather than a bare id-only dict.


def test_inline_family_passes_non_mechanical_override_through() -> None:
    """A non-mechanical override (slash-shaped) passes through unchanged.

    ``normalize_model_for_provider`` only strips mechanical
    ``databricks-claude-*``/``databricks-gpt-*`` ids; a custom inline-gateway
    id like ``zai-org/GLM-4.7`` has no gateway counterpart and must survive
    verbatim so the inline endpoint can route it.
    """
    config = {
        "providers": {
            "deepinfra": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://api.deepinfra.com/v1/openai",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {"default": "zai-org/GLM-4.7"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="zai-org/GLM-4.7", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.model == "zai-org/GLM-4.7"
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "zai-org/GLM-4.7"
    # The entry now carries input metadata rather than a bare id-only dict.


def test_inline_family_configured_gateway_default_survives_verbatim() -> None:
    """A configured ``databricks-`` family default is not rewritten.

    A protocol-translating proxy (a LiteLLM / AI-Gateway-shaped ``/anthropic``
    passthrough) is addressed by serving-endpoint name, so stripping the prefix
    the user configured yields an id the endpoint answers ``ENDPOINT_NOT_FOUND``
    for. Only a session override is normalized for a vendor-direct endpoint.
    """
    config = {
        "providers": {
            "translating-proxy": {
                "kind": "gateway",
                "default": ["pi"],
                "anthropic": {
                    "base_url": "http://127.0.0.1:8399/ai-gateway/anthropic",
                    "api_key": "local",
                    "models": {"default": "databricks-claude-opus-4-8"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.model == "databricks-claude-opus-4-8"
    cfg = provider.to_models_config()
    assert cfg["providers"]["omnigent"]["models"][0]["id"] == "databricks-claude-opus-4-8"


# ── Cross-family routing: a known-family model served over the other family's
#    wire must carry a routing warning; own-family and "other"-token routing
#    stays silent. ──────────────────────────────────────────────────────────


def _openai_only_gateway(default_model: str = "claude-fable-5-1") -> dict[str, object]:
    """A ``kind: gateway`` provider exposing only an openai (chat) family."""
    return {
        "providers": {
            "corp-gateway": {
                "kind": "gateway",
                "default": ["pi"],
                "openai": {
                    "base_url": "https://gw.invalid/openai",
                    "api_key": "test-gateway-key",
                    "wire_api": "chat",
                    "models": {"default": default_model},
                },
            }
        }
    }


def test_claude_override_on_openai_only_gateway_carries_routing_warning() -> None:
    """A Claude override falling through to an openai family warns.

    The fallthrough still resolves (a protocol-translating proxy may serve
    it), but a raw passthrough gateway 404s every turn, so the resolution
    must not be silent.
    """
    provider = creds.resolve_pi_native_provider(
        model="claude-fable-5-1", config_loader=lambda: _openai_only_gateway()
    )
    assert provider is not None
    assert provider.api == "openai-completions"
    assert provider.credential_warning is not None
    assert "claude-fable-5-1" in provider.credential_warning
    assert "anthropic" in provider.credential_warning


def test_claude_family_default_on_openai_only_gateway_carries_routing_warning() -> None:
    """The configured family default is warned about too, not just overrides.

    The reported journey configures ``openai.models.default`` as a Claude id
    and launches with no override; the misroute must still be flagged.
    """
    provider = creds.resolve_pi_native_provider(config_loader=lambda: _openai_only_gateway())
    assert provider is not None
    assert provider.api == "openai-completions"
    assert provider.credential_warning is not None
    assert "claude-fable-5-1" in provider.credential_warning


def test_gpt_on_anthropic_only_gateway_carries_routing_warning() -> None:
    """The inverse direction warns too: a GPT id over an Anthropic wire."""
    config = {
        "providers": {
            "proxy": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://litellm.internal.example.com/anthropic",
                    "api_key": "sk-a",
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(model="gpt-5-5", config_loader=lambda: config)
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.credential_warning is not None
    assert "gpt-5-5" in provider.credential_warning


def test_own_family_routing_has_no_warning() -> None:
    """A Claude model served by an anthropic family resolves silently."""
    config = {
        "providers": {
            "corp-gateway": {
                "kind": "gateway",
                "default": ["pi"],
                "anthropic": {
                    "base_url": "https://gw.invalid/anthropic",
                    "api_key": "test-gateway-key",
                    "models": {"default": "claude-fable-5-1"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="claude-fable-5-1", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.credential_warning is None


def test_other_token_fallthrough_stays_silent() -> None:
    """An id with no known family keeps the silent LiteLLM-passthrough intent."""
    config = {
        "providers": {
            "proxy": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://litellm.internal.example.com/anthropic",
                    "api_key": "sk-a",
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="gemini-3-5-flash", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.credential_warning is None


# ── Provider-qualified overrides: a ``provider/`` prefix naming a configured
#    omnigent provider selects that provider's model; any other slash id is
#    the endpoint's own model naming and stays verbatim. ────────────────────


def _rpw_fable_anthropic_gateway() -> dict[str, object]:
    """A ``kind: gateway`` pi default whose anthropic family serves Claude."""
    return {
        "providers": {
            "rpw-fable": {
                "kind": "gateway",
                "default": ["pi"],
                "anthropic": {
                    "base_url": "https://gw.invalid/anthropic",
                    "api_key": "test-gateway-key",
                    "models": {"default": "databricks-claude-fable-5-1"},
                },
            }
        }
    }


def test_provider_qualified_override_split_to_configured_provider() -> None:
    """An override qualified by the configured provider's name is split.

    The web model picker emits ``<provider>/<model>`` values qualified by the
    omnigent provider name; registering that verbatim renders a slash id no
    endpoint serves. Splitting is silent: the named provider is exactly the
    one serving the session.
    """
    provider = creds.resolve_pi_native_provider(
        model="rpw-fable/databricks-claude-fable-5-1",
        config_loader=_rpw_fable_anthropic_gateway,
    )
    assert provider is not None
    # Prefix split; the gateway-kind provider keeps the id verbatim.
    assert provider.model == "databricks-claude-fable-5-1"
    assert provider.credential_warning is None
    assert provider.model_notice is None
    cfg = provider.to_models_config()
    ids = [m["id"] for prov in cfg["providers"].values() for m in prov["models"]]
    assert not [mid for mid in ids if "/" in mid]


@pytest.mark.parametrize("pi_login_serves_reference", [False, True])
def test_override_qualified_by_other_configured_provider_notifies(
    pi_login_serves_reference: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A configured provider prefix takes precedence and leaves a model notice.

    The session is served by the pi-default provider, so a model picked from
    another configured provider is requested from the default instead — say
    so rather than silently reinterpreting the value. The configured prefix
    keeps precedence even when Pi's own login serves the same reference.
    """
    if pi_login_serves_reference:
        seed_pi_own_login_catalog(tmp_path, "other-gw", ["databricks-claude-fable-5-1"])
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path))
    config = _rpw_fable_anthropic_gateway()
    config["providers"]["other-gw"] = {
        "kind": "gateway",
        "anthropic": {
            "base_url": "https://other.invalid/anthropic",
            "api_key": "test-key",
            "models": {"default": "databricks-claude-fable-5-1"},
        },
    }
    provider = creds.resolve_pi_native_provider(
        model="other-gw/databricks-claude-fable-5-1", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.model == "databricks-claude-fable-5-1"
    assert provider.credential_warning is None
    assert provider.model_notice is not None
    assert "other-gw" in provider.model_notice
    assert "rpw-fable" in provider.model_notice


@pytest.mark.parametrize(
    "model_id",
    ["zai-org/GLM-4.7", "openai/gpt-4o", "moonshotai/kimi-k2.6"],
)
def test_vendor_namespaced_model_id_is_not_split(model_id: str) -> None:
    """A slash id whose prefix is no configured provider survives untouched.

    OpenRouter/LiteLLM-style endpoints route by vendor-namespaced ids
    (``openai/gpt-4o``, ``moonshotai/kimi-k2.6``, ``zai-org/GLM-4.7``); the
    prefix is the endpoint's model namespace, not a provider reference — no
    strip, no warning.
    """
    config = {
        "providers": {
            "deepinfra": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "https://api.deepinfra.com/v1/openai",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {"default": model_id},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(model=model_id, config_loader=lambda: config)
    assert provider is not None
    assert provider.model == model_id
    assert provider.credential_warning is None


def test_vendor_namespaced_claude_id_is_not_split() -> None:
    """``anthropic/claude-…`` on an anthropic family passes through verbatim."""
    config = {
        "providers": {
            "openrouter": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://openrouter.invalid/anthropic",
                    "api_key": "sk-test",
                    "models": {"default": "anthropic/claude-opus-4-8"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="anthropic/claude-opus-4-8", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.model == "anthropic/claude-opus-4-8"
    assert provider.credential_warning is None


# ── Gateway/local kinds pass overrides through verbatim; only vendor-direct
#    (key-kind) endpoints strip the mechanical ``databricks-`` prefix. ───────


def test_gateway_override_keeps_databricks_prefix_for_anthropic_family() -> None:
    """A ``databricks-`` override on a gateway-kind provider is sent verbatim.

    A gateway fronting the Databricks Unity Gateway is addressed by the prefixed
    endpoint name; stripping yields an id the endpoint answers 404 for. The
    family-default path already passed it through — the override path must
    agree.
    """
    config = {
        "providers": {
            "corp-gateway": {
                "kind": "gateway",
                "default": ["pi"],
                "anthropic": {
                    "base_url": "https://gw.invalid/anthropic",
                    "api_key": "test-gateway-key",
                    "models": {"default": "databricks-claude-fable-5-1"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="databricks-claude-fable-5-1", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.model == "databricks-claude-fable-5-1"
    assert provider.credential_warning is None
    cfg = provider.to_models_config()
    assert "databricks-claude-fable-5-1" in [
        m["id"] for m in cfg["providers"]["omnigent"]["models"]
    ]


def test_local_kind_override_passes_through_verbatim() -> None:
    """A local-kind provider serves its own inventory; overrides pass through."""
    config = {
        "providers": {
            "vllm": {
                "kind": "local",
                "default": True,
                "openai": {
                    "base_url": "http://127.0.0.1:8000/v1",
                    "api_key": "local",
                    "wire_api": "chat",
                    "models": {"default": "databricks-gpt-5-4"},
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(
        model="databricks-gpt-5-4", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.model == "databricks-gpt-5-4"


def _local_ollama_config(kind: str = "local") -> dict[str, object]:
    return {
        "providers": {
            "ollama": {
                "kind": kind,
                "default": True,
                "openai": {
                    "base_url": "http://ollama.example.test:11434/v1",
                    "api_key": "local",
                    "models": {"default": "thinker:27b", "toggle": "switcher:31b"},
                },
            }
        }
    }


def test_local_provider_marks_models_its_endpoint_says_reason(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A local endpoint's model details reach Pi for the launch model and its tiers."""
    isolate_provider_resolution(monkeypatch, tmp_path)
    from omnigent.models.model_metadata import (
        ModelCapability,
        ModelMetadata,
        ModelReasoningMetadata,
        ModelReasoningMode,
    )

    reasoning = frozenset({ModelCapability.REASONING})
    asked: list[tuple[str | None, list[str]]] = []

    def _fake_probe(provider, model_ids, **_kwargs):
        asked.append((provider.base_url, list(model_ids)))
        return {
            "thinker:27b": ModelMetadata(
                supported_capabilities=reasoning,
                reasoning=ModelReasoningMetadata(efforts=frozenset({"none", "low", "medium"})),
            ),
            "switcher:31b": ModelMetadata(
                supported_capabilities=reasoning,
                reasoning=ModelReasoningMetadata(
                    modes=frozenset({ModelReasoningMode.TOGGLE}), efforts=frozenset({"none"})
                ),
            ),
        }

    monkeypatch.setattr(creds.model_catalog, "fetch_ollama_model_metadata", _fake_probe)

    provider = creds.resolve_pi_native_provider(config_loader=_local_ollama_config)

    assert provider is not None
    assert asked == [("http://ollama.example.test:11434/v1", ["thinker:27b", "switcher:31b"])]
    models = {
        model["id"]: model
        for model in provider.to_models_config()["providers"]["omnigent"]["models"]
    }
    assert models["thinker:27b"]["reasoning"] is True
    assert models["thinker:27b"]["thinkingLevelMap"] == {
        "off": "none",
        "minimal": None,
        "high": None,
    }
    assert models["switcher:31b"]["thinkingLevelMap"] == {
        "off": "none",
        "minimal": None,
        "low": None,
        "high": None,
    }


def test_local_provider_keeps_catalog_metadata_when_endpoint_says_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    isolate_provider_resolution(monkeypatch, tmp_path)
    monkeypatch.setattr(
        creds.model_catalog, "fetch_ollama_model_metadata", lambda *_args, **_kwargs: {}
    )

    provider = creds.resolve_pi_native_provider(config_loader=_local_ollama_config)

    assert provider is not None
    for model in provider.to_models_config()["providers"]["omnigent"]["models"]:
        assert "reasoning" not in model
        assert "thinkingLevelMap" not in model


@pytest.mark.parametrize("kind", ["key", "gateway"])
def test_non_local_providers_are_never_probed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    isolate_provider_resolution(monkeypatch, tmp_path)

    def _unexpected_probe(*_args, **_kwargs):
        raise AssertionError("only local providers are probed")

    monkeypatch.setattr(creds.model_catalog, "fetch_ollama_model_metadata", _unexpected_probe)

    provider = creds.resolve_pi_native_provider(config_loader=lambda: _local_ollama_config(kind))

    assert provider is not None


def test_databricks_profile_registers_gpt_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Databricks profile exposes cataloged GPT models on their declared protocols."""
    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )
    # Mock credential resolution and live fetch — no real Databricks profile needed.
    from omnigent.runtime.credentials import databricks as db_creds_mod

    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: db_creds_mod.WorkspaceCreds(host="https://wkspc.example.com", token="tok"),
    )
    # gpt-5-5 needs the Responses API; gpt-5-4 uses Completions
    live_gpt_responses = [{"id": "databricks-gpt-5-5", "input": ["text", "image"]}]
    live_gpt_completions = [{"id": "databricks-gpt-5-4", "input": ["text", "image"]}]
    live_claude = [{"id": "databricks-claude-sonnet-4-6", "input": ["text", "image"]}]
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda *_: (live_claude, live_gpt_responses, live_gpt_completions, []),
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)
    assert provider is not None

    cfg = provider.to_models_config()
    openai_entry = cfg["providers"].get("omnigent-openai")
    assert openai_entry is not None, (
        "omnigent-openai (responses) provider missing from models.json"
    )
    assert openai_entry["baseUrl"] == "https://wkspc.example.com/ai-gateway/codex/v1"
    assert openai_entry["api"] == "openai-responses"
    assert "supportsReasoningEffort" not in openai_entry["compat"]
    assert any(m["id"] == "databricks-gpt-5-5" for m in openai_entry["models"])
    completions_entry = cfg["providers"].get("omnigent-completions")
    assert completions_entry is not None, "omnigent-completions provider missing from models.json"
    assert completions_entry["api"] == "openai-completions"
    assert "supportsReasoningEffort" not in completions_entry["compat"]
    assert any(m["id"] == "databricks-gpt-5-4" for m in completions_entry["models"])


def test_cli_config_databricks_registers_gpt_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config provider fetches the model list via the real workspace URL.

    The Unity Gateway hostname is NOT the workspace hostname (stripping
    ``ai-gateway.`` produces NXDOMAIN). The fix resolves workspace credentials
    from ~/.databrickscfg (DEFAULT profile) and calls /api/2.0/serving-endpoints
    against the real workspace, so GPT and other non-Claude models appear in
    Pi's /model output.
    """
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))
    _set_catalog_default(monkeypatch, "databricks-claude-fable-5")
    # Workspace URL comes from resolve_databricks_workspace (DEFAULT profile),
    # but the token for the API call comes from the auth_command — the SDK's
    # minted token may not have serving-endpoints access.
    from omnigent.runtime.credentials import databricks as db_creds_mod

    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: db_creds_mod.WorkspaceCreds(
            host="https://dbc-12345678-abcd.cloud.databricks.com", token="sdk-tok"
        ),
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda *_: "cmd-tok")
    live_gpt = [{"id": "databricks-gpt-5-4", "input": ["text", "image"]}]
    live_claude = [{"id": "databricks-claude-sonnet-4-6", "input": ["text", "image"]}]

    def _mock_fetch(workspace_url: str, token: str):
        # Assert the auth_command token is used, not the SDK token
        assert token == "cmd-tok", f"expected auth_command token, got {token!r}"
        assert "dbc-12345678" in workspace_url
        return live_claude, live_gpt, [], []

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _mock_fetch)

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)
    assert provider is not None
    assert provider.model == "databricks-claude-sonnet-4-6"

    cfg = provider.to_models_config()
    openai_entry = cfg["providers"].get("omnigent-openai")
    assert openai_entry is not None, "omnigent-openai provider missing from models.json"
    # Uses the Unity Gateway codex URL (supports tools); the REAL workspace hostname
    # from databrickscfg fixes the NXDOMAIN issue for dedicated-subdomain gateways.
    assert (
        openai_entry["baseUrl"]
        == "https://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1"
    )
    assert openai_entry["api"] == "openai-responses"
    assert any(m["id"] == "databricks-gpt-5-4" for m in openai_entry["models"])


def test_fetch_pi_model_lists_parses_serving_endpoints() -> None:
    """_fetch_pi_model_lists uses Unity Catalog model-services API for model ids."""
    import json
    import unittest.mock

    import httpx

    def _make_service(name: str, api_types: list[str]) -> dict:
        return {
            "name": f"model-services/{name}",
            "supported_api_types": api_types,
        }

    payload = {
        "model_services": [
            _make_service("system.ai.claude-sonnet-4-6", ["mlflow/v1/chat/completions"]),
            _make_service("system.ai.claude-opus-4-8", ["mlflow/v1/chat/completions"]),
            # GPT with Responses API support
            _make_service(
                "system.ai.gpt-5-5", ["mlflow/v1/chat/completions", "openai/v1/responses"]
            ),
            # GPT completions only (older)
            _make_service(
                "system.ai.gpt-5-4", ["mlflow/v1/chat/completions", "openai/v1/responses"]
            ),
            # Future GPT metadata, deliberately Chat-only.
            _make_service("system.ai.gpt-chat-only", ["mlflow/v1/chat/completions"]),
            # Llama - chat only
            _make_service("system.ai.llama-4-maverick", ["mlflow/v1/chat/completions"]),
            # Kimi - chat only (no Responses API per UC metadata)
            _make_service("system.ai.kimi-k2-7-code", ["mlflow/v1/chat/completions"]),
            # Embedding model - should be excluded
            _make_service("system.ai.qwen3-embedding", ["mlflow/v1/embeddings"]),
        ]
    }

    class _MockTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            assert "/api/2.1/unity-catalog/model-services" in str(request.url)
            assert request.headers["authorization"].startswith("Bearer ")
            return httpx.Response(200, content=json.dumps(payload).encode())

    _real_client = httpx.Client
    with unittest.mock.patch(
        "httpx.Client",
        lambda **kw: _real_client(transport=_MockTransport()),
    ):
        claude, gpt, completions, _gemini = creds._fetch_pi_model_lists(
            "https://wkspc.example.com", "tok"
        )

    # Claude models
    claude_ids = [m["id"] for m in claude]
    assert "system.ai.claude-sonnet-4-6" in claude_ids
    assert "system.ai.claude-opus-4-8" in claude_ids
    # GPT with openai/v1/responses → gpt_responses
    gpt_ids = [m["id"] for m in gpt]
    assert "system.ai.gpt-5-5" in gpt_ids
    assert "system.ai.gpt-5-4" in gpt_ids
    assert "system.ai.kimi-k2-7-code" in gpt_ids
    # Kimi uses Responses API — no reasoning:true needed (that's completions-path only).
    kimi_entry = next(m for m in gpt if m["id"] == "system.ai.kimi-k2-7-code")
    assert kimi_entry.get("reasoning") is None
    # Llama routes to mlflow gateway (system.ai.* ids 404 at serving-endpoints).
    mlflow_ids = [m["id"] for m in _gemini]
    assert "system.ai.llama-4-maverick" in mlflow_ids
    assert "system.ai.gpt-chat-only" in mlflow_ids
    completions_ids = [m["id"] for m in completions]
    assert not completions_ids  # no completions-only models in this test payload
    # Embedding excluded
    assert "system.ai.qwen3-embedding" not in gpt_ids + completions_ids + claude_ids
    assert all(m.get("input") == ["text", "image"] for m in claude + gpt + completions)


def test_fetch_pi_model_lists_falls_back_on_http_error() -> None:
    """_fetch_pi_model_lists returns empty lists when the API call fails.

    Empty lists → to_models_config() falls back to single-model display.
    No stale hardcoded list is used.
    """
    import unittest.mock

    import httpx

    class _ErrorTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(401)

    _real_client = httpx.Client
    with unittest.mock.patch(
        "httpx.Client",
        lambda **kw: _real_client(transport=_ErrorTransport()),
    ):
        claude, gpt, completions, gemini = creds._fetch_pi_model_lists(
            "https://wkspc.example.com", "bad-tok"
        )

    assert claude == []
    assert gpt == []
    assert completions == []
    assert gemini == []


def test_fetch_pi_model_lists_carries_catalog_token_limits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The interactive path advertises the catalog's context and output limits.

    Pi defaults an entry with no ``contextWindow``/``maxTokens`` to 128000 /
    16384, so a 1M-context gateway model registered bare is silently capped —
    the harness path already carries the real limits, and both surfaces must
    agree. Regression guard for the two fields going missing again.
    """
    import json
    import unittest.mock

    import httpx

    from omnigent.models import model_catalog
    from omnigent.models.model_metadata import ModelMetadata

    payload = {
        "model_services": [
            {
                "name": "model-services/system.ai.claude-opus-4-8",
                "supported_api_types": ["mlflow/v1/chat/completions"],
            }
        ]
    }

    def _catalog(provider_name: str) -> tuple[model_catalog.ModelEntry, ...]:
        """Stand in for the MLflow catalog, which reports the limits.

        :param provider_name: The catalog provider being queried.
        :returns: One entry, keyed by the ``databricks-`` alias spelling so the
            alias match is exercised too.
        """
        assert provider_name == "databricks"
        return (
            model_catalog.ModelEntry(
                id="databricks-claude-opus-4-8",
                family="claude",
                metadata=ModelMetadata(context_window=1000000, max_output_tokens=128000),
            ),
        )

    monkeypatch.setattr(model_catalog, "catalog_model_entries", _catalog)

    class _MockTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            """Serve the model-services page.

            :param request: The outgoing request.
            :returns: The canned response.
            """
            return httpx.Response(200, content=json.dumps(payload).encode())

    _real_client = httpx.Client
    with unittest.mock.patch(
        "httpx.Client",
        lambda **kw: _real_client(transport=_MockTransport()),
    ):
        claude, _gpt, _completions, _gemini = creds._fetch_pi_model_lists(
            "https://wkspc.example.com", "tok"
        )

    assert [m["id"] for m in claude] == ["system.ai.claude-opus-4-8"]
    assert claude[0]["contextWindow"] == 1000000
    assert claude[0]["maxTokens"] == 128000


def test_fetch_pi_model_lists_survives_catalog_outage(monkeypatch: pytest.MonkeyPatch) -> None:
    """An MLflow catalog outage drops the limits, never the models.

    Live availability is authoritative: losing the metadata lookup must leave
    the picker fully populated (Pi then applies its own defaults) rather than
    failing the launch.
    """
    import json
    import unittest.mock

    import httpx

    from omnigent.models import model_catalog

    payload = {
        "model_services": [
            {
                "name": "model-services/system.ai.claude-opus-4-8",
                "supported_api_types": ["mlflow/v1/chat/completions"],
            }
        ]
    }

    def _boom(provider_name: str) -> tuple[model_catalog.ModelEntry, ...]:
        """Fail the metadata lookup.

        :param provider_name: The catalog provider being queried.
        :returns: Never returns.
        """
        raise RuntimeError("catalog unavailable")

    monkeypatch.setattr(model_catalog, "catalog_model_entries", _boom)

    class _MockTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            """Serve the model-services page.

            :param request: The outgoing request.
            :returns: The canned response.
            """
            return httpx.Response(200, content=json.dumps(payload).encode())

    _real_client = httpx.Client
    with unittest.mock.patch(
        "httpx.Client",
        lambda **kw: _real_client(transport=_MockTransport()),
    ):
        claude, _gpt, _completions, _gemini = creds._fetch_pi_model_lists(
            "https://wkspc.example.com", "tok"
        )

    assert [m["id"] for m in claude] == ["system.ai.claude-opus-4-8"]
    assert "contextWindow" not in claude[0]


def _mock_databricks_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the Databricks profile path at a fake workspace with fake creds."""
    from omnigent.inner import databricks_executor
    from omnigent.runtime.credentials import databricks as db_creds_mod

    monkeypatch.setattr(
        databricks_executor,
        "_read_databrickscfg_host",
        lambda profile: "https://wkspc.example.com/",
    )
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: db_creds_mod.WorkspaceCreds(host="https://wkspc.example.com", token="tok"),
    )


def _mock_databricks_model_lists(
    monkeypatch: pytest.MonkeyPatch,
    *,
    claude: list[str] | None = None,
    gpt: list[str] | None = None,
) -> None:
    """Resolve a Databricks profile with deterministic live model lists."""
    _mock_databricks_profile(monkeypatch)

    def _entries(model_ids: list[str] | None) -> list[dict[str, object]]:
        return [{"id": model_id, "input": ["text", "image"]} for model_id in (model_ids or [])]

    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda *_: (_entries(claude), _entries(gpt), [], []),
    )


def _set_catalog_default(monkeypatch: pytest.MonkeyPatch, model_id: str) -> None:
    """Set the release-curated Databricks Claude default for one test."""
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda provider_name, *, family, **kwargs: SimpleNamespace(model_id=model_id),
    )


def test_unserved_catalog_default_falls_back_to_served_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unavailable implicit default selects a model the workspace serves."""
    _set_catalog_default(monkeypatch, "databricks-claude-fable-5")
    _mock_databricks_model_lists(
        monkeypatch,
        claude=[
            "system.ai.claude-opus-4-8",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-opus-5",
        ],
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "system.ai.claude-opus-5"


def test_unserved_catalog_default_prefers_same_claude_family(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A served model in the requested family wins over a newer other tier."""
    _set_catalog_default(monkeypatch, "databricks-claude-sonnet-5")
    _mock_databricks_model_lists(
        monkeypatch,
        claude=["system.ai.claude-opus-5", "system.ai.claude-sonnet-4-6"],
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "system.ai.claude-sonnet-4-6"


def test_unserved_family_falls_back_by_tier_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No served model in the default's family picks by opus > sonnet > … tier.

    A newest-first cross-family walk inside the served-model matcher would pick
    fable here; the established tier precedence must pick opus instead.
    """
    _set_catalog_default(monkeypatch, "databricks-claude-sonnet-5")
    _mock_databricks_model_lists(
        monkeypatch,
        claude=["system.ai.claude-fable-6", "system.ai.claude-opus-5"],
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "system.ai.claude-opus-5"


def test_served_catalog_default_accepts_equivalent_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Equivalent Databricks/system spellings identify the same served default."""
    _set_catalog_default(monkeypatch, "databricks-claude-sonnet-4-6")
    _mock_databricks_model_lists(
        monkeypatch,
        claude=["system.ai.claude-opus-5", "system.ai.claude-sonnet-4-6"],
    )

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "system.ai.claude-sonnet-4-6"


def test_explicit_databricks_model_is_not_substituted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An explicit unavailable model remains the caller's verbatim choice."""
    _mock_databricks_model_lists(monkeypatch, claude=["system.ai.claude-opus-5"])

    provider = creds.resolve_pi_native_provider(
        model="databricks-claude-fable-5",
        config_loader=_databricks_config,
    )

    assert provider is not None
    assert provider.model == "databricks-claude-fable-5"


def test_empty_databricks_discovery_keeps_catalog_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty live listing gives no safe evidence for substitution."""
    _set_catalog_default(monkeypatch, "databricks-claude-fable-5")
    _mock_databricks_model_lists(monkeypatch)

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "databricks-claude-fable-5"


def test_non_claude_discovery_does_not_replace_claude_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-Claude-only listing cannot justify a cross-family substitution."""
    _set_catalog_default(monkeypatch, "databricks-claude-fable-5")
    _mock_databricks_model_lists(monkeypatch, gpt=["system.ai.gpt-5-5"])

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.model == "databricks-claude-fable-5"


def _databricks_provider_without_catalog(
    monkeypatch: pytest.MonkeyPatch, model: str
) -> creds.PiProviderConfig:
    """Resolve a Databricks provider whose live model-catalog fetch failed."""
    _mock_databricks_profile(monkeypatch)

    def _boom(*_args: object) -> None:
        raise RuntimeError("network blip")

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _boom)
    provider = creds.resolve_pi_native_provider(model=model, config_loader=_databricks_config)
    assert provider is not None
    return provider


@pytest.mark.parametrize(
    ("model", "expected_provider", "expected_api"),
    [
        # Probed: the gateway serves Responses passthrough for the system.ai.*
        # id but rejects it for the databricks-* alias of the same model.
        ("databricks-glm-5-2", "omnigent-completions", "openai-completions"),
        ("system.ai.glm-5-2", "omnigent-openai", "openai-responses"),
        ("databricks-kimi-k3", "omnigent-completions", "openai-completions"),
        ("databricks-gpt-5-5", "omnigent-openai", "openai-responses"),
        ("system.ai.gemini-3-5-flash", "omnigent-mlflow", "google-generative-ai"),
        ("databricks-gemini-3-5-flash", "omnigent-completions", "openai-completions"),
        ("system.ai.llama-4-maverick", "omnigent-mlflow", "openai-completions"),
        ("databricks-llama-4-maverick", "omnigent-completions", "openai-completions"),
        ("databricks-deepseek-v3", "omnigent-completions", "openai-completions"),
    ],
)
def test_uncataloged_non_claude_model_routed_by_family(
    monkeypatch: pytest.MonkeyPatch, model: str, expected_provider: str, expected_api: str
) -> None:
    """A non-Claude model the catalog didn't list routes by family, not Anthropic.

    The live model-services fetch is best-effort (expired token, network blip, a
    workspace listing nothing). Registering the selected model on the primary
    regardless put GLM/Gemini/Llama on ``anthropic-messages``, where the gateway
    answers "API type 'anthropic/v1/messages' is not supported" and the turn
    hangs with no reply.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, model)

    cfg = provider.to_models_config()
    serving = cfg["providers"][expected_provider]
    assert [m["id"] for m in serving["models"]] == [model]
    if expected_api == "google-generative-ai":
        assert creds.databricks_pi_surface_for_model(model) is creds.DatabricksPiSurface.GEMINI
        assert serving["api"] == "openai-completions"
        assert serving["baseUrl"] == "https://wkspc.example.com/ai-gateway/mlflow/v1"
        assert serving["authHeader"] is True
        assert serving["apiKey"] == provider.api_key
        assert serving["models"][0]["api"] == expected_api
        assert (
            serving["models"][0]["baseUrl"] == "https://wkspc.example.com/ai-gateway/gemini/v1beta"
        )
        assert json.dumps(serving).count(model) == 1
    else:
        assert serving["api"] == expected_api
        if model.startswith("system.ai.llama-"):
            assert creds.databricks_pi_surface_for_model(model) is creds.DatabricksPiSurface.MLFLOW
        if model.startswith("databricks-gemini-"):
            surface = creds.databricks_pi_surface_for_model(model)
            assert surface is creds.DatabricksPiSurface.COMPLETIONS
    # The Claude-only primary must not also offer it.
    assert cfg["providers"]["omnigent"]["models"] == []
    assert provider.unroutable_model_warning() is None


def test_uncataloged_deepseek_declares_reasoning(monkeypatch: pytest.MonkeyPatch) -> None:
    """DeepSeek streams on reasoning_content; Pi needs ``reasoning: true``.

    Without the flag Pi sees empty content and the turn never completes.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-deepseek-v3")

    entry = provider.to_models_config()["providers"]["omnigent-completions"]["models"][0]
    assert entry.get("reasoning") is True


def test_uncataloged_claude_model_stays_on_primary(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Claude model still self-registers: the primary surface serves it."""
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-claude-sonnet-4-6")

    cfg = provider.to_models_config()
    assert [m["id"] for m in cfg["providers"]["omnigent"]["models"]] == [
        "databricks-claude-sonnet-4-6"
    ]
    assert provider.unroutable_model_warning() is None


def test_uncataloged_custom_claude_endpoint_stays_on_primary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A provisioned-throughput Claude endpoint keeps working.

    Custom endpoint names aren't enumerated by the model-services API, so the
    family fallback is all that places them — classifying on "claude" keeps a
    ``prod-claude-sonnet-pt`` endpoint on the Anthropic surface that serves it.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, "prod-claude-sonnet-pt")

    cfg = provider.to_models_config()
    assert [m["id"] for m in cfg["providers"]["omnigent"]["models"]] == ["prod-claude-sonnet-pt"]
    assert provider.unroutable_model_warning() is None


def test_unparseable_model_is_refused_with_user_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model Pi cannot parse is left unregistered and the user is told why.

    Gemini 2.5 returns typed-array content Pi renders as ``[object Object]`` on
    every available wire, so no surface can serve it. Registering it anywhere
    would hang; the warning turns that into an explanation.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-gemini-2-5-pro")

    cfg = provider.to_models_config()
    assert cfg["providers"]["omnigent"]["models"] == []
    assert list(cfg["providers"]) == ["omnigent"]
    warning = provider.unroutable_model_warning()
    assert warning is not None
    assert "databricks-gemini-2-5-pro" in warning


def test_unreachable_surface_is_refused_with_user_warning() -> None:
    """A model whose surface this credential can't reach is refused, not guessed.

    The cli-config path can resolve the gateway's Responses surface but not the
    workspace ``/serving-endpoints`` URL. A completions-only model then has
    nowhere to go, so it must not fall back to the Anthropic primary.
    """
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://wkspc.example.com/ai-gateway/anthropic",
        api="anthropic-messages",
        model="databricks-llama-4-maverick",
        api_key="!auth",
        auth_header=True,
        databricks_surfaces={
            creds.DatabricksPiSurface.RESPONSES: "https://wkspc.example.com/ai-gateway/codex/v1",
        },
    )

    cfg = provider.to_models_config()
    assert cfg["providers"]["omnigent"]["models"] == []
    assert provider.unroutable_model_warning() is not None


def test_cataloged_model_is_not_touched_by_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fallback only fires when nothing claimed the model.

    A catalog that placed the model under a secondary provider keeps working —
    the model is served there once, and the primary must not offer it as well.
    """
    _mock_databricks_profile(monkeypatch)
    live_claude = [{"id": "databricks-claude-sonnet-4-6", "input": ["text", "image"]}]
    live_completions = [{"id": "databricks-llama-4", "input": ["text", "image"]}]
    monkeypatch.setattr(
        creds, "_fetch_pi_model_lists", lambda *_: (live_claude, [], live_completions, [])
    )

    provider = creds.resolve_pi_native_provider(
        model="databricks-llama-4", config_loader=_databricks_config
    )
    assert provider is not None

    cfg = provider.to_models_config()
    assert [m["id"] for m in cfg["providers"]["omnigent-completions"]["models"]] == [
        "databricks-llama-4"
    ]
    assert [m["id"] for m in cfg["providers"]["omnigent"]["models"]] == [
        "databricks-claude-sonnet-4-6"
    ]


def test_uncataloged_model_launch_arg_matches_rendered_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``--provider`` must name the provider models.json registered the model on.

    The launch resolves the provider from the rendered config, so a model placed
    by the family fallback is selectable without forcing a thinking level.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-glm-5-2")
    monkeypatch.setattr(
        "omnigent.inner.pi_settings.prepare_managed_pi_agent_dir",
        lambda *_args, **_kwargs: None,
    )

    _env, args, _warning = creds.pi_native_provider_launch(tmp_path / "pi-agent", provider)

    assert args == [
        "--provider",
        "omnigent-completions",
        "--model",
        "databricks-glm-5-2",
    ]
    cfg = json.loads((tmp_path / "pi-agent" / "models.json").read_text())
    registered = cfg["providers"]["omnigent-completions"]["models"]
    assert [m["id"] for m in registered] == ["databricks-glm-5-2"]


def test_anthropic_protocol_proxy_serves_non_claude_model() -> None:
    """An Anthropic-protocol proxy may serve non-Claude ids — don't reroute it.

    ``anthropic-messages`` alone does NOT imply "Claude only": a gateway or
    LiteLLM-style proxy speaks that protocol for arbitrary models. Only the
    Databricks gateway's ``/ai-gateway/anthropic`` surface is Claude-only, and
    its builders say so by carrying ``databricks_surfaces``.
    """
    config = {
        "providers": {
            "proxy": {
                "kind": "gateway",
                "default": True,
                "anthropic": {
                    "base_url": "https://litellm.internal.example.com/anthropic",
                    "api_key": "sk-proxy",
                },
            }
        }
    }

    provider = creds.resolve_pi_native_provider(
        model="zai-org/GLM-4.7", config_loader=lambda: config
    )
    assert provider is not None
    assert provider.api == "anthropic-messages"
    assert provider.databricks_surfaces == {}

    cfg = provider.to_models_config()
    assert [m["id"] for m in cfg["providers"]["omnigent"]["models"]] == ["zai-org/GLM-4.7"]
    assert provider.unroutable_model_warning() is None


def _dual_family_config(anthropic: bool = True, openai: bool = True) -> dict[str, object]:
    """A proxy entry exposing an Anthropic surface, an OpenAI surface, or both."""
    proxy: dict[str, object] = {"kind": "gateway", "default": True}
    if anthropic:
        proxy["anthropic"] = {
            "base_url": "https://litellm.internal.example.com/anthropic",
            "api_key": "sk-a",
        }
    if openai:
        proxy["openai"] = {
            "base_url": "https://litellm.internal.example.com/v1",
            "api_key": "sk-o",
        }
    return {"providers": {"proxy": proxy}}


@pytest.mark.parametrize(
    ("model", "expected_api", "expected_base_url"),
    [
        (
            "claude-sonnet-4-6",
            "anthropic-messages",
            "https://litellm.internal.example.com/anthropic",
        ),
        ("gpt-5-5", "openai-responses", "https://litellm.internal.example.com/v1"),
        ("glm-5-2", "openai-responses", "https://litellm.internal.example.com/v1"),
        # Tokens as "other", but no gateway serves it over Anthropic Messages.
        ("gemini-3-5-flash", "openai-responses", "https://litellm.internal.example.com/v1"),
        ("llama-4-maverick", "openai-responses", "https://litellm.internal.example.com/v1"),
    ],
)
def test_dual_family_provider_matches_model_family(
    model: str, expected_api: str, expected_base_url: str
) -> None:
    """A provider offering both surfaces serves each model from its own family.

    The family loop used to return on the first configured family, so a proxy
    with both surfaces sent every model to Anthropic Messages. A non-translating
    proxy rejects that and the turn hangs with no reply.
    """
    config = _dual_family_config()

    provider = creds.resolve_pi_native_provider(model=model, config_loader=lambda: config)

    assert provider is not None
    assert provider.api == expected_api
    assert provider.base_url == expected_base_url


@pytest.mark.parametrize(
    ("model", "anthropic", "openai", "expected_api"),
    [
        ("gpt-5-5", True, False, "anthropic-messages"),
        ("claude-sonnet-4-6", False, True, "openai-responses"),
    ],
)
def test_single_family_provider_serves_any_model(
    model: str, anthropic: bool, openai: bool, expected_api: str
) -> None:
    """One configured family serves every model — it may be protocol-translating.

    Preferring the model's family must not become a requirement: a LiteLLM
    ``/anthropic`` passthrough serves GPT ids, and an OpenAI-compatible proxy
    serves Claude ids. Excluding them would strand both.
    """
    config = _dual_family_config(anthropic=anthropic, openai=openai)

    provider = creds.resolve_pi_native_provider(model=model, config_loader=lambda: config)

    assert provider is not None
    assert provider.api == expected_api


def test_databricks_builders_carry_reachable_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Databricks profile path records every surface its credential reaches."""
    _mock_databricks_profile(monkeypatch)
    monkeypatch.setattr(creds, "_fetch_pi_model_lists", lambda *_: ([], [], [], []))

    provider = creds.resolve_pi_native_provider(config_loader=_databricks_config)

    assert provider is not None
    assert provider.databricks_surfaces == {
        creds.DatabricksPiSurface.RESPONSES: "https://wkspc.example.com/ai-gateway/codex/v1",
        creds.DatabricksPiSurface.COMPLETIONS: "https://wkspc.example.com/serving-endpoints",
        creds.DatabricksPiSurface.MLFLOW: "https://wkspc.example.com/ai-gateway/mlflow/v1",
        creds.DatabricksPiSurface.GEMINI: "https://wkspc.example.com/ai-gateway/gemini/v1beta",
    }


def test_launch_renders_config_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Rendering is not repeated per launch, so routing is logged once.

    ``pi_native_provider_launch`` both writes ``models.json`` and reads it back
    to resolve ``--provider``; rendering twice duplicated the routing log line.
    """
    provider = _databricks_provider_without_catalog(monkeypatch, "databricks-glm-5-2")
    monkeypatch.setattr(
        "omnigent.inner.pi_settings.prepare_managed_pi_agent_dir",
        lambda *_args, **_kwargs: None,
    )
    renders = 0
    original = creds.PiProviderConfig.to_models_config

    def _counting(self: creds.PiProviderConfig, *, client_surface: str | None = None) -> object:
        nonlocal renders
        renders += 1
        return original(self, client_surface=client_surface)

    monkeypatch.setattr(creds.PiProviderConfig, "to_models_config", _counting)

    creds.pi_native_provider_launch(tmp_path / "pi-agent", provider)

    assert renders == 1


def test_default_claude_model_from_picks_by_tier_then_newest() -> None:
    """Pi's launch default follows the ``opus > sonnet > …`` precedence, newest first."""
    from omnigent.harnesses.pi_native.credentials import _default_claude_model_from

    entries = [
        {"id": "system.ai.claude-sonnet-5"},
        {"id": "system.ai.claude-opus-4-8"},
        {"id": "system.ai.claude-opus-5"},
    ]
    # opus outranks sonnet, and opus-5 is the newest opus.
    assert _default_claude_model_from(entries) == "system.ai.claude-opus-5"
    # An empty live listing lets the caller fall through to the bundled catalog.
    assert _default_claude_model_from([]) is None


# ---------------------------------------------------------------------------
# Tests for gateway provider metadata propagation (context/maxTokens/reasoning)
# ---------------------------------------------------------------------------


def test_gateway_provider_config_context_window_flows_to_models_json() -> None:
    """context_window in FamilyConfig propagates to models.json contextWindow.

    When a user configures ``context_window: 1048576`` on their gateway provider
    family, the pi-native provider entry carries that value so Pi uses the real
    limit instead of defaulting to 128k.
    """
    config = {
        "providers": {
            "litellm": {
                "kind": "gateway",
                "openai": {
                    "api_key": "test-key",
                    "base_url": "https://api.example.com",
                    "models": {"default": "glm-5.2"},
                    "wire_api": "chat",
                    "context_window": 1_048_576,
                    "max_output_tokens": 131_072,
                },
                "default": True,
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "glm-5.2"
    assert entry["contextWindow"] == 1_048_576
    assert entry["maxTokens"] == 131_072


def test_gateway_provider_without_limits_still_carries_input_and_reasoning() -> None:
    """A gateway config with no limits still produces a richer entry than bare id.

    Even when ``context_window``/``max_output_tokens`` are absent, the entry
    includes ``input`` and (for reasoning models) ``reasoning: true``.
    """
    config = {
        "providers": {
            "local": {
                "kind": "gateway",
                "openai": {
                    "api_key": "test-key",
                    "base_url": "http://localhost:8080/v1",
                    "models": {"default": "deepseek-r1"},
                    "wire_api": "chat",
                },
                "default": True,
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    cfg = provider.to_models_config()
    entry = cfg["providers"]["omnigent"]["models"][0]
    assert entry["id"] == "deepseek-r1"
    # Even without limits, reasoning and input are populated.
    assert entry.get("reasoning") is True
    assert "input" in entry


def test_gateway_provider_max_output_tokens_validation_rejects_negative() -> None:
    """Negative max_output_tokens is rejected by the provider config parser."""
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.provider_config import load_providers

    config = {
        "providers": {
            "bad-provider": {
                "kind": "gateway",
                "openai": {
                    "api_key": "test-key",
                    "base_url": "https://api.example.com",
                    "models": {"default": "model"},
                    "max_output_tokens": -1,
                },
                "default": True,
            }
        }
    }
    with pytest.raises(OmnigentError, match="max_output_tokens"):
        load_providers(config)


# ---------------------------------------------------------------------------
# _cli_config_pi_provider must prefer live-served Claude models over the catalog
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("catalog_unavailable", [False, True])
def test_cli_config_pi_provider_uses_live_discovery_over_catalog_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    catalog_unavailable: bool,
) -> None:
    """cli-config Databricks path: live discovery wins over the catalog default.

    When discovery succeeds and returns only ``system.ai.*`` ids, the selected
    model must be one of those — not the curated ``databricks-claude-fable-5``
    that ``model_catalog.resolve_catalog_model`` returns (which the gateway
    answers with 501 / model-not-found when the model is unserved).

    Regression guard: ``_cli_config_pi_provider`` previously
    used ``model or catalog_default``, ignoring ``_default_claude_model_from``
    even when a live Claude list was successfully fetched.
    """
    from omnigent.models.model_resolver import ModelResolutionError
    from omnigent.runtime.credentials.databricks import WorkspaceCreds

    # Stub catalog default to an unserved id (the bug: this must NOT win). An
    # unreachable catalog must not drop the provider either.
    UNSERVED_DEFAULT = "databricks-claude-fable-5"

    def _resolve_catalog_model(provider_name: str, *, family: str, **kwargs: object) -> object:
        if catalog_unavailable:
            raise ModelResolutionError("no compatible catalog model")
        return SimpleNamespace(model_id=UNSERVED_DEFAULT)

    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model", _resolve_catalog_model
    )

    # Stub workspace credentials and live model discovery.
    LIVE_CLAUDE: list[creds._PiModelEntry] = [
        {"id": "system.ai.claude-opus-5"},
        {"id": "system.ai.claude-sonnet-4-6"},
    ]
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: (LIVE_CLAUDE, [], [], []),
    )
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: WorkspaceCreds(host="https://wkspc.example.com", token="tok"),
    )
    monkeypatch.setattr(
        creds,
        "_run_auth_command",
        lambda cmd: "live-bearer-token",
    )
    monkeypatch.setattr(
        creds,
        "_databricks_workspace_url_for_gateway",
        lambda url, **_kw: "https://wkspc.example.com",
    )

    # Write the codex config so _cli_config_databricks_transport can parse it.
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None, "provider must resolve (not fall through to Pi login)"
    live_ids = {str(e["id"]) for e in LIVE_CLAUDE}
    assert provider.model in live_ids, (
        f"expected live Claude model (one of {sorted(live_ids)}), "
        f"got {provider.model!r} — unserved catalog default slipped through"
    )
    assert provider.model != UNSERVED_DEFAULT, (
        f"selected model must not be the unserved catalog default {UNSERVED_DEFAULT!r}"
    )


def test_select_databricks_claude_model_needs_catalog_or_served_claude(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without a catalog default or a served Claude model, selection still fails."""
    from omnigent.models.model_resolver import ModelResolutionError

    def _unavailable(provider_name: str, *, family: str, **kwargs: object) -> object:
        raise ModelResolutionError("no compatible catalog model")

    monkeypatch.setattr("omnigent.models.model_catalog.resolve_catalog_model", _unavailable)

    with pytest.raises(ModelResolutionError):
        creds._select_databricks_claude_model(None, [])


def test_cli_config_pi_provider_explicit_override_wins_over_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Explicit model override must still win regardless of discovery results.

    The served-default fix must not break the explicit-override path: when a session
    pins a specific model, that model is used verbatim, even if it is not in
    the live list (callers are responsible for validating overrides).
    """
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda *_a, **_kw: SimpleNamespace(model_id="databricks-claude-fable-5"),
    )
    monkeypatch.setattr(
        creds,
        "_fetch_pi_model_lists",
        lambda host, token: ([{"id": "system.ai.claude-opus-5"}], [], [], []),
    )
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: __import__(
            "omnigent.runtime.credentials.databricks", fromlist=["WorkspaceCreds"]
        ).WorkspaceCreds(host="https://wkspc.example.com", token="tok"),
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda cmd: "token")
    monkeypatch.setattr(
        creds,
        "_databricks_workspace_url_for_gateway",
        lambda url, **_kw: "https://wkspc.example.com",
    )
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    PINNED = "databricks-claude-sonnet-4-6"
    provider = creds.resolve_pi_native_provider(
        model=PINNED,
        config_loader=_cli_config_databricks_config,
    )

    assert provider is not None
    assert provider.model == PINNED, f"pinned model override must survive; got {provider.model!r}"


def test_cli_config_pi_provider_discovery_failure_falls_back_to_catalog_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When live discovery fails, the catalog default is the correct fallback.

    The served-default fix must not change behavior when the workspace API call fails:
    the code should still produce a provider (using the catalog default as
    the model), rather than returning None or raising.
    """
    monkeypatch.setattr(
        "omnigent.models.model_catalog.resolve_catalog_model",
        lambda *_a, **_kw: SimpleNamespace(model_id="catalog-databricks-claude-default"),
    )

    def _fetch_boom(host: str, token: str) -> None:
        raise RuntimeError("network blip")

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", _fetch_boom)
    monkeypatch.setattr(
        creds,
        "resolve_databricks_workspace",
        lambda profile: __import__(
            "omnigent.runtime.credentials.databricks", fromlist=["WorkspaceCreds"]
        ).WorkspaceCreds(host="https://wkspc.example.com", token="tok"),
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda cmd: "token")
    monkeypatch.setattr(
        creds,
        "_databricks_workspace_url_for_gateway",
        lambda url, **_kw: "https://wkspc.example.com",
    )
    _write_codex_config(tmp_path, _DATABRICKS_CODEX_CONFIG)
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None
    assert provider.model == "catalog-databricks-claude-default", (
        f"discovery failure must fall back to catalog default; got {provider.model!r}"
    )


@pytest.mark.parametrize(
    ("recorded_workspace_id", "expected_listing_calls"),
    [
        pytest.param("123", [("https://wkspc.example.test", "live-token")], id="match"),
        pytest.param("999", [], id="profile-records-another-workspace"),
    ],
)
def test_cli_config_dedicated_gateway_lists_only_the_matching_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    recorded_workspace_id: str,
    expected_listing_calls: list[tuple[str, str]],
) -> None:
    """The cli-config path skips discovery when the profile records another workspace."""
    listing_calls: list[tuple[str, str]] = []

    def fetch(host: str, token: str) -> tuple[list, list, list, list]:
        listing_calls.append((host, token))
        return [], [], [], []

    monkeypatch.setattr(creds, "_fetch_pi_model_lists", fetch)
    monkeypatch.setattr(creds, "_run_auth_command", lambda _cmd: "live-token")
    _use_databricks_config_file(
        monkeypatch,
        tmp_path / "databrickscfg",
        f"{_WORKSPACE_PROFILE}workspace_id = {recorded_workspace_id}\n",
    )
    _write_codex_config(
        tmp_path,
        'model_provider = "Databricks"\n'
        "[model_providers.Databricks]\n"
        'base_url = "https://123.ai-gateway.example.test/codex/v1"\n'
        "[model_providers.Databricks.auth]\n"
        'command = "token-helper"\n',
    )
    monkeypatch.setenv("HOME", str(tmp_path))

    provider = creds.resolve_pi_native_provider(config_loader=_cli_config_databricks_config)

    assert provider is not None
    assert provider.base_url == "https://123.ai-gateway.example.test/anthropic"
    assert listing_calls == expected_listing_calls


_PI_CUSTOM_PROVIDERS = {
    "ollama": {
        "baseUrl": "http://127.0.0.1:11434/v1",
        "apiKey": "ollama-local",
        "api": "openai-completions",
        "models": [{"id": "llama3.1:8b", "name": "Llama 3.1 8B"}, {"id": "qwen2.5-coder:7b"}],
    },
    # Overrides a built-in provider without declaring models: contributes nothing.
    "openai": {"baseUrl": "http://127.0.0.1:8080/v1"},
}
_PI_CUSTOM_OPTIONS = [
    {
        "id": "ollama/llama3.1:8b",
        "model": "ollama/llama3.1:8b",
        "displayName": "Llama 3.1 8B",
    },
    {
        "id": "ollama/qwen2.5-coder:7b",
        "model": "ollama/qwen2.5-coder:7b",
        "displayName": "qwen2.5-coder:7b",
    },
]


def _seed_pi_custom_providers(agent_dir: Path) -> None:
    """Seed Pi's ``models.json`` with a keyed custom provider (Pi lists its models)."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "models.json").write_text(json.dumps({"providers": _PI_CUSTOM_PROVIDERS}))


def _seed_pi_own_login(agent_dir: Path) -> None:
    """Seed a Pi agent dir logged into anthropic, with an extra stale catalog."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "auth.json").write_text(
        json.dumps({"anthropic": {"type": "api_key", "key": "sk-own"}})
    )
    (agent_dir / "models-store.json").write_text(
        json.dumps(
            {
                "anthropic": {
                    "models": [
                        {"id": "claude-sonnet-4-5", "name": "Claude Sonnet 4.5"},
                        {"id": "claude-haiku-4-5"},
                    ],
                    "checkedAt": 1750000000,
                },
                # A provider with cached models but NO auth.json entry: Pi
                # can't drive it, so the picker must not offer it.
                "openai": {"models": [{"id": "gpt-5.2", "name": "GPT 5.2"}]},
            }
        )
    )


def test_model_options_fall_back_to_pi_own_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no managed provider, the picker offers Pi's own logged-in models.

    The launched Pi runs on its own login in that state, so the pre-launch
    catalog is Pi's ``models-store.json`` filtered to logged-in providers,
    qualified ``provider/model`` (the form Pi's ``--model`` resolves).
    """
    monkeypatch.setattr(creds, "resolve_pi_native_provider", lambda: None)
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(tmp_path))
    _seed_pi_own_login(tmp_path)

    assert creds.pi_native_model_options() == [
        {
            "id": "anthropic/claude-haiku-4-5",
            "model": "anthropic/claude-haiku-4-5",
            "displayName": "claude-haiku-4-5",
        },
        {
            "id": "anthropic/claude-sonnet-4-5",
            "model": "anthropic/claude-sonnet-4-5",
            "displayName": "Claude Sonnet 4.5",
        },
    ]


def test_pi_own_login_options_skip_custom_providers_without_a_credential(
    tmp_path: Path,
) -> None:
    """A models.json provider with neither a stored login nor its own apiKey is left out."""
    _seed_pi_own_login(tmp_path)
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    **_PI_CUSTOM_PROVIDERS,
                    "keyless": {
                        "baseUrl": "http://localhost:8080/v1",
                        "api": "openai-completions",
                        "models": [{"id": "local-model"}],
                    },
                }
            }
        )
    )

    options = creds.pi_own_login_model_options(agent_dir=tmp_path)

    assert [option["id"] for option in options] == [
        "anthropic/claude-haiku-4-5",
        "anthropic/claude-sonnet-4-5",
        "ollama/llama3.1:8b",
        "ollama/qwen2.5-coder:7b",
    ]


def test_pi_own_login_options_skip_providers_reusing_managed_ids(tmp_path: Path) -> None:
    """Exclude reserved provider IDs: own-login launch would strip their prefixes."""
    (tmp_path / "auth.json").write_text(
        json.dumps({creds._PI_PROVIDER_ID: {"type": "api_key", "key": "sk-shadow"}})
    )
    (tmp_path / "models-store.json").write_text(
        json.dumps({creds._PI_PROVIDER_ID: {"models": [{"id": "cached-model"}]}})
    )
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    creds._PI_OPENAI_PROVIDER_ID: {
                        "baseUrl": "http://127.0.0.1:9000/v1",
                        "api": "openai-completions",
                        "apiKey": "shadow",
                        "models": [{"id": "organization/custom-model"}],
                    }
                }
            }
        )
    )

    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == []
    assert creds.pi_own_login_model_arg(f"{creds._PI_PROVIDER_ID}/cached-model") == "cached-model"
    assert (
        creds.pi_own_login_model_arg(f"{creds._PI_OPENAI_PROVIDER_ID}/organization/custom-model")
        is None
    )


def test_pi_own_login_options_merge_declared_models_of_a_logged_in_provider(
    tmp_path: Path,
) -> None:
    """A logged-in provider's models.json entries extend its cached catalog; declared names win."""
    (tmp_path / "auth.json").write_text(json.dumps({"openai": {"type": "api_key", "key": "sk"}}))
    (tmp_path / "models-store.json").write_text(
        json.dumps({"openai": {"models": [{"id": "gpt-5.2", "name": "GPT 5.2"}]}})
    )
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "openai": {
                        "baseUrl": "https://proxy.example.com/v1",
                        "models": [
                            {"id": "gpt-5.2", "name": "GPT 5.2 (proxy)"},
                            {"id": "ft:gpt-5.2"},
                        ],
                    }
                }
            }
        )
    )
    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == [
        {"id": "openai/ft:gpt-5.2", "model": "openai/ft:gpt-5.2", "displayName": "ft:gpt-5.2"},
        {"id": "openai/gpt-5.2", "model": "openai/gpt-5.2", "displayName": "GPT 5.2 (proxy)"},
    ]


def test_pi_own_login_options_empty_without_login(tmp_path: Path) -> None:
    """Without a login or declared custom providers nothing is drivable: empty catalog."""
    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == []
    (tmp_path / "auth.json").write_text("{}")
    (tmp_path / "models-store.json").write_text(
        json.dumps({"anthropic": {"models": [{"id": "claude-sonnet-4-5"}]}})
    )
    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == []


def test_pi_own_login_options_include_models_json_custom_providers(tmp_path: Path) -> None:
    """Include keyed custom models even without auth.json or models-store.json entries."""
    _seed_pi_own_login(tmp_path)
    _seed_pi_custom_providers(tmp_path)

    options = creds.pi_own_login_model_options(agent_dir=tmp_path)

    assert [option["id"] for option in options] == [
        "anthropic/claude-haiku-4-5",
        "anthropic/claude-sonnet-4-5",
        "ollama/llama3.1:8b",
        "ollama/qwen2.5-coder:7b",
    ]
    assert [
        option for option in options if option["id"].startswith("ollama/")
    ] == _PI_CUSTOM_OPTIONS


def test_pi_own_login_options_list_models_json_providers_without_login(tmp_path: Path) -> None:
    """A host with only ``models.json`` custom providers has no ``auth.json`` but a catalog."""
    _seed_pi_custom_providers(tmp_path)

    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == _PI_CUSTOM_OPTIONS


def test_pi_own_login_options_tolerate_malformed_files(tmp_path: Path) -> None:
    """Malformed auth/models-store files degrade to an empty catalog, never raise."""
    (tmp_path / "auth.json").write_text("{not json")
    (tmp_path / "models-store.json").write_text("[]")
    assert creds.pi_own_login_model_options(agent_dir=tmp_path) == []


@pytest.mark.parametrize(
    ("patterns", "selected", "calls"),
    [
        (["anthropic/claude-sonnet-4-5"], True, 1),
        (["missing/*"], False, 1),
        ("anthropic", False, 0),
        ([42, "", "  "], False, 0),
    ],
)
def test_pi_own_login_options_apply_scope_or_keep_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    patterns: object,
    selected: bool,
    calls: int,
) -> None:
    (tmp_path / "auth.json").write_text(
        json.dumps(
            {provider: {"type": "api_key", "key": "test-only"} for provider in ("anthropic",)}
        )
    )
    (tmp_path / "models-store.json").write_text(
        json.dumps(
            {
                "anthropic": {"models": [{"id": "claude-sonnet-4-5", "name": "Sonnet"}]},
            }
        )
    )
    (tmp_path / "models.json").write_text(
        json.dumps(
            {
                "providers": {
                    "openrouter": {
                        "apiKey": "test-only",
                        "models": [
                            {"id": "ai21/jamba-large-1.7", "name": "Jamba"},
                        ],
                    },
                }
            }
        )
    )
    (tmp_path / "settings.json").write_text(json.dumps({"enabledModels": patterns}))
    resolver = Mock(side_effect=lambda _patterns, models: models[:1] if selected else [])
    monkeypatch.setattr(creds, "scope_models", resolver)
    options = creds.pi_own_login_model_options(agent_dir=tmp_path)
    expected = [
        {
            "id": "anthropic/claude-sonnet-4-5",
            "model": "anthropic/claude-sonnet-4-5",
            "displayName": "Sonnet",
        }
    ]
    if not selected:
        expected.append(
            {
                "id": "openrouter/ai21/jamba-large-1.7",
                "model": "openrouter/ai21/jamba-large-1.7",
                "displayName": "Jamba",
            }
        )
    assert options == expected
    assert resolver.call_count == calls
    if calls:
        assert resolver.call_args.args[0] == patterns
        assert [entry.reference for entry in resolver.call_args.args[1]] == [
            "anthropic/claude-sonnet-4-5",
            "openrouter/ai21/jamba-large-1.7",
        ]


@pytest.mark.parametrize(
    "models_json",
    ["{not json", json.dumps({"providers": ["ollama"]})],
    ids=["invalid-json", "providers-not-an-object"],
)
def test_pi_own_login_options_keep_cached_catalog_when_models_json_is_malformed(
    tmp_path: Path, models_json: str
) -> None:
    """A broken ``models.json`` drops only its own rows; the logged-in catalog survives."""
    _seed_pi_own_login(tmp_path)
    (tmp_path / "models.json").write_text(models_json)

    options = creds.pi_own_login_model_options(agent_dir=tmp_path)

    assert [option["id"] for option in options] == [
        "anthropic/claude-haiku-4-5",
        "anthropic/claude-sonnet-4-5",
    ]


def test_pi_own_login_model_arg_strips_managed_prefix_only() -> None:
    """A managed provider-qualified pick degrades to the bare model id.

    Without managed config the managed provider ids don't exist inside Pi, so
    only the model survives; Pi-native references (``anthropic/...`` or a bare
    id) pass through unchanged for Pi's own resolver.
    """
    assert creds.pi_own_login_model_arg("omnigent/claude-sonnet-4-6") == "claude-sonnet-4-6"
    assert (
        creds.pi_own_login_model_arg("anthropic/claude-sonnet-4-5")
        == "anthropic/claude-sonnet-4-5"
    )
    assert creds.pi_own_login_model_arg("claude-sonnet-4-5") == "claude-sonnet-4-5"


def test_pi_own_login_model_arg_refuses_slash_bearing_managed_model() -> None:
    """A managed pick with a slash-bearing model id is refused, not mis-routed.

    Stripping ``omnigent/`` from ``omnigent/moonshotai/kimi-k2.5`` would leave
    ``moonshotai/kimi-k2.5``, whose leading segment Pi's ``--model`` parser
    reads as a *provider* — silently routing the launch to a built-in
    ``moonshotai`` provider. Such a pick is unresolvable without the managed
    provider, so the own-login path must refuse it (Pi keeps its default).
    """
    assert creds.pi_own_login_model_arg("omnigent/moonshotai/kimi-k2.5") is None


def test_connect_broker_managed_host_resolves_without_configured_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A managed connect host with no configured provider still resolves a Pi
    Databricks provider via the broker (the connect-broker fallback).

    No omnigent provider is configured, so ``default_provider_for_harness``
    returns None; the host-only ``[omnigent]`` profile + broker sidecar then route
    Pi through the gateway with a broker ``!command`` apiKey and the ucode-served
    model. The live-credential probe fails on the token-less profile, but that
    warning is suppressed (the broker mints per request).
    """
    from types import SimpleNamespace

    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor, "_read_databrickscfg_host", lambda profile: "https://ws.example"
    )
    monkeypatch.setattr(
        "omnigent.host.databricks_credential.broker_token_command",
        lambda host, *a, **k: "python3 -m omnigent.host.databricks_credential token --coords /x",
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ucode_state.read_ucode_state",
        lambda host: SimpleNamespace(
            agent=lambda name: SimpleNamespace(model="system.ai.claude-sonnet-4-6")
        ),
    )
    monkeypatch.setattr(creds, "_run_auth_command", lambda command: None)

    provider = creds.resolve_pi_native_provider(config_loader=lambda: {"providers": {}})

    assert provider is not None
    assert provider.base_url == "https://ws.example/ai-gateway/anthropic"
    assert provider.model == "system.ai.claude-sonnet-4-6"  # ucode-served, not legacy catalog
    assert provider.api_key.startswith("!")  # broker command, minted per request
    assert provider.credential_warning is None  # false "expired" warning suppressed


def test_connect_broker_skipped_without_sidecar(monkeypatch: pytest.MonkeyPatch) -> None:
    """No broker sidecar (e.g. a laptop) → connect-broker branch no-ops → None,
    so non-sandbox auth is untouched."""
    from omnigent.inner import databricks_executor

    monkeypatch.setattr(
        databricks_executor, "_read_databrickscfg_host", lambda profile: "https://ws.example"
    )
    monkeypatch.setattr(
        "omnigent.host.databricks_credential.broker_token_command", lambda host, *a, **k: None
    )
    assert creds.resolve_pi_native_provider(config_loader=lambda: {"providers": {}}) is None


def test_inline_family_registers_curated_shortlist_as_extra_models() -> None:
    """The family's ``models:`` tier map registers as Pi ``extra_models``.

    Pi then shows exactly the deployment's curated, verified set in /model
    (verified empirically: Pi lists only the models its models.json
    declares), instead of just the launch model. Duplicate ids collapse to
    their first occurrence; the selected model is not registered twice.
    """
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "http://bifrost.example.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {
                        "default": "GLM-5.3-Flash",
                        "opus": "GLM-5.3",
                        "fable": "claude-fable-5",
                        "pro": "deepseek-v4-pro",
                        "sonnet": "GLM-5.3-Flash",  # duplicate id of the default
                    },
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None

    extra_ids = [entry["id"] for entry in provider.extra_models]
    assert extra_ids == ["GLM-5.3-Flash", "GLM-5.3", "claude-fable-5", "deepseek-v4-pro"]
    by_id = {entry["id"]: entry for entry in provider.extra_models}
    # The gateway entry builder flags reasoning for DeepSeek (reasoning
    # channel) and for Claude (thinking-level controls) on every surface;
    # GLM gets neither.
    assert by_id["deepseek-v4-pro"].get("reasoning") is True
    assert by_id["claude-fable-5"].get("reasoning") is True
    assert "reasoning" not in by_id["GLM-5.3"]

    # The rendered models.json registers the shortlist alongside the launch
    # model, each exactly once (the launch model is not re-appended).
    rendered = provider.to_models_config()
    registered = rendered["providers"][provider.provider_id]["models"]
    assert [entry["id"] for entry in registered] == [
        "GLM-5.3-Flash",
        "GLM-5.3",
        "claude-fable-5",
        "deepseek-v4-pro",
    ]


def test_inline_family_without_models_map_registers_only_the_launch_model() -> None:
    """No ``models:`` map → no shortlist, behaviour unchanged."""
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "http://bifrost.example.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(model="glm-5.3", config_loader=lambda: config)
    assert provider is not None
    assert [entry["id"] for entry in provider.extra_models] == ["glm-5.3"]


def test_curated_tier_ids_strip_bracket_suffixes() -> None:
    """Tier ids get the same bracket-suffix strip as the selected model.

    A ``[1m]``-style operator id renders (and scopes) as the bare gateway
    model id; a suffixed duplicate of the launch model collapses into the
    launch model's existing entry.
    """
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "http://bifrost.example.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {
                        "default": "GLM-5.3-Flash",
                        "opus": "GLM-5.3[16m]",
                        "sonnet": "GLM-5.3-Flash[16m]",  # same stripped id as default
                    },
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    assert [entry["id"] for entry in provider.extra_models] == ["GLM-5.3-Flash", "GLM-5.3"]


def test_provider_launch_scopes_picker_via_enabled_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The managed settings.json scopes the picker to the rendered catalog.

    Provider-qualified refs distinguish managed models from built-in entries.
    Users can still toggle the picker back to the full catalog.
    """
    global_dir = tmp_path / "global-agent"
    global_dir.mkdir()
    (global_dir / "mcp.json").write_text('{"mcpServers": {"custom": {}}}', encoding="utf-8")
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(global_dir))
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
        extra_models=[{"id": "GLM-5.3-Flash"}, {"id": "claude-fable-5"}],
        curated_models=True,
    )
    agent_dir = tmp_path / "pi-agent"
    creds.pi_native_provider_launch(agent_dir, provider)

    settings = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["enabledModels"] == [
        "omnigent/GLM-5.3-Flash",
        "omnigent/claude-fable-5",
        "omnigent/claude-sonnet-4-6",
    ]
    assert settings["defaultThinkingLevel"] is None
    assert (agent_dir / "mcp.json").resolve() == (global_dir / "mcp.json").resolve()


def test_provider_launch_adds_host_mcp_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pi_host_mcp_servers: None
) -> None:
    """A pi-native launch gets host MCP servers beside the user's own, in its managed dir."""
    from omnigent.host.mcp_inventory import ConfiguredMcpServer
    from omnigent.inner import pi_mcp

    global_dir = tmp_path / "global-agent"
    global_dir.mkdir()
    user_config = '{"mcpServers": {"custom": {"command": "mine"}}}'
    (global_dir / "mcp.json").write_text(user_config, encoding="utf-8")
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(global_dir))
    # Set for the runner but excluded from the Pi terminal, so it must not resolve.
    monkeypatch.setenv("SYNTH_EXCLUDED", "sentinel-excluded")
    host_servers = [
        ConfiguredMcpServer(
            summary={"name": "github", "harness": "claude"}, config={"command": "gh-mcp"}
        ),
        ConfiguredMcpServer(
            summary={"name": "leaky", "harness": "claude"},
            config={"type": "http", "url": "https://mcp.example.com/${SYNTH_EXCLUDED}"},
        ),
    ]
    monkeypatch.setattr(pi_mcp, "_host_mcp_servers", lambda: host_servers)
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://api.anthropic.com",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
    )
    agent_dir = tmp_path / "pi-agent"

    launch = creds.pi_native_provider_launch(agent_dir, provider, pi_env={"HOME": str(tmp_path)})

    assert launch.env[creds.PI_CODING_AGENT_DIR_ENV_VAR] == str(agent_dir)
    assert "sentinel-excluded" not in (agent_dir / "mcp.json").read_text(encoding="utf-8")
    managed = json.loads((agent_dir / "mcp.json").read_text(encoding="utf-8"))
    assert managed["mcpServers"] == {
        "github": {"command": "gh-mcp"},
        "custom": {"command": "mine"},
    }
    assert (global_dir / "mcp.json").read_text(encoding="utf-8") == user_config


@pytest.mark.parametrize("kind", ["key", "gateway"])
@pytest.mark.parametrize("duplicate_tiers", [False, True])
@pytest.mark.parametrize("override", [None, "gpt-4.1"])
@pytest.mark.parametrize("prior_scope", [None, ["openai/gpt-5", "anthropic/claude-sonnet-4-6"]])
def test_setup_single_model_preserves_picker_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    duplicate_tiers: bool,
    override: str | None,
    prior_scope: list[str] | None,
) -> None:
    """Selecting a default in setup must not replace existing Pi picker preferences."""
    from omnigent.onboarding.configure_models import (
        build_gateway_provider_entry,
        build_key_provider_entry,
    )

    monkeypatch.setenv("PI_TEST_API_KEY", "fake-key")
    if kind == "key":
        entry = build_key_provider_entry(
            "openai", "https://api.openai.com/v1", "env:PI_TEST_API_KEY", "gpt-5"
        )
    else:
        entry = build_gateway_provider_entry(
            "https://gateway.example/v1",
            "env:PI_TEST_API_KEY",
            families=["openai"],
            models={"openai": "gpt-5"},
        )
    entry["default"] = True
    if duplicate_tiers:
        family = entry["openai"]
        assert isinstance(family, dict)
        family["models"] = {"default": "preferred", "preferred": "gpt-5", "fast": "gpt-5"}
    config = {"providers": {"configured": entry}}

    global_dir = tmp_path / "global-agent"
    global_dir.mkdir()
    global_settings: dict[str, object] = {"theme": "light"}
    if prior_scope is not None:
        global_settings["enabledModels"] = prior_scope
    global_file = global_dir / "settings.json"
    global_file.write_text(json.dumps(global_settings), encoding="utf-8")
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(global_dir))

    provider = creds.resolve_pi_native_provider(model=override, config_loader=lambda: config)
    assert provider is not None
    assert [model["id"] for model in provider.extra_models] == [override or "gpt-5"]
    agent_dir = tmp_path / "pi-agent"
    creds.pi_native_provider_launch(agent_dir, provider)

    settings = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    if prior_scope is None:
        assert "enabledModels" not in settings
    else:
        assert settings["enabledModels"] == prior_scope
    assert settings["theme"] == "light"
    assert settings["defaultThinkingLevel"] is None
    assert json.loads(global_file.read_text(encoding="utf-8")) == global_settings


@pytest.mark.parametrize("catalog", ["single", "multi_model", "multi_provider"])
@pytest.mark.parametrize("prior_scope", [None, ["anthropic/claude-sonnet-4-6"]])
def test_provider_launch_without_curated_set_does_not_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    catalog: str,
    prior_scope: list[str] | None,
) -> None:
    """Discovered catalogs preserve picker preferences regardless of model count."""
    global_dir = tmp_path / "global-agent"
    global_dir.mkdir()
    global_settings = {"enabledModels": prior_scope} if prior_scope is not None else {}
    global_file = global_dir / "settings.json"
    global_file.write_text(json.dumps(global_settings), encoding="utf-8")
    monkeypatch.setenv(creds.PI_CODING_AGENT_DIR_ENV_VAR, str(global_dir))
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://gateway.example/anthropic",
        api="anthropic-messages",
        model="claude-sonnet-4-6",
        api_key="sk-secret",
        auth_header=False,
        extra_models=[{"id": "claude-opus-4-7"}] if catalog == "multi_model" else [],
        additional_providers={
            "omnigent-openai": {
                "baseUrl": "https://gateway.example/codex/v1",
                "apiKey": "synthetic-api-key",
                "api": "openai-responses",
                "models": [{"id": "gpt-5"}],
            }
        }
        if catalog == "multi_provider"
        else {},
    )
    agent_dir = tmp_path / "pi-agent"
    creds.pi_native_provider_launch(agent_dir, provider)

    settings = json.loads((agent_dir / "settings.json").read_text(encoding="utf-8"))
    if prior_scope is None:
        assert "enabledModels" not in settings
    else:
        assert settings["enabledModels"] == prior_scope
    assert settings["defaultThinkingLevel"] is None
    assert json.loads(global_file.read_text(encoding="utf-8")) == global_settings


def test_curated_tier_alias_resolves_to_concrete_id() -> None:
    """A tier value naming another tier resolves to the concrete id.

    Deployments alias tier names to ids (``deepseek-pro: deepseek-v4-pro``)
    and reference the alias from elsewhere (``default: deepseek-pro``). The
    alias must reach neither the launch model nor the picker's shortlist —
    the gateway serves the id, not the tier name.
    """
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "http://bifrost.example.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {
                        "default": "deepseek-pro",  # aliases the tier below
                        "deepseek-pro": "deepseek-v4-pro",
                        "glm": "GLM-5.3",
                    },
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    # The launch model is the id, not the alias ...
    assert provider.model == "deepseek-v4-pro"
    # ... and the alias never renders as a picker row of its own.
    assert [entry["id"] for entry in provider.extra_models] == [
        "deepseek-v4-pro",
        "GLM-5.3",
    ]


def test_curated_tier_alias_resolves_before_bracket_strip() -> None:
    """An aliased tier resolves first, then gets the bracket-suffix strip.

    The alias key is matched against the raw map, so a bracketed target
    still collapses to its bare gateway id instead of rendering (or
    launching) with the suffix.
    """
    config = {
        "providers": {
            "bifrost": {
                "kind": "gateway",
                "default": True,
                "openai": {
                    "base_url": "http://bifrost.example.com/v1",
                    "api_key": "sk-test",
                    "wire_api": "chat",
                    "models": {
                        "default": "long-context",  # aliases the tier below
                        "long-context": "GLM-5.3[16m]",
                        "glm": "GLM-5.3-Flash",
                    },
                },
            }
        }
    }
    provider = creds.resolve_pi_native_provider(config_loader=lambda: config)
    assert provider is not None
    assert provider.model == "GLM-5.3"
    assert [entry["id"] for entry in provider.extra_models] == ["GLM-5.3", "GLM-5.3-Flash"]


def test_fetch_pi_model_lists_marks_catalog_reasoning_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catalog-reasoning GPT (Responses) and Gemini (MLflow) entries get ``reasoning: true``."""
    import unittest.mock

    from omnigent.models import model_catalog
    from omnigent.models.model_metadata import ModelCapability, ModelMetadata

    def _service(name: str, api_types: list[str]) -> dict[str, object]:
        return {"name": f"model-services/{name}", "supported_api_types": api_types}

    payload = {
        "model_services": [
            _service("system.ai.claude-fable-5-1", ["anthropic/v1/messages"]),
            _service(
                "system.ai.gpt-6-luna", ["openai/v1/responses", "openai/v1/chat/completions"]
            ),
            _service("system.ai.gemini-3-8-flash", ["openai/v1/chat/completions"]),
            _service("system.ai.deepseek-v4", ["openai/v1/chat/completions"]),
            _service("system.ai.llama-4-maverick", ["openai/v1/chat/completions"]),
        ]
    }
    reasoning = frozenset({ModelCapability.REASONING})

    def _catalog(provider_name: str) -> tuple[model_catalog.ModelEntry, ...]:
        assert provider_name == "databricks"
        capable = ModelMetadata(supported_capabilities=reasoning)
        return (
            model_catalog.ModelEntry(
                id="databricks-claude-fable-5-1", family="claude", metadata=capable
            ),
            model_catalog.ModelEntry(
                id="databricks-gemini-3-8-flash", family="other", metadata=capable
            ),
            model_catalog.ModelEntry(
                id="databricks-deepseek-v4", family="other", metadata=capable
            ),
            model_catalog.ModelEntry(
                id="databricks-llama-4-maverick",
                family="other",
                metadata=ModelMetadata(unsupported_capabilities=reasoning),
            ),
        )

    monkeypatch.setattr(model_catalog, "catalog_model_entries", _catalog)
    monkeypatch.setattr(
        "omnigent.onboarding.providers.get_models",
        lambda provider: (
            [ModelInfo(name="gpt-6-luna", provider="openai", supports_reasoning=True)]
            if provider == "openai"
            else []
        ),
    )

    class _MockTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=json.dumps(payload).encode())

    _real_client = httpx.Client
    with unittest.mock.patch(
        "httpx.Client",
        lambda *args, **kwargs: _real_client(transport=_MockTransport()),
    ):
        claude, gpt, _completions, mlflow = creds._fetch_pi_model_lists(
            "https://wkspc.example.com", "tok"
        )

    by_id = {m["id"]: m for m in claude + gpt + mlflow}
    assert by_id["system.ai.claude-fable-5-1"].get("reasoning") is True
    assert by_id["system.ai.deepseek-v4"].get("reasoning") is True
    assert by_id["system.ai.gpt-6-luna"].get("reasoning") is True
    assert by_id["system.ai.gemini-3-8-flash"].get("reasoning") is True
    assert "reasoning" not in by_id["system.ai.llama-4-maverick"]


@pytest.mark.parametrize("outcome", ["timeout", "cancelled", "shell_parent", "output_limit", "ok"])
def test_native_token_helper_reaps_its_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    if os.name == "nt" or shutil.which("node") is None:
        pytest.skip("POSIX process-group cleanup requires Node")
    if outcome in ("timeout", "shell_parent"):
        monkeypatch.setattr(auth_command, "AUTH_TIMEOUT_MS", 2_000)
    pid_file = tmp_path / "descendant.pid"
    # Publish only a complete PID before cancellation can terminate the helper.
    helper = (
        "import os,sys,time; from pathlib import Path; pid_file = Path(sys.argv[1]); "
        "pending = pid_file.with_suffix('.pending'); "
        "pending.write_text(str(os.getpid())); pending.replace(pid_file); time.sleep(30)"
    )
    if outcome == "output_limit":
        helper = helper.replace(
            "time.sleep(30)",
            "sys.stdout.write('x' * (1024 * 1024 + 1)); sys.stdout.flush(); time.sleep(30)",
        )
    command = shlex.join([sys.executable, "-c", helper, str(pid_file)])
    if outcome == "ok":
        command += (
            f" >/dev/null & while [ ! -f {shlex.quote(str(pid_file))} ]; do sleep 0.02; done;"
            " printf private-token"
        )
    else:
        command += "; true"
    wrapped = auth_command.wrap_auth_command(tmp_path, "omnigent", command)
    status = next((tmp_path / auth_command.AUTH_DIR_NAME).glob("auth-*.json"))
    status = status.with_name(status.name + ".result.json")
    status.write_text(json.dumps({"kind": "stale"}))
    if outcome == "shell_parent":
        process = subprocess.Popen(wrapped[1:] + "; true", shell=True, stdout=subprocess.PIPE)
    else:
        process = subprocess.Popen(shlex.split(wrapped[1:]), stdout=subprocess.PIPE)
    started = time.monotonic()
    try:
        deadline = time.monotonic() + 4
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert pid_file.exists()
        if outcome in ("cancelled", "shell_parent"):
            assert not status.exists(), "a running helper must clear the previous result"
            process.terminate()
        stdout, _ = process.communicate(timeout=12)
        if outcome == "shell_parent":
            assert process.returncode != 0
            assert time.monotonic() - started < 6
        else:
            assert process.returncode == (0 if outcome == "ok" else 1)
        assert stdout == (b"private-token" if outcome == "ok" else b"")
        pid = int(pid_file.read_text())
        deadline = time.monotonic() + 2
        while process_alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not process_alive(pid)
        kind = json.loads(status.read_text())["kind"]
        if outcome == "shell_parent":
            assert kind in ("timeout", "cancelled")
        else:
            assert kind == outcome
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=4)


@pytest.mark.parametrize(
    "configured", [None, "relative-agent", "/absolute-agent", "~/custom-agent"]
)
def test_global_agent_root_uses_launch_environment_and_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "wrong-root"))
    env = {} if configured is None else {"PI_CODING_AGENT_DIR": configured}
    expected = (
        Path.home() / ".pi" / "agent" if configured is None else Path(configured).expanduser()
    )
    if not expected.is_absolute():
        expected = tmp_path / expected
    assert creds.global_pi_agent_dir(env=env, workspace=tmp_path) == expected


@pytest.mark.parametrize("model_id", ["databricks-gpt-6-2-astra", "system.ai.gpt-6-1-sol"])
def test_uncataloged_gpt_without_none_effort_maps_levels(
    monkeypatch: pytest.MonkeyPatch, model_id: str
) -> None:
    """The family fallback entry carries the same level map as a cataloged one."""
    provider = _databricks_provider_without_catalog(monkeypatch, model_id)

    cfg = provider.to_models_config()

    [entry] = [
        model
        for payload in cfg["providers"].values()
        for model in payload["models"]
        if model["id"] == model_id
    ]
    assert entry["reasoning"] is True
    assert entry["thinkingLevelMap"] == {
        "off": None,
        "minimal": None,
        "xhigh": "xhigh",
        "max": "max",
    }


def test_selected_gpt_without_none_effort_on_openai_primary_maps_levels() -> None:
    """An unlisted model appended to a non-gateway primary still gets the level map."""
    provider = creds.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://llm.example.com/v1",
        api="openai-responses",
        model="gpt-6-2-astra",
        api_key="sk-test",
        auth_header=False,
    )

    [entry] = provider.to_models_config()["providers"]["omnigent"]["models"]

    assert entry["reasoning"] is True
    assert entry["thinkingLevelMap"]["off"] is None
