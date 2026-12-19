"""Model catalog behavior for ``kind: foundry`` (Microsoft Foundry) providers."""

from __future__ import annotations

from omnigent.models.model_catalog import (
    _listing_for_provider,
    _provider_from_entry,
    model_configuration_source,
)
from omnigent.onboarding.provider_config import ProviderEntry, load_providers


def _foundry_entry() -> ProviderEntry:
    return load_providers(
        {
            "providers": {
                "foundry": {
                    "kind": "foundry",
                    "resource": "team-foundry",
                    "anthropic": {
                        "models": {
                            "default": "claude-sonnet-5-5",
                            "sonnet": "claude-sonnet-5-5",
                            "opus": "claude-opus-5-5",
                        }
                    },
                }
            }
        }
    )["foundry"]


def test_foundry_lists_configured_deployments_without_network() -> None:
    """Foundry has no Claude models API, so the listing is the configured deployments."""
    provider = _provider_from_entry(_foundry_entry(), "claude-native")

    listing = _listing_for_provider(provider, transport=None)

    assert provider.kind == "foundry"
    assert provider.api_key is None
    assert [model.id for model in listing.models] == ["claude-sonnet-5-5", "claude-opus-5-5"]
    assert {model.family for model in listing.models} == {"claude"}
    assert listing.source == "static"
    assert listing.verified is False


def test_foundry_source_names_the_resource_host() -> None:
    """Composer metadata labels the connection without any credential."""
    provider = _provider_from_entry(_foundry_entry(), "claude-native")

    assert model_configuration_source(provider) == {
        "kind": "foundry",
        "label": "Microsoft Foundry",
        "name": "foundry",
        "host": "team-foundry.services.ai.azure.com",
    }
