"""Host-local, credential-free qualification of Nexus Auto inference bindings."""

from __future__ import annotations

from collections.abc import Mapping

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


def canonical_nexus_harness(harness: str) -> str:
    """Fold native aliases onto the candidate ids Nexus Auto can launch."""
    canonical = canonicalize_harness(harness) or harness
    return {"codex": "codex-native", "pi": "pi-native"}.get(canonical, canonical)


def nexus_auto_family(config: dict[str, object], harness: str) -> FamilyConfig | None:
    """Inspect the effective binding without resolving authentication commands."""
    harness = canonical_nexus_harness(harness)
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
    """Report every candidate's qualification, never provider config or credentials.

    Returns ``None`` only when the configuration cannot be read. A readable
    config reports each candidate explicitly so a disqualifying provider change
    replaces a previously published capability.
    """
    try:
        config = load_runtime_inference_config()
        return {
            harness: nexus_auto_family(config, harness) is not None
            for harness in NEXUS_AUTO_HARNESSES
        }
    except (OmnigentError, ValueError, TypeError, OSError):
        return None


def nexus_auto_family_for_spec(
    spec: object,
    harness: str,
    *,
    config: dict[str, object] | None = None,
) -> FamilyConfig | None:
    """Respect the spec's executor binding before ambient provider defaults."""
    from omnigent.spec.types import ProviderAuth

    harness = canonical_nexus_harness(harness)
    config = load_runtime_inference_config() if config is None else config
    executor = getattr(spec, "executor", None)
    auth = getattr(executor, "auth", None) if executor is not None else None
    config_map = getattr(executor, "config", None) if executor is not None else None
    profile = getattr(executor, "profile", None) if executor is not None else None
    if profile is None and isinstance(config_map, Mapping):
        profile = config_map.get("profile")
    connection = getattr(executor, "connection", None) if executor is not None else None
    model = getattr(executor, "model", None) if executor is not None else None
    if profile or connection:
        return None
    if isinstance(model, str) and model:
        from omnigent.models.model_override import is_databricks_model_id

        if is_databricks_model_id(model):
            return None
    binding = binding_for_harness(config, harness)
    if binding is not None:
        if auth is not None and (
            not isinstance(auth, ProviderAuth) or auth.name != binding.provider
        ):
            return None
    elif isinstance(auth, ProviderAuth):
        inference = config.get("inference")
        existing = dict(inference) if isinstance(inference, Mapping) else {}
        harnesses = existing.get("harnesses")
        bound = dict(harnesses) if isinstance(harnesses, Mapping) else {}
        bound[harness] = {"provider": auth.name}
        config = {**config, "inference": {**existing, "harnesses": bound}}
    elif auth is not None:
        return None
    return nexus_auto_family(config, harness)


def spec_nexus_model_pin(spec: object | None) -> str | None:
    """Return a model the spec pins, or ``None`` when the binding decides it."""
    executor = getattr(spec, "executor", None) if spec is not None else None
    model = getattr(executor, "model", None) if executor is not None else None
    if isinstance(model, str) and model and model != NEXUS_AUTO_MODEL:
        return model
    return None
