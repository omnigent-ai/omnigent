"""Deterministic model enumeration for sub-agent model awareness.

Backs the ``sys_list_models`` runner builtin: for each sub-agent worker
of an orchestrator's spec (plus the orchestrator brain itself), resolve
the model provider the spawn/launch paths would actually use — the same
precedence as :func:`omnigent.runtime.workflow._resolve_provider_for_build`
followed by the legacy auth fallthrough the spawn-env builders apply —
and enumerate that provider's live model listing. The resolved provider
*kind* is also what the ``sys_session_send`` dispatch gate consults for
canonical→gateway-local model-id normalization
(:func:`omnigent.models.model_override.normalize_model_for_provider`).

Enumeration is deterministic per provider kind:

- ``databricks`` → ``GET <workspace>/api/2.0/serving-endpoints`` with a
  token minted from the profile (source ``"gateway"``).
- ``key`` with the ``anthropic`` family → ``GET <base_url>/v1/models``
  with ``x-api-key`` headers (source ``"anthropic-api"``).
- ``key`` (openai family) / ``gateway`` / ``local`` →
  ``GET <base_url>/v1/models`` with a bearer token (source
  ``"openai-compatible"``).
- ``subscription`` → live CLI discovery for Cursor; curated static aliases for
  CLIs without a listing API (source ``"static"``, ``verified: false``).
- ``cli-config`` → native Claude/Codex shared probe catalogs or Kiro CLI
  discovery (source ``"cli"``) when available, otherwise an empty static
  listing. Credentials are resolved by the CLI at launch.
- anything unresolvable → source ``"none"`` with an explanatory note,
  which doubles as a dead-worker preflight signal.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, cast
from urllib.parse import urlsplit

import click
import httpx
from cachetools import TTLCache

from omnigent._platform import default_shell_argv
from omnigent.harness_aliases import canonicalize_harness
from omnigent.llms.anthropic_model_metadata import parse_anthropic_model_metadata
from omnigent.llms.ollama_model_metadata import (
    looks_like_ollama_show,
    parse_ollama_model_metadata,
)
from omnigent.models.model_metadata import (
    ModelCapability,
    ModelCostTier,
    ModelIntent,
    ModelMetadata,
    ModelWireAPI,
)
from omnigent.models.model_override import (
    is_codex_compatible_model,
    is_databricks_model_id,
    model_family_mismatch,
)
from omnigent.models.model_resolver import (
    ModelResolution,
    ModelResolutionError,
    ModelResolutionRequest,
    resolve_model,
)
from omnigent.models.pi_model_compatibility import unsupported_in_pi
from omnigent.onboarding.provider_config import (
    ANTHROPIC_FAMILY,
    BEDROCK_KIND,
    CLI_CONFIG_KIND,
    DATABRICKS_KIND,
    KEY_KIND,
    OPENAI_FAMILY,
    SUBSCRIPTION_KIND,
    ProviderEntry,
)
from omnigent.runtime.credentials.databricks import resolve_databricks_workspace
from omnigent.util.json_types import JsonObject as _JsonObject

if TYPE_CHECKING:
    from omnigent.onboarding.providers import ModelInfo
    from omnigent.spec.types import AgentSpec

_logger = logging.getLogger(__name__)

# Sentinel kind for "no usable provider resolved" rows.
NONE_KIND = "none"

# ~5 min: provider listings change rarely; a turn that fans out many
# dispatches should never re-fetch per call.
_CATALOG_TTL_S = 300.0
_HTTP_TIMEOUT_S = 10.0
_AUTH_COMMAND_TIMEOUT_S = 15.0

# Header version the Anthropic models API requires (same value as
# ``omnigent/llms/adapters/anthropic.py``).
_ANTHROPIC_API_VERSION = "2023-06-01"

# Name tokens that mark a Databricks serving endpoint as an LLM when the
# endpoint carries no usable ``task`` field.
_LLM_NAME_TOKENS = ("claude", "gpt", "codex", "gemini", "llama", "qwen", "kimi")

# Chat-capable endpoint tasks ("llm/v1/chat"); embeddings/rerankers don't match.
_LLM_TASK_TOKENS = ("chat", "completion")

# DATABRICKS-PATCH(model-services-scoped-listing): scope + page the Unity
# Catalog model-services listing. Mirrors
# ``databricks_model_discovery._MODEL_SERVICES_PARENT`` /
# ``_MODEL_SERVICES_MAX_RESULTS`` — including the parameter *name*, so both
# callers of this endpoint ask for a page size the API actually honors.
_MODEL_SERVICES_PARENT = "schemas/system.ai"
_MODEL_SERVICES_MAX_RESULTS = 100
_MODEL_SERVICES_MAX_PAGES = 100

_ProviderHarness: TypeAlias = Literal[
    "claude-sdk",
    "codex",
    "pi",
    "openai-agents-sdk",
    "antigravity",
    "kimi",
    "qwen",
    "acp",
]

# Harness spellings -> the workflow harness whose provider resolution they
# share; SDK-backed natives resolve via their sibling (the resolve_native_* rule).
_PROVIDER_RESOLUTION_HARNESS: dict[str, _ProviderHarness] = {
    "claude-sdk": "claude-sdk",
    "claude_sdk": "claude-sdk",
    "claude": "claude-sdk",
    "claude-native": "claude-sdk",
    "native-claude": "claude-sdk",
    "codex": "codex",
    "codex-native": "codex",
    "native-codex": "codex",
    "pi": "pi",
    "pi-native": "pi",
    "native-pi": "pi",
    "openai-agents": "openai-agents-sdk",
    "openai-agents-sdk": "openai-agents-sdk",
    "agents_sdk": "openai-agents-sdk",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "google-antigravity": "antigravity",
    # Kimi Code CLI is multi-provider; it shares no resolution path with an
    # existing harness. The identity entry keeps callers that iterate this
    # map (e.g. ``list_models_for_worker``) finding the harness so they
    # don't fall through to a noisy "unknown harness" branch.
    "kimi": "kimi",
    "kimi-code": "kimi",
    # Native Kimi TUI harness shares the multi-provider kimi resolution path.
    "kimi-native": "kimi",
    # Generic ACP (and its acp:<slug> ids, canonicalized before lookup) is
    # family-agnostic like kimi; the curated picker reads every family's
    # models: map from the resolved entry (see acp_curated_models).
    "acp": "acp",
    "qwen": "qwen",
    # The native agy TUI bridge resolves its provider via the SDK sibling,
    # mirroring the claude-native -> claude-sdk rule above.
    "antigravity-native": "antigravity",
    "native-antigravity": "antigravity",
    "agy-native": "antigravity",
    "native-agy": "antigravity",
}

# cursor-agent always routes through its own stored login — there is no
# omnigent-side provider config for it to resolve (or fail), so resolution
# short-circuits to a subscription-style readout instead of reporting the
# harness as having "no model-provider resolution".
_CURSOR_HARNESSES: frozenset[str] = frozenset({"cursor", "cursor-native", "native-cursor"})

# devin authenticates through its own ``devin auth login`` (Omnigent stores no
# Devin credential), so — like cursor-agent — the CLI is the authority on which
# models the account may use and the listing is a live CLI probe, not a
# provider-config lookup.
_DEVIN_HARNESSES: frozenset[str] = frozenset({"devin-native", "native-devin"})

# These native launches own their provider selection rather than sharing an SDK
# resolver. OpenCode alone also consumes an explicit inference binding.
_NATIVE_CLI_CATALOGS: dict[str, str] = {
    "opencode-native": "opencode",
    "hermes-native": "hermes",
    "kiro-native": "kiro-cli",
}

# SDK harnesses whose CLI-login launch shares a native model-probe catalog.
_SDK_PROBE_CLI: dict[str, str] = {"claude-sdk": "claude", "claude_sdk": "claude", "codex": "codex"}

# Preferred inline family per single-family harness (pi consumes both).
_KEY_AUTH_FAMILY: dict[str, str] = {
    "claude-sdk": ANTHROPIC_FAMILY,
    "codex": OPENAI_FAMILY,
    "openai-agents-sdk": OPENAI_FAMILY,
    "antigravity": OPENAI_FAMILY,
    "qwen": OPENAI_FAMILY,
    "opencode-native": OPENAI_FAMILY,
}

# Multi-family providers (pi): anthropic first, matching _apply_provider_to_pi.
_FAMILY_PREFERENCE = (ANTHROPIC_FAMILY, OPENAI_FAMILY)


@dataclass(frozen=True)
class ModelEntry:
    """One model a worker can run.

    :param id: Provider-local model id, e.g.
        ``"databricks-claude-sonnet-4-6"`` or ``"gpt-5.4-mini"``.
    :param family: Vendor family token — ``"claude"``, ``"openai"``, or
        ``"other"``.
    :param metadata: Provider-neutral capabilities and limits. Metadata fields
        remain unknown when the listing API reports only a model id.
    """

    id: str
    family: str
    metadata: ModelMetadata = field(default_factory=ModelMetadata)

    @property
    def context_window(self) -> int | None:
        """Return the normalized context window for compatibility callers."""
        return self.metadata.context_window


@dataclass(frozen=True)
class ModelListing:
    """A worker's enumerated model list plus its provenance.

    :param source: Where the list came from — ``"gateway"``,
        ``"openai-compatible"``, ``"anthropic-api"``, ``"cli"``,
        ``"static"``, or ``"none"``.
    :param verified: ``True`` when the list was fetched live from the
        provider; ``False`` for static/curated or empty listings.
    :param models: The enumerated models, e.g.
        ``(ModelEntry(id="databricks-gpt-5-4", family="openai"),)``.
    :param note: Human-readable provenance / failure explanation.
    """

    source: str
    verified: bool
    models: tuple[ModelEntry, ...]
    note: str


@dataclass(frozen=True)
class ResolvedModelProvider:
    """The model provider a worker's spawn/launch path would route through.

    :param kind: Provider kind — ``"key"`` / ``"gateway"`` / ``"local"``
        / ``"subscription"`` / ``"databricks"`` / ``"cli-config"`` from
        the provider config layer, or ``"none"`` when no usable provider
        resolved.
    :param family: ``"anthropic"`` / ``"openai"`` for inline-family
        kinds, else ``None``.
    :param profile: Databricks profile for ``kind="databricks"``, e.g.
        ``"my-profile"``; ``None`` falls back to the ``[DEFAULT]`` section.
    :param base_url: Endpoint base URL for inline-family kinds, e.g.
        ``"https://openrouter.ai/api/v1"``.
    :param api_key: Resolved static credential for inline-family kinds.
        Never serialized into tool output.
    :param auth_command: Shell command printing a bearer token, for
        providers configured with a dynamic credential.
    :param cli: CLI whose login or configuration owns provider routing for
        ``kind="subscription"`` or ``kind="cli-config"``.
    :param model_provider: Codex config.toml provider id for ``kind="cli-config"``.
    :param detail: Non-secret descriptor of how the provider resolved,
        e.g. ``"provider 'openrouter'"`` — used in listing notes.
    """

    kind: str
    family: str | None = None
    profile: str | None = None
    base_url: str | None = None
    api_key: str | None = None
    auth_command: str | None = None
    cli: str | None = None
    model_provider: str | None = None
    detail: str = ""


def _model_configuration_host(base_url: str) -> str | None:
    """Extract a host without carrying URL userinfo into browser metadata."""
    try:
        parsed = urlsplit(base_url if "://" in base_url else f"//{base_url}")
        if not parsed.hostname:
            return None
        hostname = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    return f"{hostname}:{port}" if port is not None else hostname


def model_configuration_source(
    provider: ResolvedModelProvider, *, harness: str | None = None
) -> dict[str, str] | None:
    """Return non-secret coordinates describing how a model is reached."""
    if provider.kind == NONE_KIND:
        return None

    # Native Claude deliberately ignores legacy api_key auth and uses its own
    # CLI login. Named key providers still route through the configured key.
    if (
        harness in {"claude-native", "native-claude"}
        and provider.kind == KEY_KIND
        and provider.detail == "api_key auth"
    ):
        return {"kind": SUBSCRIPTION_KIND, "label": "Subscription", "name": "claude"}

    source: dict[str, str] = {"kind": provider.kind}
    if provider.kind == SUBSCRIPTION_KIND:
        source.update(label="Subscription", name=provider.cli or "CLI login")
    elif provider.kind == DATABRICKS_KIND:
        source.update(label="Workspace", name=provider.profile or "DEFAULT")
    elif provider.kind in {"gateway", "local"}:
        source["label"] = "AI Gateway" if provider.kind == "gateway" else "Local"
        name = provider.detail.removeprefix("provider '").removesuffix("'")
        if name:
            source["name"] = name
    elif provider.kind == CLI_CONFIG_KIND:
        source.update(label="CLI config", name=provider.detail or provider.cli or "Codex")
    elif provider.kind == BEDROCK_KIND:
        source["label"] = "Bedrock"
        name = provider.detail.removeprefix("provider '").removesuffix("'")
        if name:
            source["name"] = name
    else:
        source["label"] = "API key"
        name = provider.family or provider.detail.removeprefix("provider '").removesuffix("'")
        if name:
            source["name"] = name
    if provider.base_url and (host := _model_configuration_host(provider.base_url)):
        source["host"] = host
    return source


def is_direct_openai_provider(provider: ResolvedModelProvider) -> bool:
    """Return whether *provider* targets OpenAI's canonical models API."""
    if provider.family != OPENAI_FAMILY or not provider.base_url:
        return False
    from omnigent.onboarding.configure_models import default_base_url_for_family

    canonical = default_base_url_for_family(OPENAI_FAMILY)
    return _models_url(provider.base_url).lower() == _models_url(canonical).lower()


