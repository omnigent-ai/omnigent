"""Owned static model tables for routing, background titles and Pi compatibility.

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


@dataclass(frozen=True)
class StaticVoiceCatalogFallback:
    """A release-curated voice preset list with auditable ownership and provenance."""

    voices: tuple[tuple[str, str], ...]
    owner: str
    provenance: str
    discovery_gap: str


OPENAI_VOICE_TRANSCRIPTION = StaticModelFallback(
    model_ids=("gpt-live-transcribe", "gpt-4o-transcribe", "gpt-4o-mini-transcribe"),
    owner="Omnigent voice transcription",
    provenance="OpenAI Realtime transcription models",
    discovery_gap="the model listing does not identify supported transcription sessions",
)

OPENAI_VOICE_TRANSCRIPTION_MANUAL_ONLY = StaticModelFallback(
    model_ids=("gpt-live-transcribe",),
    owner="Omnigent voice transcription",
    provenance="OpenAI Realtime transcription models that require manual audio buffer commits",
    discovery_gap="the model listing does not advertise whether server_vad is supported",
)

OPENAI_VOICE_SYNTHESIS = StaticModelFallback(
    model_ids=("gpt-realtime-2.1-mini",),
    owner="Omnigent voice synthesis",
    provenance="OpenAI text-to-speech migration guide for Realtime audio models",
    discovery_gap="the model listing does not identify supported synthesis endpoints",
)

OPENAI_VOICE_LIVE = StaticModelFallback(
    model_ids=("gpt-realtime-2.1", "gpt-realtime-2.1-mini", "gpt-realtime"),
    owner="Omnigent voice conversation",
    provenance="OpenAI Realtime WebRTC full-duplex conversation models",
    discovery_gap="the model listing does not identify WebRTC realtime conversation sessions",
)

OPENAI_VOICE_LIVE_TRANSCRIPTION = StaticModelFallback(
    model_ids=("gpt-4o-mini-transcribe", "gpt-4o-transcribe"),
    owner="Omnigent voice conversation",
    provenance="OpenAI Realtime input transcription models compatible with server_vad",
    discovery_gap="the model listing does not advertise server_vad transcription compatibility",
)

OPENAI_VOICE_CATALOG = StaticVoiceCatalogFallback(
    voices=(
        ("coral", "Coral"),
        ("alloy", "Alloy"),
        ("ash", "Ash"),
        ("ballad", "Ballad"),
        ("echo", "Echo"),
        ("sage", "Sage"),
        ("shimmer", "Shimmer"),
        ("verse", "Verse"),
        ("marin", "Marin"),
        ("cedar", "Cedar"),
    ),
    owner="Omnigent voice synthesis and live conversation",
    provenance="OpenAI Realtime / Audio built-in voice names",
    discovery_gap="OpenAI exposes no API endpoint to list built-in voice names",
)

ELEVENLABS_VOICE_TRANSCRIPTION = StaticModelFallback(
    model_ids=("scribe_v3_live", "scribe_v2_realtime"),
    owner="Omnigent voice transcription",
    provenance="ElevenLabs Scribe Realtime streaming transcription models",
    discovery_gap="fallback presets used before or without live provider model discovery",
)

ELEVENLABS_VOICE_SYNTHESIS = StaticModelFallback(
    model_ids=(
        "eleven_flash_v2_5",
        "eleven_v4_turbo",
        "eleven_turbo_v2_5",
        "eleven_multilingual_v2",
    ),
    owner="Omnigent voice synthesis",
    provenance="ElevenLabs streaming text-to-speech models",
    discovery_gap="fallback presets used before or without live provider model discovery",
)

ELEVENLABS_VOICE_CATALOG = StaticVoiceCatalogFallback(
    voices=(
        ("EXAVITQu4vr4xnSDxMaL", "Sarah"),
        ("JBFqnCBsd6RMkjVDRZzb", "George"),
        ("N2lVS1w4EtoT3dr4eOWO", "Callum"),
        ("pNInz6obpgDQGcFmaJgB", "Adam"),
        ("Xb7hH8MSUJpSbSDYk0k2", "Alice"),
    ),
    owner="Omnigent voice synthesis",
    provenance="ElevenLabs default premade voice IDs",
    discovery_gap="fallback presets used when server config does not list account voices",
)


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
    model_ids=("gpt-6-astra", "gpt-6-2-astra"),
    owner="Pi model compatibility (omnigent.models.pi_model_compatibility)",
    provenance=(
        "OpenAI GPT-6 Astra upgrade guide (none/minimal unsupported; low..max); "
        "Databricks gateway 400 listing low, medium, high, xhigh, max"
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
