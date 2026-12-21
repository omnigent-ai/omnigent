"""Host-local, credential-free qualification of Nexus Auto inference bindings."""

from __future__ import annotations

from omnigent.errors import OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.inference_config import (
    binding_for_harness,
    load_runtime_inference_config,
    resolve_bound_model,
    resolve_bound_provider,
)
from omnigent.onboarding.provider_config import (
    FamilyConfig,
    default_provider_for_harness,
    wire_api_for_harness,
)

NEXUS_AUTO_MODEL = "auto"
NEXUS_AUTO_HARNESSES = ("codex-native", "pi-native")
NEXUS_ENDPOINT = "https://api.fireworks.ai/inference/v1"


def nexus_auto_family(config: dict[str, object], harness: str) -> FamilyConfig | None:
    """Inspect the effective binding without resolving authentication commands."""
    harness = canonicalize_harness(harness) or harness
    harness = {"codex": "codex-native", "pi": "pi-native"}.get(harness, harness)
    if harness not in NEXUS_AUTO_HARNESSES:
        return None
    try:
        bound = binding_for_harness(config, harness) is not None
        provider = (
            resolve_bound_provider(config, harness)
            if bound
            else default_provider_for_harness(config, harness)
        )
        if provider is None:
            return None
        if harness == "pi-native" and "anthropic" in provider.families:
            return None
        family = provider.families.get("openai")
        if family is None or (family.base_url or "").rstrip("/") != NEXUS_ENDPOINT:
            return None
        default = family.resolve_model_tier(family.default_model) if family.default_model else None
        if default != NEXUS_AUTO_MODEL:
            return None
        if bound and resolve_bound_model(config, harness, default) != default:
            return None
        wire = wire_api_for_harness(family, harness)
        allowed = (None, "responses") if harness == "codex-native" else (None, "responses", "chat")
        return family if wire in allowed else None
    except (OmnigentError, ValueError, TypeError, OSError):
        return None


def host_nexus_auto_map() -> dict[str, bool] | None:
    """Report only capabilities, never provider configuration or credentials."""
    try:
        config = load_runtime_inference_config()
        reported = {
            harness: nexus_auto_family(config, harness) is not None
            for harness in NEXUS_AUTO_HARNESSES
        }
        return reported if any(reported.values()) else None
    except (OmnigentError, ValueError, TypeError, OSError):
        return None


def nexus_auto_family_for_spec(spec: object, harness: str) -> FamilyConfig | None:
    """Respect spec authentication and profile pins before ambient defaults."""
    from omnigent.spec.types import ProviderAuth

    config = load_runtime_inference_config()
    auth = getattr(spec, "auth", None)
    binding = binding_for_harness(config, harness)
    if binding is not None:
        if auth is not None and (
            not isinstance(auth, ProviderAuth) or auth.name != binding.provider
        ):
            return None
    elif isinstance(auth, ProviderAuth):
        config = {**config, "inference": {"harnesses": {harness: {"provider": auth.name}}}}
    elif auth is not None or getattr(spec, "databricks_profile", None):
        return None
    return nexus_auto_family(config, harness)