# Unfiltered listings keyed by provider identity. TTLCache is not thread-safe
# and enumeration runs via asyncio.to_thread, so accesses lock; the HTTP fetch
# stays outside it (duplicate fetches are benign, corruption is not).
_listing_cache: TTLCache[tuple[str, ...], ModelListing] = TTLCache(maxsize=64, ttl=_CATALOG_TTL_S)
_listing_cache_lock = threading.Lock()


def _credential_fingerprint(provider: ResolvedModelProvider) -> str:
    """Non-secret identity of the provider's credential for cache keying.

    Two providers sharing kind + base_url but holding different
    credentials may see different listings, so the cache key must carry
    credential identity without ever storing the secret itself.

    :param provider: The resolved provider descriptor.
    :returns: A sha256-prefix hex digest of the resolved credential (or
        ``auth_command`` string), e.g. ``"9f86d081884c7d65"``; ``""``
        when the provider carries no inline credential.
    """
    if provider.api_key:
        material = f"key:{provider.api_key}"
    elif provider.auth_command:
        material = f"cmd:{provider.auth_command}"
    else:
        return ""
    return hashlib.sha256(material.encode()).hexdigest()[:16]


def _listing_cache_key(provider: ResolvedModelProvider) -> tuple[str, ...]:
    """Cache identity for one provider's unfiltered listing.

    Carries the full provider coordinates — kind, family, profile,
    base URL, CLI, the non-secret ``detail`` (provider name), and a
    credential fingerprint — so distinct providers never replay each
    other's listings.

    :param provider: The resolved provider descriptor.
    :returns: A hashable tuple of non-secret identity strings.
    """
    return (
        provider.kind,
        provider.family or "",
        provider.profile or "",
        provider.base_url or "",
        provider.cli or "",
        provider.detail,
        _credential_fingerprint(provider),
    )


def clear_model_catalog_cache() -> None:
    """Drop every cached provider listing.

    Listings are cached per provider identity for
    :data:`_CATALOG_TTL_S`; call this after reconfiguring providers (or
    between tests) to force a fresh fetch.
    """
    with _listing_cache_lock:
        _listing_cache.clear()


def model_family_token(model_id: str) -> str:
    """Tag a model id with the harness family that can serve it.

    Shares the token rule with
    :func:`omnigent.models.model_override.model_family_mismatch`: Claude ids
    contain ``"claude"``; the ``"openai"`` token covers every
    codex-compatible id (gpt/codex plus the GLM and Kimi families, which
    serve on the same Responses wire).

    :param model_id: Model id, e.g. ``"databricks-claude-opus-4-8"``.
    :returns: ``"claude"``, ``"openai"``, or ``"other"``.
    """
    if "claude" in model_id.lower():
        return "claude"
    if is_codex_compatible_model(model_id):
        return "openai"
    return "other"


def catalog_model_entries(provider_name: str) -> tuple[ModelEntry, ...]:
    """Load provider chat models as normalized resolver candidates.

    The upstream MLflow catalog is fetched and cached by
    :func:`omnigent.onboarding.providers.get_chat_models`. This adapter keeps
    provider discovery separate from selection while preserving catalog order
    as the resolver's deterministic tie-breaker.

    :param provider_name: MLflow catalog provider, e.g. ``"openai"`` or
        ``"databricks"``.
    :returns: Normalized model entries, newest/preferred catalog entries first.
    """
    from omnigent.onboarding.providers import get_chat_models

    models = get_chat_models(provider_name)
    cost_tiers = _catalog_cost_tiers(models)
    entries: list[ModelEntry] = []
    for index, model in enumerate(models):
        supported: set[ModelCapability] = set()
        unsupported: set[ModelCapability] = set()
        for capability, value in (
            (ModelCapability.TOOL_USE, model.supports_function_calling),
            (ModelCapability.REASONING, model.supports_reasoning),
            (ModelCapability.VISION, model.supports_vision),
            (ModelCapability.STRUCTURED_OUTPUT, model.supports_structured_output),
        ):
            if value is True:
                supported.add(capability)
            elif value is False:
                unsupported.add(capability)
        entries.append(
            ModelEntry(
                id=model.name,
                family=model_family_token(model.name),
                metadata=ModelMetadata(
                    supported_capabilities=frozenset(supported),
                    unsupported_capabilities=frozenset(unsupported),
                    context_window=model.max_input_tokens,
                    max_output_tokens=model.max_output_tokens,
                    cost_tier=cost_tiers.get(index),
                ),
            )
        )
    return tuple(entries)


def resolve_catalog_model(
    provider_name: str,
    *,
    intent: ModelIntent = ModelIntent.DEFAULT,
    configured_default: str | None = None,
    family: str | None = None,
) -> ModelResolution:
    """Resolve a model from the live bundled provider catalog.

    Default intent preserves the onboarding provider's general-purpose model
    policy after family and gateway-routing constraints are applied. Other
    intents continue to rank all compatible catalog candidates by metadata.

    :param provider_name: MLflow catalog provider name.
    :param intent: Stable selection intent.
    :param configured_default: Optional provider-configured model. It is
        represented as a candidate in *family* so provider configuration keeps
        precedence even when the remote catalog has not learned the id yet.
    :param family: Optional normalized catalog family (``"claude"`` /
        ``"openai"`` / ``"other"``).
    :returns: The resolver result with source and normalized metadata.
    :raises ModelResolutionError: When no compatible catalog model exists.
    """
    from omnigent.onboarding.providers import default_chat_model

    models = list(catalog_model_entries(provider_name))
    if provider_name.lower() == "databricks":
        models = [model for model in models if model.id.lower().startswith("databricks-")]

    if configured_default is None and intent == ModelIntent.DEFAULT:
        compatible_ids = {model.id for model in models if family is None or model.family == family}
        preferred_default = default_chat_model(
            provider_name,
            allowed_models=compatible_ids,
        )
        if preferred_default is not None and (
            family is None or model_family_token(preferred_default) == family
        ):
            configured_default = preferred_default

    if configured_default is not None and all(model.id != configured_default for model in models):
        models.insert(
            0,
            ModelEntry(
                id=configured_default,
                family=family or model_family_token(configured_default),
            ),
        )
    try:
        return resolve_model(
            ModelResolutionRequest(
                intent=intent,
                configured_default=configured_default,
                allowed_families=(frozenset({family}) if family is not None else frozenset()),
            ),
            models,
        )
    except ModelResolutionError as exc:
        family_detail = f" for family {family!r}" if family is not None else ""
        raise ModelResolutionError(
            f"no compatible model resolved from provider {provider_name!r}{family_detail}; "
            "configure an explicit model or retry when catalog discovery is available"
        ) from exc


def _catalog_cost_tiers(models: list[ModelInfo]) -> dict[int, ModelCostTier]:
    """Assign provider-relative thirds from reported token prices."""
    priced: list[tuple[int, float]] = []
    for index, model in enumerate(models):
        input_price = getattr(model, "input_price", None)
        output_price = getattr(model, "output_price", None)
        if isinstance(input_price, (int, float)) and isinstance(output_price, (int, float)):
            priced.append((index, float(input_price) + float(output_price)))
    distinct = sorted({price for _, price in priced})
    if not distinct:
        return {}
    if len(distinct) == 1:
        return {index: ModelCostTier.STANDARD for index, _ in priced}
    tiers: dict[int, ModelCostTier] = {}
    price_rank = {price: rank / (len(distinct) - 1) for rank, price in enumerate(distinct)}
    for index, price in priced:
        percentile = price_rank[price]
        if percentile <= 1 / 3:
            tiers[index] = ModelCostTier.ECONOMY
        elif percentile >= 2 / 3:
            tiers[index] = ModelCostTier.PREMIUM
        else:
            tiers[index] = ModelCostTier.STANDARD
    return tiers


def spec_harness(spec: object) -> str | None:
    """Resolve the declared harness for a (sub-)agent spec.

    Mirrors the runner's harness derivation
    (``executor.config["harness"]`` falling back to ``executor.type``)
    with defensive attribute access so structural spec stubs degrade to
    ``None`` instead of raising.

    :param spec: An :class:`AgentSpec` (or structural equivalent).
    :returns: Harness id, e.g. ``"codex-native"``, or ``None``.
    """
    executor = getattr(spec, "executor", None)
    if executor is None:
        return None
    config = getattr(executor, "config", None)
    harness = config.get("harness") if isinstance(config, dict) else None
    if isinstance(harness, str) and harness:
        return harness
    executor_type = getattr(executor, "type", None)
    return executor_type if isinstance(executor_type, str) and executor_type else None


