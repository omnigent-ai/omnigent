"""Provider-aware Nexus Auto routing for native harnesses.

Nexus Auto chooses the downstream model after Omnigent chooses a compatible
harness. Routing here therefore returns the exact ``auto`` model id; it never
reads credentials or substitutes a concrete Nexus model.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

_logger = logging.getLogger(__name__)

NEXUS_AUTO_MODEL = "auto"
NEXUS_BASE_URL = "https://api.fireworks.ai/inference/v1"
NEXUS_NATIVE_HARNESSES: tuple[str, ...] = ("codex-native", "pi-native")


def _is_nexus_auto_provider(entry: Any) -> bool:  # type: ignore[explicit-any]  # ProviderEntry-shaped
    """Identify a Nexus default without resolving or exposing credentials."""
    if entry is None or entry.kind not in ("key", "nexus") or entry.name != "nexus":
        return False
    family = entry.families.get("openai")
    return (
        family is not None
        and family.base_url == NEXUS_BASE_URL
        and family.default_model == NEXUS_AUTO_MODEL
    )


def nexus_auto_harnesses(
    installed: Sequence[str],
    *,
    config: Mapping[str, Any] | None = None,  # type: ignore[explicit-any]  # parsed config
) -> tuple[str, ...]:
    """Return installed native harnesses whose default provider is Nexus Auto.

    Readiness and binary checks stay with the caller. A provider with no
    resolvable credential can still qualify here because credential resolution
    happens at harness launch on the execution host.
    """
    from omnigent.inference_config import load_runtime_inference_config
    from omnigent.onboarding.provider_config import default_provider_for_harness

    runtime_config = load_runtime_inference_config(dict(config) if config is not None else None)
    eligible: list[str] = []
    for harness in NEXUS_NATIVE_HARNESSES:
        if harness not in installed:
            continue
        try:
            provider = default_provider_for_harness(runtime_config, harness)
        except Exception:  # noqa: BLE001 - invalid defaults stay non-Nexus and fail later
            _logger.debug("routing: could not read Nexus default for %s", harness, exc_info=True)
            continue
        if _is_nexus_auto_provider(provider):
            eligible.append(harness)
    return tuple(eligible)


def nexus_launch_model(model_override: str | None) -> str | None:
    """Use Nexus Auto when unset; never rewrite an explicit override."""
    return model_override or NEXUS_AUTO_MODEL
