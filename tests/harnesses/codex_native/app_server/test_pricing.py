"""Native pricing starts at the real provider decision and owned startup client."""

from __future__ import annotations

import copy
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from omnigent.harnesses.codex_native import app_server as native
from omnigent.harnesses.codex_native.pricing import NativeCodexPricingCandidate
from omnigent.onboarding.provider_config import FamilyConfig, ModelPricingConfig, ProviderEntry


@pytest.fixture
def selected_launch():
    provider = ProviderEntry(
        name="selected-provider",
        kind="key",
        families={
            "openai": FamilyConfig(
                base_url="https://model.example.test/v1",
                api_key="fixture-private-key",
                pricing=ModelPricingConfig(input_per_million=7, output_per_million=11),
            )
        },
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is not None
    return provider, launch, tomllib.loads("\n".join(launch.config_overrides))


def test_native_candidate_retains_selected_rates_and_transport(selected_launch) -> None:
    provider, launch, config = selected_launch
    candidate = launch.pricing_candidate
    identity = candidate.matching_config(config)
    assert identity is not None and identity.provider_name == "selected-provider"
    assert identity.harness == "codex-native" and identity.rates is not None
    assert identity.rates.input_per_million == 7
    provider.families["openai"] = replace(
        provider.families["openai"],
        pricing=ModelPricingConfig(input_per_million=70, output_per_million=110),
    )
    launch.config_overrides.clear()
    config["model"] = "another-fixture-model"
    assert candidate.matching_config(config) == identity
    assert identity.rates.output_per_million == 11
    assert "fixture-private-key" not in repr(candidate)
    assert "selected-provider" not in repr(candidate)
    assert "pricing" not in config


@pytest.mark.parametrize(
    ("path", "replacement"),
    [
        (("model_provider",), "managed-provider"),
        (("model_providers",), None),
        (("model_providers", "omnigent_provider"), None),
        (("model_providers", "omnigent_provider", "base_url"), "https://other.example.test/v1"),
        (("model_providers", "omnigent_provider", "auth"), None),
        (("model_providers", "omnigent_provider", "auth", "args"), ["-c", "printf %s changed"]),
        (("model_providers", "omnigent_provider", "env_key"), "ANOTHER_CREDENTIAL"),
        (("model_providers", "omnigent_provider", "http_headers"), {"Authorization": "other"}),
        (("model_providers", "omnigent_provider", "wire_api"), "chat"),
        (("model_providers", "omnigent_provider", "unexpected"), float("nan")),
    ],
)
def test_native_candidate_rejects_other_or_unreadable_authority(
    selected_launch, path: tuple[str, ...], replacement: object
) -> None:
    _, launch, config = selected_launch
    changed = copy.deepcopy(config)
    target = changed
    for segment in path[:-1]:
        target = target[segment]
    target[path[-1]] = replacement
    assert launch.pricing_candidate.matching_config(changed) is None
    assert launch.pricing_candidate.matching_config(config) is not None


@pytest.mark.parametrize("command", ["profile-auth auth-token", "printf %s", "printf %s ''"])
def test_native_dynamic_or_empty_helper_is_not_a_pricing_candidate(
    selected_launch, command: str
) -> None:
    provider, _, _ = selected_launch
    provider.families["openai"] = replace(
        provider.families["openai"], api_key=None, auth_command=command
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is None
    assert command in str(tomllib.loads("\n".join(launch.config_overrides)))


@pytest.mark.parametrize("overrides", [["model_provider='unknown'"], ["malformed override"]])
def test_native_unavailable_transport_metadata_keeps_the_launch_usable(
    selected_launch, overrides: list[str]
) -> None:
    provider, _, _ = selected_launch
    assert NativeCodexPricingCandidate.capture(provider, overrides) is None


@pytest.mark.parametrize("rate", [float("inf"), float("nan")])
def test_native_invalid_pricing_metadata_does_not_refuse_the_model_launch(
    selected_launch, rate: float
) -> None:
    provider, _, _ = selected_launch
    provider.families["openai"] = replace(
        provider.families["openai"],
        pricing=ModelPricingConfig(input_per_million=rate, output_per_million=11),
    )
    launch = native._codex_provider_launch(provider, "fixture-model")
    assert launch is not None and launch.pricing_candidate is None
    assert launch.model == "fixture-model" and launch.config_overrides


async def test_native_older_client_keeps_the_candidate_unconfirmed(
    selected_launch, tmp_path: Path
) -> None:
    _, launch, _ = selected_launch
    server = native.CodexNativeAppServer(
        codex_path=sys.executable,
        socket_path=tmp_path / "app.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        bridge_dir=tmp_path / "bridge",
        env={},
        config_overrides=launch.config_overrides,
        pricing_candidate=launch.pricing_candidate,
    )
    server.codex_cli_version = (0, 165, 0)
    server.connected_pricing_candidate = launch.pricing_candidate.identity
    client = SimpleNamespace(request=AsyncMock())
    await server._pin_effective_model_provider(client)
    assert server.connected_pricing_candidate is None
    client.request.assert_not_awaited()


@pytest.mark.parametrize("managed", [False, True])
async def test_native_startup_checks_the_owned_client_without_an_extra_probe(
    selected_launch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool
) -> None:
    _, launch, config = selected_launch
    monkeypatch.setattr(native, "_clean_codex_env", lambda: {"UNCHANGED": "fixture"})
    monkeypatch.setattr(native, "_configured_app_server_command", tuple)
    server = native.build_codex_native_server(
        socket_path=tmp_path / "app.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        model=launch.model,
        profile=launch.profile,
        bridge_dir=tmp_path / "bridge",
        codex_path=sys.executable,
        extra_config_overrides=launch.config_overrides,
        pricing_candidate=launch.pricing_candidate,
    )
    server.codex_cli_version = (0, 166, 0)
    config["model_provider"] = "managed-provider" if managed else "omnigent_provider"
    client = SimpleNamespace(request=AsyncMock(return_value={"result": {"config": config}}))
    await server._pin_effective_model_provider(client)
    assert client.request.await_count == 1
    assert server.env == {"UNCHANGED": "fixture"}
    assert (server.connected_pricing_candidate is None) is managed
    assert f'model_provider="{config["model_provider"]}"' in server.config_overrides
    assert server.pricing_candidate is launch.pricing_candidate
    # The same object may be started again after a disconnect; stale evidence cannot survive.
    client.request.return_value = {"result": {"config": {}}}
    await server._pin_effective_model_provider(client)
    assert server.connected_pricing_candidate is None