def resolve_model_provider(spec: object, harness: str | None) -> ResolvedModelProvider:
    """Resolve the model provider a worker's launch path would use.

    Total by contract: callers (the dispatch gate and ``sys_list_models``)
    must never crash on a malformed spec or broken provider config, so
    any resolution failure collapses to ``kind="none"`` — the gate then
    passes the model through unchanged and the tool reports the failure.

    :param spec: The worker's (sub-)agent spec.
    :param harness: The worker's harness id, e.g. ``"claude-native"``.
    :returns: A :class:`ResolvedModelProvider`; ``kind="none"`` when the
        provider cannot be determined.
    """
    try:
        return _resolve_model_provider_unsafe(spec, harness)
    except Exception as exc:
        from omnigent.errors import OmnigentError

        _logger.debug("model provider resolution failed for harness %r", harness, exc_info=True)
        # OmnigentError text is this codebase's own (secret-free); anything
        # else is redacted to its type name — raw detail stays at DEBUG.
        reason = str(exc) if isinstance(exc, OmnigentError) else type(exc).__name__
        return ResolvedModelProvider(
            kind=NONE_KIND, detail=f"provider resolution failed: {reason}"
        )


def _resolve_model_provider_unsafe(spec: object, harness: str | None) -> ResolvedModelProvider:
    """Resolve the provider, propagating failures to the catch-all wrapper.

    Step 1 reuses :func:`~omnigent.runtime.workflow._resolve_provider_for_build`
    verbatim (the precedence the spawn-env builders and native launch
    paths share). Step 2 mirrors the builders' PER-HARNESS legacy
    fallthrough (see :func:`_provider_from_legacy_auth`) — the builders
    diverge in which legacy auth fields they actually consume.

    :param spec: The worker's (sub-)agent spec.
    :param harness: The worker's harness id, e.g. ``"pi"``.
    :returns: A :class:`ResolvedModelProvider`.
    """
    # Imported lazily; workflow.py imports broadly and this module is
    # consumed from the runner's dispatch path.
    from omnigent.runtime.workflow import _resolve_provider_for_build

    canonical_harness = canonicalize_harness(harness) or harness
    cli = _NATIVE_CLI_CATALOGS.get(canonical_harness or "")
    if cli is not None:
        return _native_cli_provider(cast("AgentSpec", spec), canonical_harness or "", cli)
    if (canonical_harness or "") in _CURSOR_HARNESSES:
        return ResolvedModelProvider(
            kind=SUBSCRIPTION_KIND, cli="cursor-agent", detail="cursor-agent CLI login"
        )
    if (harness or "") in _DEVIN_HARNESSES:
        return ResolvedModelProvider(kind=SUBSCRIPTION_KIND, cli="devin", detail="devin CLI login")

    harness_type = _PROVIDER_RESOLUTION_HARNESS.get(canonical_harness or "")
    if harness_type is None:
        return ResolvedModelProvider(
            kind=NONE_KIND,
            detail=f"harness {harness or 'unknown'!r} has no model-provider resolution",
        )

    agent_spec = cast("AgentSpec", spec)
    entry = (
        _acp_provider_entry(agent_spec)
        if harness_type == "acp"
        else _resolve_provider_for_build(
            agent_spec, harness_type=harness_type, actual_harness=harness
        )
    )
    provider = (
        _provider_from_entry(entry, harness_type)
        if entry is not None
        else _provider_from_legacy_auth(agent_spec, harness_type)
    )
    # Managed settings own routing over a global ``auth:`` (as in
    # ``resolve_native_claude_config``); a subscription label would strip gateway ids.
    from_global_auth = (
        provider.detail == "databricks auth"
        and agent_spec.executor.auth is None
        and not (agent_spec.executor.profile or agent_spec.executor.config.get("profile"))
    )
    if canonical_harness in ("claude-native", "native-claude") and (
        provider.kind == SUBSCRIPTION_KIND
        or (entry is None and (provider.kind == NONE_KIND or from_global_auth))
    ):
        from omnigent.onboarding.ambient import claude_managed_gateway_routes

        base_url = claude_managed_gateway_routes()
        if base_url:
            return ResolvedModelProvider(
                kind=CLI_CONFIG_KIND,
                cli="claude",
                base_url=base_url,
                detail="Claude Code managed settings",
            )
    return provider


def _native_cli_provider(spec: AgentSpec, harness: str, cli: str) -> ResolvedModelProvider:
    """Describe CLI-owned routing, preserving OpenCode's authoritative binding."""
    if harness == "opencode-native":
        from omnigent.inference_config import (
            load_runtime_inference_config,
            resolve_bound_model,
            resolve_bound_provider,
        )

        config = load_runtime_inference_config()
        entry = resolve_bound_provider(config, harness, spec.executor.auth)
        if entry is not None:
            family = entry.family(OPENAI_FAMILY)
            if family is None or not resolve_bound_model(config, harness, spec.executor.model):
                return ResolvedModelProvider(
                    kind=NONE_KIND,
                    detail="OpenCode requires an OpenAI-compatible provider and a default model",
                )
            if family.wire_api == "responses":
                return ResolvedModelProvider(
                    kind=NONE_KIND,
                    detail="OpenCode's configured gateway must support the chat wire API",
                )
            return _provider_from_entry(entry, harness)
    # OpenCode's optional profile/managed gateway and the other CLIs' providers
    # resolve at launch. Unrelated global SDK defaults are not launch evidence.
    return ResolvedModelProvider(
        kind=CLI_CONFIG_KIND, cli=cli, detail=f"{cli} native CLI configuration"
    )


def _provider_from_legacy_auth(
    spec: AgentSpec, harness_type: _ProviderHarness
) -> ResolvedModelProvider:
    """Mirror the per-harness legacy fallthrough of ``_build_*_spawn_env``.

    The builders diverge: claude-sdk consumes spec/global ``auth:``
    blocks AND legacy profiles; openai-agents consumes ``auth:`` blocks
    and ``config["profile"]``; codex and pi consume ONLY
    ``config["profile"]`` plus the ``databricks-*`` model prefix — their
    builders never read ``auth:`` blocks, so reporting one as usable
    would list models the spawned child cannot actually reach.

    :param spec: The worker's (sub-)agent spec.
    :param harness_type: The workflow harness type, e.g. ``"codex"``.
    :returns: A :class:`ResolvedModelProvider`.
    """
    if harness_type == "claude-sdk":
        return _legacy_claude_sdk_provider(spec)
    if harness_type == "acp":
        # The generic-ACP spawn builder consumes no legacy auth/profile fields
        # at all -- the vendor CLI owns its auth. Curation comes from named
        # providers (spec/global ``providers:``), not the legacy fields.
        return _legacy_acp_provider(spec)
    if harness_type in ("openai-agents-sdk", "antigravity"):
        # Both resolve spec/global ``auth:`` api-key blocks via this branch.
        # NB: the antigravity spawn-env builder (unlike openai-agents) ignores
        # ``config["profile"]`` — it's Gemini-native with no Databricks/gateway
        # path — so for a profile-only antigravity spec this readout can
        # over-report; api-key (and Vertex) specs resolve correctly.
        return _legacy_openai_agents_provider(spec)
    return _legacy_profile_only_provider(spec, harness_type)


def _databricks_prefix_provider(spec: AgentSpec) -> ResolvedModelProvider | None:
    """Map a Databricks model id to the runner-env-profile gateway.

    Mirrors the builders' shared model-prefix heuristic; the native
    launch paths read the same ``DATABRICKS_CONFIG_PROFILE`` fallback.

    :param spec: The worker's (sub-)agent spec.
    :returns: A databricks provider, or ``None`` when the model carries no
        legacy Databricks or Unity Catalog model prefix.
    """
    model = spec.executor.model
    if isinstance(model, str) and is_databricks_model_id(model):
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND,
            profile=os.environ.get("DATABRICKS_CONFIG_PROFILE"),
            detail="Databricks model prefix",
        )
    return None


def _legacy_claude_sdk_provider(spec: AgentSpec) -> ResolvedModelProvider:
    """Mirror ``_build_claude_sdk_spawn_env``'s legacy auth branch.

    Spec ``auth:`` (databricks / api_key) → legacy profile
    (``config["profile"]`` first, matching the builder's read order) →
    global ``auth:`` → ``databricks-*`` model prefix → none. The
    api_key path routes via ``apiKeyHelper`` to the vendor API, so
    ``auth.base_url`` is NOT consumed — listings use the vendor default.

    :param spec: The worker's (sub-)agent spec.
    :returns: A :class:`ResolvedModelProvider`.
    """
    from omnigent.onboarding.configure_models import default_base_url_for_family
    from omnigent.runtime.workflow import _load_global_auth
    from omnigent.spec.types import ApiKeyAuth, DatabricksAuth

    auth = spec.executor.auth
    legacy_profile = spec.executor.config.get("profile") or spec.executor.profile
    if auth is None and not legacy_profile:
        auth = _load_global_auth()
    if isinstance(auth, DatabricksAuth):
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=auth.profile or None, detail="databricks auth"
        )
    if isinstance(auth, ApiKeyAuth) and auth.api_key:
        return ResolvedModelProvider(
            kind=KEY_KIND,
            family=ANTHROPIC_FAMILY,
            base_url=default_base_url_for_family(ANTHROPIC_FAMILY),
            api_key=auth.api_key,
            detail="api_key auth",
        )
    if legacy_profile:
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=str(legacy_profile), detail="spec profile"
        )
    prefix = _databricks_prefix_provider(spec)
    if prefix is not None:
        return prefix
    return ResolvedModelProvider(kind=NONE_KIND, detail="no model provider configured")


def _legacy_openai_agents_provider(spec: AgentSpec) -> ResolvedModelProvider:
    """Mirror ``_build_openai_agents_sdk_spawn_env``'s legacy auth branch.

    Spec ``auth:`` (api_key with its base_url / databricks) → global
    ``auth:`` (only when the spec declares no auth or legacy profile) →
    ``config["profile"]`` → ``databricks-*`` model prefix → none.

    :param spec: The worker's (sub-)agent spec.
    :returns: A :class:`ResolvedModelProvider`.
    """
    from omnigent.onboarding.configure_models import default_base_url_for_family
    from omnigent.runtime.workflow import _load_global_auth
    from omnigent.spec.types import ApiKeyAuth, DatabricksAuth

    spec_auth = spec.executor.auth
    auth = spec_auth if isinstance(spec_auth, (ApiKeyAuth, DatabricksAuth)) else None
    has_legacy_profile = bool(spec.executor.profile or spec.executor.config.get("profile"))
    if auth is None and not has_legacy_profile:
        auth = _load_global_auth()
    if isinstance(auth, ApiKeyAuth) and auth.api_key:
        return ResolvedModelProvider(
            kind=KEY_KIND,
            family=OPENAI_FAMILY,
            base_url=auth.base_url or default_base_url_for_family(OPENAI_FAMILY),
            api_key=auth.api_key,
            detail="api_key auth",
        )
    if isinstance(auth, DatabricksAuth):
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=auth.profile or None, detail="databricks auth"
        )
    profile = spec.executor.config.get("profile")
    if profile:
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=str(profile), detail="spec profile"
        )
    prefix = _databricks_prefix_provider(spec)
    if prefix is not None:
        return prefix
    return ResolvedModelProvider(kind=NONE_KIND, detail="no model provider configured")


