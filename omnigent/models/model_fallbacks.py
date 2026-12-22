"""Owned static model tables for routing, background titles, context windows and Pi compatibility.

Pre-launch picker listings carry no static stand-ins anymore — the live
harness probes (see ``omnigent.host.connect``) are their source of truth.
What remains here is the router's operational data: rankings, arm menus,
probed exclusions that no discovery API can provide, plus the economy-tier
arms background session-title generation pins per harness family.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StaticModelFallback:
    """A release-curated model list with auditable ownership and provenance."""

    model_ids: tuple[str, ...]
    owner: str
    provenance: str
    discovery_gap: str


# The gateway catalog does not yet describe whether thinking can be disabled.
PI_ANTHROPIC_THINKING_REQUIRED = StaticModelFallback(
    model_ids=("claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-1"),
    owner="Pi model compatibility (omnigent.models.pi_model_compatibility)",
    provenance="Measured Databricks Anthropic endpoints rejecting thinking.type.disabled",
    discovery_gap="model listings advertise reasoning but not the supported thinking levels",
)


# Reasoning-only GPT models: ``none``/``minimal`` are rejected with a 400, and
# ``xhigh``/``max`` are accepted. Pi sends ``none`` for its ``off`` level unless
# the model entry marks it unsupported.
PI_GPT_NO_NONE_EFFORT = StaticModelFallback(
    model_ids=("gpt-6-astra", "gpt-6-2-astra", "gpt-6-1-sol"),
    owner="Pi model compatibility (omnigent.models.pi_model_compatibility)",
    provenance=(
        "OpenAI GPT-6 Astra upgrade guide (none/minimal unsupported; low..max); "
        "Databricks gateway 400s for Astra and GPT-6.1 Sol listing low through max"
    ),
    discovery_gap="model listings advertise reasoning but not the supported effort levels",
)


# Custom providers do not inherit Pi's built-in per-model compatibility flags.
# On Pi upgrades, refresh adaptive/budget entries from pi-ai/dist/providers/data/anthropic.json.
# Keep the thinking-required list above limited to gateway-verified restrictions.
PI_ANTHROPIC_ADAPTIVE_THINKING = StaticModelFallback(
    model_ids=(
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-fable-5-1",
        "claude-fable-5",
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-opus-5",
        "claude-sonnet-4-6",
        "claude-sonnet-5",
    ),
    owner="Pi model compatibility (omnigent.models.pi_model_compatibility)",
    provenance="Pi 1.0.4 Anthropic catalog forceAdaptiveThinking entries",
    discovery_gap="gateway model listings do not advertise adaptive versus budget thinking",
)


PI_ANTHROPIC_BUDGET_THINKING = StaticModelFallback(
    model_ids=("claude-haiku-4-5", "claude-opus-4-5", "claude-sonnet-4-5"),
    owner="Pi model compatibility (omnigent.models.pi_model_compatibility)",
    provenance="Pi 1.0.4 Anthropic catalog reasoning entries without forceAdaptiveThinking",
    discovery_gap="gateway model listings do not advertise adaptive versus budget thinking",
)


# ── Antigravity-native gateway ──────────────────────────────────────────────

# agy runs its tool loop only for Google model ids it knows, and Google still
# names these versions with a ``-preview`` suffix that served endpoints drop.
AGY_GOOGLE_PREVIEW_MODELS = StaticModelFallback(
    model_ids=(
        "gemini-3-flash-preview",
        "gemini-3.1-flash-lite-preview",
        "gemini-3.1-pro-preview",
    ),
    owner="Antigravity-native gateway (omnigent.harnesses.antigravity_native.gateway)",
    provenance="Google Antigravity CLI 1.5.25 model ids for the served Gemini versions",
    discovery_gap="Databricks model listings carry no Google preview-name alias",
)


# ── Smart Routing ───────────────────────────────────────────────────────────
#
# The router's static tables. A live per-session catalog wins wherever one is
# in reach (``omnigent.server.smart_routing.fetch_runner_models``) and a
# deployment's ``routing.*`` settings override each table wholesale; these are
# what a router that can reach neither falls back to.

_SMART_ROUTING_FALLBACKS: dict[str, StaticModelFallback] = {
    "claude_ladder": StaticModelFallback(
        model_ids=(
            "system.ai.claude-haiku-4-5",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-sonnet-5",
            "system.ai.claude-opus-4-8",
        ),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="Unity Catalog Claude model services, cheapest → most powerful",
        discovery_gap=(
            "the router picks before a session's live model catalog is reachable, "
            "and a gateway listing ranks models by neither cost nor capability"
        ),
    ),
    "gpt_ladder": StaticModelFallback(
        model_ids=(
            "system.ai.gpt-5-4-nano",
            "system.ai.gpt-5-4-mini",
            "system.ai.gpt-5-4",
            "system.ai.gpt-5-5",
        ),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="Unity Catalog GPT model services, cheapest → most powerful",
        discovery_gap=(
            "the router picks before a session's live model catalog is reachable, "
            "and a gateway listing ranks models by neither cost nor capability"
        ),
    ),
    "pi_ladder": StaticModelFallback(
        model_ids=(
            "system.ai.gpt-5-4-nano",
            "system.ai.claude-haiku-4-5",
            "system.ai.gpt-5-4-mini",
            "system.ai.claude-sonnet-4-6",
            "system.ai.claude-sonnet-5",
            "system.ai.gpt-5-4",
            "system.ai.gpt-5-5",
            "system.ai.claude-opus-4-8",
        ),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="the Claude and GPT ladders interleaved by cost, for multi-model pi",
        discovery_gap=(
            "the router picks before a session's live model catalog is reachable, "
            "and a gateway listing ranks models by neither cost nor capability"
        ),
    ),
    "current_generation_gpt": StaticModelFallback(
        model_ids=(
            "system.ai.glm-5-2",
            "system.ai.gpt-5-6-luna",
            "system.ai.gpt-5-6-sol",
        ),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="the external router's own current arms, offered so a pick keeps its endpoint",
        discovery_gap=(
            "the router picks before a session's live model catalog is reachable, "
            "and a gateway listing ranks models by neither cost nor capability"
        ),
    ),
    "task_v1_claude_arms": StaticModelFallback(
        model_ids=("claude-opus-4-8", "claude-sonnet-5"),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="the task_v1 router's Claude arm menu, which it requires in full",
        discovery_gap="the router's arm menu is part of its request contract, not a catalog",
    ),
    "task_v1_codex_arms": StaticModelFallback(
        model_ids=("glm-5-2", "gpt-5-6-sol", "gpt-5-6-luna"),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="the task_v1 router's codex arm menu, which it requires in full",
        discovery_gap="the router's arm menu is part of its request contract, not a catalog",
    ),
    "family_fallbacks": StaticModelFallback(
        model_ids=("claude-sonnet-5", "gpt-5-6-luna"),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="one arm per family (claude, gpt), both frozen members of the task_v1 menus",
        discovery_gap="a workspace that serves no endpoint for the picked arm needs a pinned one",
    ),
    "pi_excluded": StaticModelFallback(
        model_ids=(
            "system.ai.claude-haiku-4-5",
            "system.ai.gpt-5-5",
            "system.ai.gpt-5-5-pro",
            "system.ai.gpt-5-6-luna",
            "system.ai.gpt-5-6-terra",
            "system.ai.gpt-5-6-sol",
        ),
        owner="Smart Routing (omnigent.server.smart_routing)",
        provenance="probed: pi's own gateway 400s on each of these",
        discovery_gap="a gateway listing advertises these without pi's request-shape limits",
    ),
    "codex_native_excluded": StaticModelFallback(
        model_ids=("databricks-gpt-5-4-nano", "system.ai.databricks-gpt-5-4-nano"),
        owner="Native Codex Smart Routing",
        provenance="the model rejects native tool_search input with invalid_request_error",
        discovery_gap="model availability listings omit native tool-search compatibility",
    ),
    "codex_catalog_clone_source": StaticModelFallback(
        model_ids=("gpt-5.6-luna",),
        owner="Codex extended catalog (omnigent.inner.codex_executor)",
        provenance="codex's own bundled catalog slug for the cheapest current arm",
        discovery_gap="codex's bundled catalog carries no entry for a gateway-only arm to clone",
    ),
}

#: Claude serving endpoints the router ranks, cheapest → most powerful.
SMART_ROUTING_CLAUDE_LADDER = _SMART_ROUTING_FALLBACKS["claude_ladder"].model_ids

#: GPT serving endpoints the router ranks, cheapest → most powerful.
SMART_ROUTING_GPT_LADDER = _SMART_ROUTING_FALLBACKS["gpt_ladder"].model_ids

#: Both ladders interleaved by cost, for the multi-model pi harness.
SMART_ROUTING_PI_LADDER = _SMART_ROUTING_FALLBACKS["pi_ladder"].model_ids

#: The router's own current gpt-family arms (GLM included), offered as
#: candidates so a routed arm resolves to its own endpoint.
SMART_ROUTING_CURRENT_GENERATION_GPT = _SMART_ROUTING_FALLBACKS["current_generation_gpt"].model_ids

#: The ``task_v1`` router's Claude arm menu, most powerful first.
SMART_ROUTING_TASK_V1_CLAUDE_ARMS = _SMART_ROUTING_FALLBACKS["task_v1_claude_arms"].model_ids

#: The ``task_v1`` router's codex arm menu.
SMART_ROUTING_TASK_V1_CODEX_ARMS = _SMART_ROUTING_FALLBACKS["task_v1_codex_arms"].model_ids

#: One fixed fallback arm per family, ordered ``(claude, gpt)``.
SMART_ROUTING_FAMILY_FALLBACKS = _SMART_ROUTING_FALLBACKS["family_fallbacks"].model_ids

#: Models pi's own gateway rejects, so the router may not pick them under pi.
SMART_ROUTING_PI_EXCLUDED = _SMART_ROUTING_FALLBACKS["pi_excluded"].model_ids

#: Models incompatible with native Codex's deferred tool-search requests and history.
SMART_ROUTING_CODEX_NATIVE_EXCLUDED = _SMART_ROUTING_FALLBACKS["codex_native_excluded"].model_ids

#: The codex catalog entry a gateway-only arm is cloned from.
CODEX_CATALOG_CLONE_SOURCE_SLUG = _SMART_ROUTING_FALLBACKS["codex_catalog_clone_source"].model_ids[
    0
]

# ── Context windows ─────────────────────────────────────────────────────────
#
# Windows for model families no catalog describes yet, keyed by size in tokens.
# Each id also covers its same-version variants (``<id>-<suffix>``).
_CONTEXT_WINDOW_FALLBACKS: dict[int, StaticModelFallback] = {
    1_048_576: StaticModelFallback(
        model_ids=("gemini-4-carbon",),
        owner="Context window resolution (omnigent.llms.context_window)",
        provenance="Google's published 1,048,576-token input limit for Gemini 4 Carbon",
        discovery_gap="neither the model catalog nor litellm lists Gemini 4 Carbon",
    ),
}

#: ``(model family id, context window in tokens)`` pairs for uncatalogued models.
STATIC_CONTEXT_WINDOWS: tuple[tuple[str, int], ...] = tuple(
    (model_id, window)
    for window, fallback in _CONTEXT_WINDOW_FALLBACKS.items()
    for model_id in fallback.model_ids
)

#: Cheapest current arm per CLI family for background session titles. Title
#: calls are tiny (<=64 output tokens, no tools, low effort), so they always
#: run on the family's cheapest arm regardless of the session's model.
_BACKGROUND_TITLE_FALLBACKS: dict[str, StaticModelFallback] = {
    "claude": StaticModelFallback(
        model_ids=("haiku",),
        owner="Background session titles (omnigent.runner.background_titles.service)",
        provenance=(
            "claude's bare family alias resolves to the cheapest current Haiku "
            "on Anthropic-direct and AI-Gateway paths alike"
        ),
        discovery_gap=(
            "a background title never consults the session's live model catalog, "
            "and no discovery API ranks arms by cost"
        ),
    ),
    "codex": StaticModelFallback(
        model_ids=("gpt-5.6-luna",),
        owner="Background session titles (omnigent.runner.background_titles.service)",
        provenance=(
            "codex's own dotted catalog slug for its cheapest current arm — the "
            "gateway's hyphenated spelling 400s on codex's backend"
        ),
        discovery_gap=(
            "a background title never consults the session's live model catalog, "
            "and no discovery API ranks arms by cost"
        ),
    ),
}

#: The claude-family arm background session titles pin.
BACKGROUND_TITLE_CLAUDE_ECONOMY_MODEL = _BACKGROUND_TITLE_FALLBACKS["claude"].model_ids[0]

#: The codex-family arm background session titles pin.
BACKGROUND_TITLE_CODEX_ECONOMY_MODEL = _BACKGROUND_TITLE_FALLBACKS["codex"].model_ids[0]