def _legacy_profile_only_provider(
    spec: AgentSpec, harness_type: _ProviderHarness
) -> ResolvedModelProvider:
    """Mirror the codex / pi builders' legacy branch (profile + prefix only).

    ``_build_codex_spawn_env`` / ``_build_pi_spawn_env`` never read
    ``auth:`` blocks or ``executor.profile`` — only ``config["profile"]``
    and the ``databricks-*`` model prefix route anywhere.

    :param spec: The worker's (sub-)agent spec.
    :param harness_type: The workflow harness type, e.g. ``"codex"``.
    :returns: A :class:`ResolvedModelProvider`.
    """
    profile = spec.executor.config.get("profile")
    if profile:
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=str(profile), detail="spec profile"
        )
    prefix = _databricks_prefix_provider(spec)
    if prefix is not None:
        return prefix
    if spec.executor.auth is not None or spec.executor.profile:
        return ResolvedModelProvider(
            kind=NONE_KIND,
            detail=(
                f"the {harness_type} spawn path does not consume legacy auth:/profile "
                "fields; configure a 'providers:' entry instead"
            ),
        )
    return ResolvedModelProvider(kind=NONE_KIND, detail="no model provider configured")


def _legacy_acp_provider(spec: AgentSpec) -> ResolvedModelProvider:
    """Mirror the ACP builder's legacy branch: it consumes nothing legacy.

    ``_build_acp_spawn_env`` never reads ``auth:`` blocks, ``executor.profile``,
    ``config["profile"]``, or the ``databricks-*`` model prefix — the vendor
    CLI owns its auth, so curation of the picker comes from named providers
    (the ``providers:`` block), not from legacy fields.

    :param spec: The worker's (sub-)agent spec.
    :returns: A ``"none"`` provider naming the right config surface.
    """
    if spec.executor.auth is not None or spec.executor.profile:
        return ResolvedModelProvider(
            kind=NONE_KIND,
            detail=(
                "the acp spawn path does not consume legacy auth:/profile "
                "fields; configure a 'providers:' entry instead"
            ),
        )
    return ResolvedModelProvider(kind=NONE_KIND, detail="no model provider configured")


def _acp_launch_model(spec: AgentSpec) -> str | None:
    """The model an ACP worker launches with, mirroring the spawn builder.

    :param spec: The worker's (sub-)agent spec.
    :returns: The spec model, else the embedded/configured agent's model,
        else the explicitly selected provider's default. Uncurated sessions
        retain the legacy filtering of inherited Databricks spec models.
    """
    model = getattr(spec.executor, "model", None)
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
    )

    config = load_runtime_inference_config()
    harness = str(spec.executor.config.get("harness") or "acp")
    if binding_for_harness(config, harness) is not None:
        return resolve_bound_model(config, harness, model)
    if isinstance(model, str) and model:
        if not model.startswith(("databricks-", "databricks/")) or acp_curated_models(spec):
            return model
    # Imported lazily: the onboarding config read should stay off the
    # listing hot path (mirrors the cursor builder's own lazy read).
    from omnigent.onboarding.acp_auth import acp_agents, resolve_acp_agent

    cfg = getattr(spec.executor, "config", None)
    if isinstance(cfg, dict) and "acp_agent" in cfg:
        embedded = cfg.get("acp_agent")
        embedded_model = embedded.get("model") if isinstance(embedded, dict) else None
        if isinstance(embedded_model, str) and embedded_model:
            return embedded_model
    else:
        raw_harness = str(cfg.get("harness") or "") if isinstance(cfg, dict) else ""
        slug = raw_harness.split(":", 1)[1] if raw_harness.startswith("acp:") else ""
        agent = resolve_acp_agent(slug) if slug else None
        if agent is None:
            agents = acp_agents()
            agent = agents[0] if agents else None
        if agent is not None and agent.model:
            return agent.model
    entry = _acp_provider_entry(spec)
    if entry is not None:
        return _acp_provider_default(entry) or next(iter(acp_curated_models(spec)), None)
    return None


def _acp_provider_entry(spec: AgentSpec) -> ProviderEntry | None:
    """Resolve only a provider explicitly selected for this ACP agent.

    :param spec: The worker's agent spec.
    :returns: The named provider, or ``None`` when the vendor owns its config.
    :raises OmnigentError: If the explicitly selected provider cannot be resolved.
    """
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inference_config import load_runtime_inference_config, resolve_bound_provider
    from omnigent.runtime.workflow import _resolve_provider_for_build
    from omnigent.spec.types import ProviderAuth

    bound = resolve_bound_provider(
        load_runtime_inference_config(),
        str(spec.executor.config.get("harness") or "acp"),
        spec.executor.auth,
    )
    if bound is not None:
        return bound

    if not isinstance(spec.executor.auth, ProviderAuth):
        return None
    try:
        return _resolve_provider_for_build(spec, harness_type=cast(Any, "acp"))
    except OmnigentError:
        raise
    except Exception as exc:
        raise OmnigentError(
            f"Cannot resolve ACP provider {spec.executor.auth.name!r}. "
            "Check the provider configuration.",
            code=ErrorCode.INTERNAL_ERROR,
        ) from exc


def _acp_provider_default(entry: ProviderEntry) -> str | None:
    """Return the first configured provider default with tier aliases resolved.

    :param entry: The provider explicitly selected for an ACP agent.
    :returns: The concrete default model id, or ``None``.
    """
    for family in entry.families.values():
        if family.default_model:
            return family.resolve_model_tier(family.default_model)
    return None


def acp_curated_models(spec: object) -> tuple[str, ...]:
    """Curated model shortlist for a generic-ACP worker's picker.

    Only an explicitly selected ``executor.auth`` provider supplies models.
    Its default leads, followed by the family ``models:`` values in config
    order, deduplicated after resolving aliases. Session overrides and ACP
    agent defaults never expand or reorder the deployment's configured set.
    Credentials are not consulted: the vendor CLI authenticates itself.

    :param spec: The worker's (sub-)agent spec.
    :returns: At least two distinct configured model ids, provider default
        first; empty for unbound, unconfigured, or default-only providers.
    :raises OmnigentError: If an explicitly selected provider cannot be resolved.
    """
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    agent_spec = cast("AgentSpec", spec)
    binding = binding_for_harness(
        load_runtime_inference_config(),
        str(agent_spec.executor.config.get("harness") or "acp"),
    )
    entry = _acp_provider_entry(agent_spec)
    if binding is not None and binding.model_allowlist is not None:
        return binding.model_allowlist
    if entry is None:
        return ()
    default = _acp_provider_default(entry)
    models = [default] if default else []
    models.extend(
        family.resolve_model_tier(model_id)
        for family in entry.families.values()
        for model_id in family.models.values()
        if model_id
    )
    curated = tuple(dict.fromkeys(models))
    return curated if len(curated) > 1 else ()


def validate_acp_model(spec: object, model: str | None) -> None:
    """Reject a requested model outside the ACP agent's configured shortlist.

    :param spec: The worker's (sub-)agent spec.
    :param model: Requested model id, or ``None`` to reset to the default.
    :raises OmnigentError: If the provider cannot be resolved or excludes the model.
    """
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
        resolve_bound_model,
    )

    agent_spec = cast("AgentSpec", spec)
    config = load_runtime_inference_config()
    harness = str(agent_spec.executor.config.get("harness") or "acp")
    if binding_for_harness(config, harness) is not None:
        _acp_provider_entry(agent_spec)
        resolve_bound_model(config, harness, model)
        return

    curated = acp_curated_models(spec)
    if model is not None and curated and model not in curated:
        raise OmnigentError(
            f"Model {model!r} is not in this ACP agent's configured model list. "
            "Choose a listed model or add it to the provider's models configuration.",
            code=ErrorCode.INVALID_INPUT,
        )


def _provider_from_entry(entry: ProviderEntry, harness_type: str) -> ResolvedModelProvider:
    """Map a resolved :class:`ProviderEntry` to a provider descriptor.

    :param entry: The provider entry resolved for the worker.
    :param harness_type: The workflow harness type, e.g. ``"codex"``.
    :returns: A :class:`ResolvedModelProvider`; ``kind="none"`` when an
        inline-family provider has no usable family for the harness.
    """
    from omnigent.errors import OmnigentError

    if entry.kind == DATABRICKS_KIND:
        return ResolvedModelProvider(
            kind=DATABRICKS_KIND, profile=entry.profile, detail=f"provider {entry.name!r}"
        )
    if entry.kind == SUBSCRIPTION_KIND:
        return ResolvedModelProvider(
            kind=SUBSCRIPTION_KIND, cli=entry.cli, detail=f"provider {entry.name!r}"
        )
    if entry.kind == CLI_CONFIG_KIND:
        # The provider table (base_url + credential) lives in the CLI's own
        # config file and the CLI resolves it at launch — there is nothing
        # to resolve statically here, so the entry is usable as-is. Falling
        # through to the inline-family loop would misreport it as "no
        # resolvable credentials" (cli-config entries carry no families).
        return ResolvedModelProvider(
            kind=CLI_CONFIG_KIND,
            cli=entry.cli,
            model_provider=entry.model_provider,
            detail=(
                f"provider {entry.name!r} (codex config.toml model provider "
                f"{entry.model_provider!r})"
            ),
        )
    # Inline-family kinds: single-family harnesses get exactly their family;
    # pi and generic acp take the first whose credential resolves, anthropic
    # preferred (acp vendors own their routing, so no single key family exists).
    if harness_type in ("pi", "acp"):
        preferred = None
    else:
        preferred = _KEY_AUTH_FAMILY[harness_type]
    candidates = (preferred,) if preferred is not None else _FAMILY_PREFERENCE
    for family_name in candidates:
        try:
            family = entry.family(family_name)
        except OmnigentError:
            # Credential unset/unresolvable: skip (the pi optional-family rule).
            continue
        if family is None:
            continue
        return ResolvedModelProvider(
            kind=entry.kind,
            family=family_name,
            base_url=family.base_url,
            api_key=family.api_key,
            auth_command=family.auth_command,
            detail=f"provider {entry.name!r}",
        )
    return ResolvedModelProvider(
        kind=NONE_KIND,
        detail=(
            f"provider {entry.name!r} configures no family with resolvable "
            f"credentials for this harness"
        ),
    )


def list_models_for_worker(
    spec: object,
    harness: str | None,
    *,
    transport: httpx.BaseTransport | None = None,
) -> ModelListing:
    """Enumerate the models one worker can run, family-filtered.

    Resolves the worker's provider, fetches (or replays from the TTL
    cache) its unfiltered model listing, then applies the harness's
    family rule from :func:`~omnigent.models.model_override.model_family_mismatch`
    — claude harnesses keep Claude ids, codex harnesses keep GPT ids,
    pi keeps everything. Curated generic ACP workers return their configured
    shortlist without resolving credentials or querying the gateway.

    :param spec: The worker's (sub-)agent spec.
    :param harness: The worker's harness id, e.g. ``"codex-native"``.
    :param transport: Optional httpx transport override so tests mock at
        the HTTP boundary; ``None`` uses the default transport.
    :returns: The worker's :class:`ModelListing`.
    """
    if canonicalize_harness(harness) == "acp":
        curated = acp_curated_models(spec)
        if curated:
            return ModelListing(
                source="static",
                verified=False,
                models=tuple(
                    ModelEntry(id=model_id, family=model_family_token(model_id))
                    for model_id in curated
                ),
                note="Configured ACP provider model shortlist; vendor CLI owns authentication.",
            )
    provider = resolve_model_provider(spec, harness)
    if provider.kind == DATABRICKS_KIND:
        uc_key = ("uc", *_listing_cache_key(provider))
        with _listing_cache_lock:
            uc_listing = cast(ModelListing | None, _listing_cache.get(uc_key))
        if uc_listing is None:
            try:
                uc_listing = _fetch_databricks_uc_listing(provider, transport=transport)
                with _listing_cache_lock:
                    _listing_cache[uc_key] = uc_listing
            except (httpx.HTTPError, OSError):
                _logger.debug(
                    "UC model listing failed for Databricks provider, falling back",
                    exc_info=True,
                )
        listing = (
            _with_custom_serving_endpoints(uc_listing, provider, transport=transport)
            if uc_listing is not None
            else _listing_for_provider(provider, transport=transport)
        )
    else:
        listing = _listing_for_provider(provider, transport=transport)
    canonical_harness = (harness or "").lower().replace("-", "").replace("_", "")
    if (
        provider.kind == CLI_CONFIG_KIND
        and provider.cli == "codex"
        and canonical_harness not in {"codexnative", "nativecodex"}
    ):
        listing = _probed_through_wrapper(listing)
    if canonical_harness in {"pi", "pinative", "nativepi"}:
        listing = replace(
            listing,
            models=tuple(
                model for model in listing.models if not unsupported_in_pi(model.id.lower())
            ),
        )
    if harness is None:
        return listing
    from omnigent.inference_config import binding_for_harness, load_runtime_inference_config

    binding = binding_for_harness(load_runtime_inference_config(), harness)
    if binding is not None:
        if binding.model_allowlist is None:
            return listing
        by_id = {model.id: model for model in listing.models}
        return replace(
            listing,
            models=tuple(by_id[mid] for mid in binding.model_allowlist if mid in by_id),
        )
    if not listing.models:
        listing = _cli_login_probe_listing(spec, harness, provider) or listing
    filtered = tuple(m for m in listing.models if model_family_mismatch(harness, m.id) is None)
    return replace(listing, models=filtered)


def catalog_for_spec(
    spec: object,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, _JsonObject]:
    """Build the full ``sys_list_models`` payload for an agent spec.

    One row per declared sub-agent, keyed by sub-agent name, plus a
    ``"self"`` row for the calling agent's own (brain) harness. Failures
    are isolated per worker: one broken provider yields a ``"none"`` row
    with the failure in its note and never hides the other workers.

    :param spec: The calling agent's spec (sub-agents enumerated from
        ``spec.sub_agents``).
    :param transport: Optional httpx transport override for tests.
    :returns: Mapping of worker name → row dict with ``source`` /
        ``verified`` / ``models`` / ``note`` keys.
    """
    rows: dict[str, _JsonObject] = {}
    for sub in getattr(spec, "sub_agents", None) or []:
        name = getattr(sub, "name", None)
        if not isinstance(name, str) or not name:
            continue
        rows[name] = _worker_row(sub, transport=transport)
    rows["self"] = _worker_row(spec, transport=transport)
    return rows


def _worker_row(
    spec: object,
    *,
    transport: httpx.BaseTransport | None,
) -> _JsonObject:
    """Build one worker's catalog row, never raising.

    :param spec: The worker's (sub-)agent spec.
    :param transport: Optional httpx transport override for tests.
    :returns: Row dict with ``source`` / ``verified`` / ``models`` /
        ``note`` keys.
    """
    harness = spec_harness(spec)
    try:
        listing = list_models_for_worker(spec, harness, transport=transport)
    except Exception as exc:
        _logger.debug("worker model enumeration failed", exc_info=True)
        listing = ModelListing(
            source=NONE_KIND,
            verified=False,
            models=(),
            note=f"model enumeration failed: {_redacted_failure_reason(exc)}",
        )
    return _listing_payload(listing)


def _listing_payload(listing: ModelListing) -> _JsonObject:
    """Serialize a :class:`ModelListing` into the tool's JSON row shape.

    :param listing: The listing to serialize.
    :returns: Row dict; ``context_window`` appears only when known.
    """
    models: list[_JsonObject] = []
    for entry in listing.models:
        row: _JsonObject = {"id": entry.id, "family": entry.family}
        metadata = entry.metadata
        if metadata.context_window is not None:
            row["context_window"] = metadata.context_window
        if metadata.max_output_tokens is not None:
            row["max_output_tokens"] = metadata.max_output_tokens
        capabilities = {
            capability.value: supported
            for supported, values in (
                (True, metadata.supported_capabilities),
                (False, metadata.unsupported_capabilities),
            )
            for capability in sorted(values, key=lambda value: value.value)
        }
        if capabilities:
            row["capabilities"] = capabilities
        if metadata.cost_tier is not None:
            row["cost_tier"] = metadata.cost_tier.value
        if metadata.wire_apis:
            row["wire_apis"] = sorted(wire_api.value for wire_api in metadata.wire_apis)
        if metadata.reasoning is not None:
            row["reasoning"] = {
                "modes": sorted(mode.value for mode in metadata.reasoning.modes),
                "efforts": sorted(metadata.reasoning.efforts),
            }
        models.append(row)
    payload: _JsonObject = {
        "source": listing.source,
        "verified": listing.verified,
        "models": models,
        "note": listing.note,
    }
    return payload


def _redacted_failure_reason(exc: Exception) -> str:
    """Map an enumeration failure to a secret-free note category.

    Raw exception text can embed secrets — ``CalledProcessError`` /
    ``TimeoutExpired`` stringify the full ``auth_command`` — and the
    note flows into ``sys_list_models`` output (LLM-visible, persisted
    in the transcript). Callers log the raw exception at DEBUG.

    :param exc: The enumeration failure.
    :returns: A redacted human-readable category, e.g.
        ``"listing endpoint returned HTTP 503"``.
    """
    if isinstance(exc, subprocess.TimeoutExpired):
        return "provider auth command timed out"
    if isinstance(exc, subprocess.SubprocessError):
        return "provider auth command failed"
    if isinstance(exc, click.ClickException):
        return exc.message
    if isinstance(exc, httpx.HTTPStatusError):
        return f"listing endpoint returned HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return "listing endpoint unreachable"
    if isinstance(exc, json.JSONDecodeError):
        return "listing endpoint returned malformed JSON"
    if isinstance(exc, ValueError):
        # The remaining ValueErrors are this module's own static,
        # secret-free messages (no credential / no base_url / empty token).
        return str(exc)
    if isinstance(exc, OSError):
        return "provider credentials or network unavailable"
    return type(exc).__name__


def listing_for_provider(provider: ResolvedModelProvider) -> ModelListing:
    """Enumerate one provider's model listing (cached, failures not cached).

    The public face of :func:`_listing_for_provider` for callers that already
    hold a :class:`ResolvedModelProvider` — e.g. a harness executor asking
    what its gateway transport serves — rather than an agent spec.

    :param provider: The resolved provider descriptor.
    :returns: The provider's :class:`ModelListing`; ``verified`` is ``False``
        with a ``note`` when the fetch failed.
    """
    return _listing_for_provider(provider, transport=None)


def _listing_for_provider(
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """Enumerate (or replay from cache) one provider's unfiltered listing.

    Live fetches are cached for :data:`_CATALOG_TTL_S` keyed by provider
    identity; failures are returned (not cached) so a transient outage
    retries on the next call.

    :param provider: The resolved provider descriptor.
    :param transport: Optional httpx transport override for tests.
    :returns: The provider's :class:`ModelListing`.
    """
    if provider.kind == NONE_KIND:
        return ModelListing(
            source=NONE_KIND,
            verified=False,
            models=(),
            note=(
                f"no usable model provider ({provider.detail}) — dispatches to "
                "this worker cannot run here"
            ),
        )
    if provider.kind == SUBSCRIPTION_KIND and provider.cli not in ("cursor-agent", "devin"):
        return _static_subscription_listing(provider)
    if provider.kind == CLI_CONFIG_KIND:
        return _static_cli_config_listing(provider)

    cache_key = _listing_cache_key(provider)
    with _listing_cache_lock:
        cached = cast(ModelListing | None, _listing_cache.get(cache_key))
    if cached is not None:
        return cached
    try:
        if provider.kind == SUBSCRIPTION_KIND:
            listing = (
                _fetch_devin_cli_listing(provider)
                if provider.cli == "devin"
                else _fetch_cursor_cli_listing(provider)
            )
        elif provider.kind == DATABRICKS_KIND:
            listing = _fetch_databricks_listing(provider, transport=transport)
        elif provider.kind == KEY_KIND and provider.family == ANTHROPIC_FAMILY:
            listing = _fetch_anthropic_listing(provider, transport=transport)
        else:
            listing = _fetch_openai_compatible_listing(provider, transport=transport)
    except (
        click.ClickException,
        httpx.HTTPError,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        _logger.debug(
            "model enumeration failed for %s", provider.detail or provider.kind, exc_info=True
        )
        if provider.kind == SUBSCRIPTION_KIND:
            # A failed cursor-agent listing probe says nothing about
            # dispatchability: the CLI brings its own stored login, so the
            # worker still runs. Degrade to the usable pre-launch shape the
            # other subscription CLI logins report, not the dead-worker
            # "none" that tells orchestrators the worker cannot run here.
            return ModelListing(
                source="static",
                verified=False,
                models=(),
                note=(
                    f"model listing failed for {provider.detail or provider.kind} "
                    f"({_redacted_failure_reason(exc)}); the CLI launches with its "
                    "own stored login, so dispatches to this worker can still run"
                ),
            )
        return ModelListing(
            source=NONE_KIND,
            verified=False,
            models=(),
            note=(
                f"model enumeration failed for {provider.detail or provider.kind}: "
                f"{_redacted_failure_reason(exc)}"
            ),
        )
    with _listing_cache_lock:
        _listing_cache[cache_key] = listing
    return listing


def _fetch_cursor_cli_listing(provider: ResolvedModelProvider) -> ModelListing:
    """Build a live listing from the installed Cursor CLI."""
    from omnigent.harnesses.cursor_native.main import list_cursor_cli_model_options

    options = list_cursor_cli_model_options()
    return ModelListing(
        source="cli",
        verified=True,
        models=tuple(
            ModelEntry(id=str(option["id"]), family=model_family_token(str(option["id"])))
            for option in options
        ),
        note=f"live models advertised by the {provider.cli or 'cursor-agent'} CLI",
    )


def _fetch_devin_cli_listing(provider: ResolvedModelProvider) -> ModelListing:
    """Build a live listing from the installed Devin CLI.

    Lists Devin model *families* (``claude-opus-5``, ``swe-2``, …) rather than
    the ~400 raw variants: a variant id encodes the reasoning effort as a
    suffix, and Omnigent carries effort as its own axis which
    ``resolve_devin_launch_model`` recombines at launch.
    """
    from omnigent.harnesses.devin_native.main import list_devin_cli_model_options

    options = list_devin_cli_model_options()
    return ModelListing(
        source="cli",
        verified=True,
        models=tuple(
            ModelEntry(id=str(option["id"]), family=model_family_token(str(option["id"])))
            for option in options
        ),
        note=f"live models advertised by the {provider.cli or 'devin'} CLI",
    )


def _static_subscription_listing(provider: ResolvedModelProvider) -> ModelListing:
    """Build the (empty) pre-launch listing for a subscription CLI login.

    Subscription logins expose no model-listing API, and the curated
    stand-ins this used to serve are gone — the live harness probes are the
    source of truth, so a path that cannot probe reports nothing rather
    than a plausible-but-stale list.

    :param provider: A ``kind="subscription"`` provider descriptor.
    :returns: A ``source="static"`` listing with no models.
    """
    return ModelListing(
        source="static",
        verified=False,
        models=(),
        note=(
            f"the {provider.cli or 'unknown'} CLI login exposes no model-listing "
            "API before launch; the live listing comes from probing the harness"
        ),
    )


def _static_cli_config_listing(provider: ResolvedModelProvider) -> ModelListing:
    """Read a CLI-owned catalog, or report that it has not been probed yet.

    Claude and Codex share native launch catalogs; Kiro exposes a listing
    command. Other native configurations remain unknown until launch.
    Credentials remain the CLI's responsibility.

    :param provider: A ``kind="cli-config"`` provider descriptor.
    :returns: A probe-backed listing when cached, else an empty static listing.
    """
    if provider.cli == "kiro-cli":
        from omnigent.harnesses.kiro_native.main import list_kiro_cli_model_options

        try:
            options = list_kiro_cli_model_options()
            if options:
                return ModelListing(
                    source="cli",
                    verified=True,
                    models=tuple(
                        ModelEntry(
                            id=str(option["id"]), family=model_family_token(str(option["id"]))
                        )
                        for option in options
                    ),
                    note=(
                        "Models advertised by the Kiro CLI; authentication and execution "
                        "have not been verified."
                    ),
                )
        except (click.ClickException, OSError, ValueError, subprocess.SubprocessError):
            _logger.debug("Kiro CLI model listing unavailable", exc_info=True)
    probe: tuple[str, str, str] | None = None
    if provider.cli == "claude":
        from omnigent.harnesses.claude_native.main import claude_catalog_fingerprint

        probe = ("claude-native", claude_catalog_fingerprint(None), "Claude Code")
    elif provider.cli == "codex" and provider.model_provider:
        from omnigent.harnesses.codex_native.app_server import (
            NativeCodexLaunch,
            codex_catalog_fingerprint,
        )

        # Pin the worker's selected provider rather than resolving the ambient default.
        launch = NativeCodexLaunch(
            config_overrides=[f"model_provider={json.dumps(provider.model_provider)}"],
            model=None,
            profile=None,
        )
        probe = ("codex-native", codex_catalog_fingerprint(launch), "Codex")
    if probe is not None:
        probed = _probe_catalog_listing(*probe)
        if probed is not None:
            return probed
    return ModelListing(
        source="static",
        verified=False,
        models=(),
        note=(
            f"{provider.detail} enumerates its models only from the CLI's own "
            "configuration or discovery; model availability, authentication, and "
            "execution have not been verified."
        ),
    )


def _cli_login_probe_listing(
    spec: object, harness: str, provider: ResolvedModelProvider
) -> ModelListing | None:
    """Replay the native probe catalog for a CLI-login Claude or Codex SDK worker.

    Subscription and unconfigured SDK workers launch the CLI on its own login,
    which exposes no listing API; the host caches its native probe of that launch.
    Native workers are skipped: their launches add routes this readout cannot see.

    :param spec: The worker's (sub-)agent spec.
    :param harness: The worker's harness id, e.g. ``"claude-sdk"``.
    :param provider: The worker's resolved provider.
    :returns: A probe-backed listing, or ``None`` when the worker does not
        launch on a usable CLI login or its catalog is not cached.
    """
    cli = _SDK_PROBE_CLI.get(canonicalize_harness(harness) or harness)
    if cli is None:
        return None
    if provider.kind == SUBSCRIPTION_KIND:
        if provider.cli != cli:
            return None
    elif provider.kind != NONE_KIND:
        return None
    try:
        if cli == "codex":
            return _codex_login_probe_listing(spec)
        from omnigent.harnesses.claude_native.main import (
            ClaudeNativeUcodeConfig,
            claude_ambient_transport,
            claude_catalog_fingerprint,
            managed_claude_gateway_signal,
        )
        from omnigent.onboarding.harness_readiness import _claude_token_env_configured

        if provider.kind == NONE_KIND:
            from omnigent.runtime.workflow import _resolve_provider_for_build

            # Detection turns a stored login into a subscription, so an
            # unconfigured child can only run on a token env credential.
            if not _claude_token_env_configured():
                return None
            # "none" also covers resolution failures and launch-only provider
            # fallbacks; only a launch that resolves no provider uses the login.
            launch_entry = _resolve_provider_for_build(
                cast("AgentSpec", spec),
                harness_type="claude-sdk",
                for_launch=True,
                actual_harness=harness,
            )
            if launch_entry is not None:
                return None
        # Such routes share the CLI-login catalog key but not its model ids.
        if claude_ambient_transport().leaves_login() or not _claude_probe_runs_sdk_cli():
            return None
        launch_config = (
            ClaudeNativeUcodeConfig(env={}, subscription_auth=True)
            if provider.kind == SUBSCRIPTION_KIND and not managed_claude_gateway_signal()[1]
            else None
        )
        return _probe_catalog_listing(
            "claude-native", claude_catalog_fingerprint(launch_config), "Claude Code"
        )
    except Exception:  # an unresolvable launch keeps the existing row
        _logger.debug(
            "CLI-login probe catalog lookup failed for harness %r", harness, exc_info=True
        )
        return None


def _claude_probe_runs_sdk_cli() -> bool:
    """Whether the host's Claude probe runs the CLI a ``claude-sdk`` child launches.

    The probe honors ``harness.claude-native`` command and args and a launcher
    plugin; the SDK child runs ``OMNIGENT_CLAUDE_PATH`` or ``claude`` on ``PATH``
    without them, so any difference means the cached catalog is another CLI's.

    :returns: ``True`` when both resolve to one executable and the probe adds no args.
    """
    from omnigent.claude_launcher import CLAUDE_LAUNCHER_ENV_VAR
    from omnigent.config import load_effective_config
    from omnigent.harness_startup_config import resolve_harness_args, resolve_harness_command
    from omnigent.inner.claude_sdk_executor import _find_system_claude
    from omnigent.models.model_catalog_store import binary_identity

    if os.environ.get(CLAUDE_LAUNCHER_ENV_VAR, "").strip():
        return False
    cfg = load_effective_config()
    if resolve_harness_args("claude-native", (), cfg=cfg):
        return False
    probe = binary_identity(resolve_harness_command("claude-native", default="claude", cfg=cfg))
    return probe is not None and probe == binary_identity(_find_system_claude())


def _codex_login_probe_listing(spec: object) -> ModelListing | None:
    """Replay the Codex probe catalog for the SDK worker's own-login launch.

    The child's route, pinned provider and binary come from the spawn env its
    launch sets over this process's environment, read the way the codex wrap reads
    them. Any launch provider but a subscription routes the child off its login.

    :param spec: The worker's (sub-)agent spec.
    :returns: A probe-backed listing, unverified when the probe ran through a
        wrapper, or ``None`` when the launch is rerouted, cannot authenticate,
        or its catalog is not cached.
    """
    from omnigent.harness_startup_config import _harness_path_env_var, resolve_harness_path
    from omnigent.harnesses.codex_native.app_server import (
        NativeCodexLaunch,
        _ambient_builtin_codex_provider,
        _codex_home_config_source_from_env,
        _codex_login_usable,
        codex_catalog_fingerprint,
    )
    from omnigent.inner.agent_env import declared_passthrough
    from omnigent.inner.codex_executor import _clean_codex_env
    from omnigent.inner.codex_harness import codex_child_model_provider
    from omnigent.onboarding.codex_auth_readiness import codex_config_effective_auth
    from omnigent.runtime.workflow import (
        _apply_codex_provider_env,
        _apply_harness_path_override,
        _resolve_provider_for_build,
    )

    agent_spec = cast("AgentSpec", spec)
    launch_entry = _resolve_provider_for_build(agent_spec, harness_type="codex", for_launch=True)
    if launch_entry is not None and launch_entry.kind != SUBSCRIPTION_KIND:
        return None
    spawn_env: dict[str, str] = {}
    _apply_codex_provider_env(spawn_env, agent_spec, launch_entry)
    _apply_harness_path_override(spawn_env, "codex")
    pinned = codex_child_model_provider({**os.environ, **spawn_env})
    if pinned not in (None, "openai"):
        return None
    # Codex lists models without credentials, so judge auth as the CLI sees it.
    cli_env = _clean_codex_env(declared_passthrough(getattr(spec, "os_env", None)))
    auth = (
        "codex-login"
        if pinned
        else codex_config_effective_auth(
            _codex_home_config_source_from_env() / "config.toml", env=cli_env
        )
    )
    if auth != "provider-ready" and not (auth == "codex-login" and _codex_login_usable()):
        return None
    if pinned:
        overrides = [f"model_provider={json.dumps(pinned)}"]
    else:
        # The native probe pins the built-in provider config.toml selects; the child
        # runs that same provider from config.toml, so read the pinned catalog.
        builtin = _ambient_builtin_codex_provider(None)
        overrides = [f"model_provider={json.dumps(builtin)}"] if builtin else []
    launch = NativeCodexLaunch(config_overrides=overrides, model=None, profile=None)
    # The wrap finds its binary the same way: the spawn env's path, else the env's.
    codex_path = spawn_env.get(_harness_path_env_var("codex")) or resolve_harness_path("codex")
    fingerprint = codex_catalog_fingerprint(launch, codex_path=codex_path)
    listing = _probe_catalog_listing("codex-native", fingerprint, "Codex")
    return _probed_through_wrapper(listing) if listing is not None else None


def _probed_through_wrapper(listing: ModelListing) -> ModelListing:
    """Mark a Codex probe catalog unverified for a worker that skips the wrapper.

    The host probes Codex through the configured ``harness.codex-native``
    app-server command, which can change what ``model/list`` returns. Only
    native Codex sessions start through that command, so other workers keep
    the ids as a hint rather than a verified catalog.

    :param listing: A Codex listing for a worker that is not ``codex-native``.
    :returns: *listing*, or an unverified copy when it is probe-backed and an
        app-server command is configured.
    """
    from omnigent.harnesses.codex_native.app_server import _configured_app_server_command

    if listing.source != "cli" or not _configured_app_server_command():
        return listing
    return replace(
        listing,
        verified=False,
        note=f"{listing.note}; listed through the configured app-server command, "
        "which this worker does not start",
    )


def _probe_catalog_listing(harness: str, fingerprint: str, label: str) -> ModelListing | None:
    """Read one cached native model-probe catalog as a listing.

    :param harness: Native harness keying the store, e.g. ``"codex-native"``.
    :param fingerprint: The launch fingerprint the probe wrote under.
    :param label: Human-readable CLI name for the note, e.g. ``"Codex"``.
    :returns: A ``source="cli"`` listing, or ``None`` on a store miss.
    """
    from omnigent.models import model_catalog_store

    rows = model_catalog_store.read_catalog(harness, fingerprint)
    if rows is None:
        return None
    stale = model_catalog_store.catalog_is_stale(harness, fingerprint)
    model_ids = dict.fromkeys(str(row.get("model") or row["id"]) for row in rows)
    return ModelListing(
        source="cli",
        verified=not stale,
        models=tuple(
            ModelEntry(id=model_id, family=model_family_token(model_id)) for model_id in model_ids
        ),
        note=(
            f"cached {label} model probe; catalog needs refreshing"
            if stale
            else f"models advertised by the {label} model probe"
        ),
    )


def _is_llm_endpoint(name: str, task: str) -> bool:
    """Decide whether a serving endpoint is a chat-capable LLM.

    :param name: Endpoint name, e.g. ``"databricks-claude-opus-4-8"``.
    :param task: Endpoint ``task`` field, e.g. ``"llm/v1/chat"`` —
        empty when the API omits it.
    :returns: ``True`` for chat-capable LLM endpoints; embeddings and
        other non-chat tasks are excluded.
    """
    task_lower = task.lower()
    if task_lower:
        # An explicit task is authoritative: only chat/completions
        # endpoints qualify (embeddings carry "llm/v1/embeddings").
        return any(token in task_lower for token in _LLM_TASK_TOKENS)
    name_lower = name.lower()
    return any(token in name_lower for token in _LLM_NAME_TOKENS)


def _fetch_databricks_listing(
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """List LLM serving endpoints on the provider's Databricks workspace.

    :param provider: A ``kind="databricks"`` provider descriptor.
    :param transport: Optional httpx transport override for tests.
    :returns: A ``source="gateway"`` listing of LLM endpoint names.
    :raises httpx.HTTPError: On transport/HTTP failures.
    :raises OSError: When the profile resolves no credentials.
    """
    creds = resolve_databricks_workspace(provider.profile)
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        resp = client.get(
            f"{creds.host}/api/2.0/serving-endpoints",
            headers={"Authorization": f"Bearer {creds.token}"},
        )
        resp.raise_for_status()
        payload = resp.json()
    endpoints = payload.get("endpoints") if isinstance(payload, dict) else None
    models: list[ModelEntry] = []
    for endpoint in endpoints if isinstance(endpoints, list) else []:
        if not isinstance(endpoint, dict):
            continue
        name = endpoint.get("name")
        if not isinstance(name, str) or not name:
            continue
        task = endpoint.get("task")
        if not _is_llm_endpoint(name, task if isinstance(task, str) else ""):
            continue
        state = endpoint.get("state")
        ready = state.get("ready") if isinstance(state, dict) else None
        # Only an explicitly non-READY endpoint is skipped; an absent
        # state field stays included (the API may omit it).
        if isinstance(ready, str) and ready and ready.upper() != "READY":
            continue
        if name.startswith("databricks-"):
            name = f"system.ai.{name.removeprefix('databricks-')}"
        models.append(ModelEntry(id=name, family=model_family_token(name)))
    return ModelListing(
        source="gateway",
        verified=True,
        models=tuple(models),
        note=(
            "LLM serving endpoints on the Databricks workspace gateway "
            f"(profile {provider.profile or 'DEFAULT'!r})"
        ),
    )


def _with_custom_serving_endpoints(
    listing: ModelListing,
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """Add the workspace's custom LLM serving endpoints to a model-services listing.

    Model services cover only the ``system.ai`` foundation models; customer-created
    serving endpoints appear only in the serving-endpoints listing. Its foundation
    entries are dropped because the model-services listing already names them.

    :param listing: The Unity Catalog model-services listing.
    :param provider: A ``kind="databricks"`` provider descriptor.
    :param transport: Optional httpx transport override for tests.
    :returns: *listing*, extended with any custom endpoints.
    """
    endpoints = _listing_for_provider(provider, transport=transport)
    listed = {model.id for model in listing.models}
    custom = tuple(
        model
        for model in endpoints.models
        if not is_databricks_model_id(model.id) and model.id not in listed
    )
    return replace(listing, models=(*listing.models, *custom)) if custom else listing


def _fetch_databricks_uc_listing(
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """List LLM model services via the Unity Catalog model-services API.

    Returns ``system.ai.*`` model ids directly — the ids that work with the
    Unity Gateway — avoiding the ``databricks-*`` → ``system.ai.*`` translation.

    :param provider: A ``kind="databricks"`` provider descriptor.
    :param transport: Optional httpx transport override for tests.
    :returns: A ``source="gateway"`` listing of model service names.
    :raises httpx.HTTPError: On transport/HTTP failures.
    :raises OSError: When the profile resolves no credentials.
    """
    creds = resolve_databricks_workspace(provider.profile)
    models = fetch_databricks_model_service_entries(
        creds.host,
        creds.token,
        transport=transport,
    )
    return ModelListing(
        source="gateway",
        verified=True,
        models=models,
        note=(
            "LLM model services on the Databricks workspace "
            f"(profile {provider.profile or 'DEFAULT'!r})"
        ),
    )


def fetch_databricks_model_service_entries(
    workspace_url: str,
    token: str,
    *,
    transport: httpx.BaseTransport | None = None,
    include_gemini_native: bool = False,
) -> tuple[ModelEntry, ...]:
    """Fetch normalized Unity Catalog model-service metadata.

    This is the shared parser for worker model enumeration and Pi gateway
    configuration. It reports provider wire surfaces without deciding which
    one a harness should prefer.

    :param workspace_url: Databricks workspace base URL.
    :param token: Workspace bearer token.
    :param transport: Optional httpx transport override for tests.
    :param include_gemini_native: Include Gemini native wire support and native-only models.
    :returns: LLM model-service entries with normalized wire metadata.
    :raises httpx.HTTPError: On transport or HTTP failures.
    """
    # DATABRICKS-PATCH(model-services-scoped-listing)
    # The listing must be scoped to the `system.ai` schema and paged. Unscoped,
    # the endpoint walks the WHOLE metastore and returns one page of whatever
    # schemas sort first — on a busy workspace that is a slice of unrelated user
    # schemas with a `next_page_token` this call never followed, so a workspace
    # serving 53 Databricks models reported 2 and zero Claude entries. Same
    # scoping `databricks_model_discovery._list_model_service_ids` already uses.
    services: list[object] = []
    page_token: str | None = None
    seen_tokens: set[str] = set()
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        for _ in range(_MODEL_SERVICES_MAX_PAGES):
            params = {
                "parent": _MODEL_SERVICES_PARENT,
                "max_results": str(_MODEL_SERVICES_MAX_RESULTS),
            }
            if page_token is not None:
                params["page_token"] = page_token
            resp = client.get(
                f"{workspace_url.rstrip('/')}/api/2.1/unity-catalog/model-services",
                headers={"Authorization": f"Bearer {token}"},
                params=params,
            )
            resp.raise_for_status()
            payload = resp.json()
            page = payload.get("model_services") if isinstance(payload, dict) else None
            if isinstance(page, list):
                services.extend(page)
            raw_next = payload.get("next_page_token") if isinstance(payload, dict) else None
            if not isinstance(raw_next, str) or not raw_next:
                break
            if raw_next in seen_tokens:
                # A repeated token means the endpoint is looping. Keep the pages
                # already collected instead of raising (which is what the
                # sibling ``_list_model_service_ids`` does): every caller here
                # treats an exception as "no listing" and falls back to the
                # bundled catalog's retired ``databricks-`` ids, so failing loud
                # would reintroduce the 501 this patch exists to remove. A
                # partial ``system.ai`` list still launches.
                _logger.warning(
                    "Databricks model-services pagination repeated a page token; "
                    "returning the %d entries collected so far",
                    len(services),
                )
                break
            seen_tokens.add(raw_next)
            page_token = raw_next
        else:
            _logger.warning(
                "Databricks model-services listing truncated after %d pages; "
                "the model list may be incomplete",
                _MODEL_SERVICES_MAX_PAGES,
            )
    models: list[ModelEntry] = []
    for service in services:
        if not isinstance(service, dict):
            continue
        raw_name = service.get("name")
        if not isinstance(raw_name, str):
            continue
        name = (
            raw_name.replace("model-services/", "")
            if raw_name.startswith("model-services/")
            else raw_name
        )
        if not name:
            continue
        api_types = service.get("supported_api_types")
        normalized_api_types = {
            api_type.strip().lower()
            for api_type in (api_types if isinstance(api_types, list) else [])
            if isinstance(api_type, str)
        }
        wire_apis: set[ModelWireAPI] = set()
        if any("chat/completions" in api_type for api_type in normalized_api_types):
            wire_apis.add(ModelWireAPI.OPENAI_CHAT)
        # ``codex/v1/responses`` is the Codex flavor of the same Responses
        # wire (see ``databricks_model_discovery._CODEX_RESPONSES_API_TYPE``).
        if normalized_api_types & {"openai/v1/responses", "codex/v1/responses"}:
            wire_apis.add(ModelWireAPI.OPENAI_RESPONSES)
        if any(
            "anthropic" in api_type and "messages" in api_type for api_type in normalized_api_types
        ):
            wire_apis.add(ModelWireAPI.ANTHROPIC_MESSAGES)
        if (
            include_gemini_native
            and name.lower().startswith("system.ai.gemini-")
            and any(
                api_type == "gemini" or api_type.startswith("gemini/")
                for api_type in normalized_api_types
            )
        ):
            wire_apis.add(ModelWireAPI.GEMINI_GENERATE_CONTENT)
        if not wire_apis:
            continue
        models.append(
            ModelEntry(
                id=name,
                family=model_family_token(name),
                metadata=ModelMetadata(wire_apis=frozenset(wire_apis)),
            )
        )
    return tuple(models)


# A value no endpoint will honor, so the request trips the output-token
# validator before the model generates anything.
_PROBE_OUTPUT_TOKENS = 100_000_000

# Databricks serving endpoints report an exceeded output limit in one of two
# shapes: "max_tokens (N) cannot exceed CAP" or "max_new_tokens N cannot be
# greater than max_output_tokens CAP". Capture CAP from either.
_OUTPUT_CAP_RE = re.compile(r"cannot exceed (\d+)|max_output_tokens\D*?(\d+)")


def probe_output_token_cap(
    base_url: str,
    token: str,
    model_id: str,
    *,
    api_type: str = "openai-completions",
    transport: httpx.BaseTransport | None = None,
) -> int | None:
    """Discover a serving endpoint's enforced per-request output-token cap.

    The Unity Catalog model-services listing carries no token limits, and a
    model's native ceiling (its catalog ``max_output_tokens``) can exceed what
    the Databricks serving endpoint accepts — requesting the native value then
    fails at runtime. Sending an oversized request trips the endpoint's
    validator, which names the real cap in its 400 body. The model never
    generates, so this is a single cheap round-trip that also tracks any future
    increase to the cap.

    :param base_url: Surface base, e.g. ``https://ws/ai-gateway/mlflow/v1``.
    :param token: Workspace bearer token.
    :param model_id: Served model id, e.g. ``system.ai.kimi-k3``.
    :param api_type: ``"openai-responses"`` or ``"openai-completions"`` —
        selects the request shape and path.
    :param transport: Optional httpx transport override for tests.
    :returns: The cap in tokens, or ``None`` when the endpoint accepts the
        probe (no cap below it) or the limit cannot be read (network/parse
        failure). ``None`` means "keep the catalog value".
    """
    if api_type == "openai-responses":
        path = "/responses"
        body: dict[str, object] = {
            "model": model_id,
            "input": "cap probe",
            "max_output_tokens": _PROBE_OUTPUT_TOKENS,
        }
    else:
        path = "/chat/completions"
        body = {
            "model": model_id,
            "messages": [{"role": "user", "content": "cap probe"}],
            "max_tokens": _PROBE_OUTPUT_TOKENS,
        }
    try:
        with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
            resp = client.post(
                f"{base_url.rstrip('/')}{path}",
                headers={"Authorization": f"Bearer {token}"},
                json=body,
            )
    except httpx.HTTPError:
        return None
    if resp.status_code < 400:
        return None
    match = _OUTPUT_CAP_RE.search(resp.text or "")
    if match is None:
        return None
    cap = match.group(1) or match.group(2)
    return int(cap) if cap else None


def _models_url(base_url: str) -> str:
    """Derive the model-listing URL from a provider base URL.

    :param base_url: Endpoint base URL, e.g.
        ``"https://openrouter.ai/api/v1"`` or
        ``"https://api.anthropic.com"``.
    :returns: The listing URL — ``<base>/models`` when the base already
        ends in a version segment (``/v1``, ``/v4``, …), else
        ``<base>/v1/models``.
    """
    trimmed = base_url.rstrip("/")
    # A base that already names its API version lists at <base>/models;
    # appending /v1 again builds a path no server serves.
    if re.search(r"/v[0-9]+\Z", urlsplit(trimmed).path):
        return f"{trimmed}/models"
    return f"{trimmed}/v1/models"


def _resolve_bearer_token(provider: ResolvedModelProvider) -> str:
    """Resolve the provider's credential to a bearer-token string.

    :param provider: An inline-family provider descriptor.
    :returns: The token, e.g. ``"sk-or-..."``.
    :raises ValueError: When the provider carries no credential or its
        ``auth_command`` prints nothing.
    :raises subprocess.SubprocessError: When the ``auth_command`` fails.
    """
    if provider.api_key:
        return provider.api_key
    if provider.auth_command:
        # Same trust model as the harness executors, which run the
        # user-configured auth_command to mint gateway tokens.
        result = subprocess.run(
            default_shell_argv(provider.auth_command),
            capture_output=True,
            text=True,
            timeout=_AUTH_COMMAND_TIMEOUT_S,
            check=True,
        )
        token = result.stdout.strip()
        if not token:
            raise ValueError("provider auth_command printed no token")
        return token
    raise ValueError("provider has no credential to list models with")


def _fetch_openai_compatible_listing(
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """List models from an OpenAI-compatible ``/v1/models`` endpoint.

    :param provider: An inline-family provider descriptor (an OpenAI key
        or an OpenRouter/LiteLLM-style gateway/local endpoint).
    :param transport: Optional httpx transport override for tests.
    :returns: A ``source="openai-compatible"`` listing; entries carry
        ``context_window`` when the endpoint reports ``context_length``.
    :raises ValueError: When the provider has no base URL or credential.
    :raises httpx.HTTPError: On transport/HTTP failures.
    """
    if not provider.base_url:
        raise ValueError("provider has no base_url to list models from")
    token = _resolve_bearer_token(provider)
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        resp = client.get(
            _models_url(provider.base_url),
            headers={"Authorization": f"Bearer {token}"},
        )
        resp.raise_for_status()
        payload = resp.json()
    models: list[ModelEntry] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        context_length = item.get("context_length")
        models.append(
            ModelEntry(
                id=model_id,
                family=model_family_token(model_id),
                metadata=ModelMetadata(
                    context_window=context_length if isinstance(context_length, int) else None
                ),
            )
        )
    return ModelListing(
        source="openai-compatible",
        verified=True,
        models=tuple(models),
        note=f"models reported by {_models_url(provider.base_url)}",
    )


# Session launch waits on these probes, so they stay short and an endpoint that
# fails one (unreachable, or not Ollama) is skipped for a while.
_OLLAMA_SHOW_CONNECT_TIMEOUT_S = 0.5
_OLLAMA_SHOW_BUDGET_S = 1.5
_OLLAMA_PROBE_BACKOFF_S = 60.0
_ollama_metadata_cache: TTLCache[tuple[str, str, str], ModelMetadata] = TTLCache(
    maxsize=256, ttl=_CATALOG_TTL_S
)
_ollama_probe_failed_at: dict[str, float] = {}
_ollama_cache_lock = threading.Lock()


def _ollama_now() -> float:
    """Return a monotonic clock reading through a test-local patch seam."""
    return time.monotonic()


def _ollama_api_root(base_url: str) -> str:
    """Return Ollama's native API root for an OpenAI-compatible base URL.

    :param base_url: e.g. ``"http://localhost:11434/v1"``.
    :returns: e.g. ``"http://localhost:11434"``.
    """
    return base_url.rstrip("/").removesuffix("/v1")


def fetch_ollama_model_metadata(
    provider: ResolvedModelProvider,
    model_ids: Sequence[str],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, ModelMetadata]:
    """Ask an Ollama endpoint what each model supports, best-effort.

    Sends one ``POST /api/show`` per uncached model within a short total
    budget. Any failure, or a response without Ollama's shape, returns what is
    known so far and stops probing that endpoint for a while; cached answers are
    still returned meanwhile. Models it cannot describe are left out of the result.

    :param provider: A ``kind="local"`` provider descriptor with a ``base_url``.
    :param model_ids: Model ids to describe, e.g. ``["qwen3:8b"]``.
    :param transport: Optional httpx transport override for tests.
    :returns: Metadata for each model the endpoint described.
    """
    if not provider.base_url or os.environ.get("OMNIGENT_DISABLE_CATALOG_LOOKUP") == "1":
        return {}
    root = _ollama_api_root(provider.base_url)
    fingerprint = _credential_fingerprint(provider)
    found: dict[str, ModelMetadata] = {}
    pending: list[str] = []
    with _ollama_cache_lock:
        for model_id in dict.fromkeys(model_ids):
            cached = _ollama_metadata_cache.get((root, model_id, fingerprint))
            if cached is None:
                pending.append(model_id)
            else:
                found[model_id] = cached
        failed_at = _ollama_probe_failed_at.get(root)
        backing_off = failed_at is not None and _ollama_now() - failed_at < _OLLAMA_PROBE_BACKOFF_S
    if not pending or backing_off:
        return found
    # Only an inline key is sent; running an auth_command could stall a launch.
    headers = {"Authorization": f"Bearer {provider.api_key}"} if provider.api_key else {}
    deadline = _ollama_now() + _OLLAMA_SHOW_BUDGET_S
    try:
        with httpx.Client(transport=transport) as client:
            for model_id in pending:
                remaining = deadline - _ollama_now()
                if remaining <= 0:
                    break
                resp = client.post(
                    f"{root}/api/show",
                    json={"model": model_id},
                    headers=headers,
                    timeout=httpx.Timeout(
                        remaining, connect=min(remaining, _OLLAMA_SHOW_CONNECT_TIMEOUT_S)
                    ),
                )
                if resp.status_code == 404 and _is_ollama_missing_model(resp):
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if not looks_like_ollama_show(payload):
                    raise ValueError("response is not an Ollama /api/show body")
                metadata = parse_ollama_model_metadata(payload)
                found[model_id] = metadata
                with _ollama_cache_lock:
                    _ollama_metadata_cache[(root, model_id, fingerprint)] = metadata
    except Exception:  # a failed probe must not affect the launch
        _logger.info("Ollama model details unavailable from %s", root, exc_info=True)
        with _ollama_cache_lock:
            _ollama_probe_failed_at[root] = _ollama_now()
    return found


def _is_ollama_missing_model(resp: httpx.Response) -> bool:
    """Whether a 404 is Ollama reporting an unknown model, not a missing route."""
    try:
        payload = resp.json()
    except ValueError:
        return False
    return isinstance(payload, dict) and isinstance(payload.get("error"), str)


def _fetch_anthropic_listing(
    provider: ResolvedModelProvider,
    *,
    transport: httpx.BaseTransport | None,
) -> ModelListing:
    """List models from the Anthropic models API (real keys only).

    :param provider: A ``kind="key"`` anthropic-family descriptor.
    :param transport: Optional httpx transport override for tests.
    :returns: A ``source="anthropic-api"`` listing.
    :raises ValueError: When the provider has no base URL or credential.
    :raises httpx.HTTPError: On transport/HTTP failures (subscription
        OAuth tokens are rejected here — only real API keys work).
    """
    if not provider.base_url:
        raise ValueError("provider has no base_url to list models from")
    token = _resolve_bearer_token(provider)
    with httpx.Client(transport=transport, timeout=_HTTP_TIMEOUT_S) as client:
        resp = client.get(
            _models_url(provider.base_url),
            headers={"x-api-key": token, "anthropic-version": _ANTHROPIC_API_VERSION},
        )
        resp.raise_for_status()
        payload = resp.json()
    models: list[ModelEntry] = []
    data = payload.get("data") if isinstance(payload, dict) else None
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if not isinstance(model_id, str) or not model_id:
            continue
        models.append(
            ModelEntry(
                id=model_id,
                family=model_family_token(model_id),
                metadata=parse_anthropic_model_metadata(item),
            )
        )
    return ModelListing(
        source="anthropic-api",
        verified=True,
        models=tuple(models),
        note=f"models reported by {_models_url(provider.base_url)}",
    )
