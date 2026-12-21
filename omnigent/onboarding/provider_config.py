"""Read/write the kind-typed model-provider config in ``~/.omnigent/config.yaml``.

For open-source users who route coding agents through a non-Databricks
endpoint (a vendor API key, a subscription CLI login, a gateway like
OpenRouter, a local Ollama, or a Databricks profile), the ``providers:``
block in ``~/.omnigent/config.yaml`` is the source of truth for the
active model selection. Defaults are **per family**: a provider marked
**``default: true``** is the default for the family/families it serves
(gateway/local Gemini routing requires an explicit ``default: gemini`` scope),
so a Claude (``anthropic``) default and a Codex (``openai``) default
coexist (at most one default per family). This mirrors how multi-model
tools key defaults by purpose — Zed's per-feature model pointers,
Continue's per-role models, Goose's lead/worker. (A per-agent spec can
still select a provider explicitly via ``executor.auth: {type: provider,
name: <name>}`` — independent of these defaults.)

This module is the data layer of the model-selection feature (chunk 1a of
``designs/oss-cuj/04-model-selection-implementation.md``). It extends the
family-based provider shape with:

- an explicit **kind** per provider entry — one of ``key`` /
  ``subscription`` / ``gateway`` / ``local`` / ``databricks`` — so the
  readout and routing can describe *how* a provider authenticates;
- a **secret reference** (``api_key_ref: env:<VAR>`` or
  ``keychain:<name>``) as an alternative to an inline ``api_key: $VAR``;
- an **introspection** helper (:func:`describe_active_credential`) that
  resolves the active provider + harness into a :class:`ResolvedCredential`
  for the ``/model`` readout and the ``models`` command — never exposing
  the secret value itself.

Each inline-credential provider (``key`` / ``gateway`` / ``local``) groups
one or more *families*:

- ``anthropic`` — the Anthropic Messages API surface, consumed by the
  Claude SDK harness and native Claude Code.
- ``openai`` — the OpenAI Responses/Chat surface, consumed by the Codex
  harness, native Codex, and the OpenAI-Agents SDK harness.
- ``gemini`` — the Google Gemini surface, the credential the native
  Antigravity (``agy``) onboarding adopts as a ``key``-kind ``gemini:``
  provider from a detected ``GEMINI_API_KEY``.

The ``pi`` harness consumes the ``anthropic`` / ``openai`` families only —
never ``gemini``.
"""

from __future__ import annotations

import copy
import logging
import os
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Literal

from omnigent.cli_invocation import cli_invocation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.util.env_credentials import (
    _ENV_REF_RE,
    env_names_with_omnigent_prefix,
    expand_envvars_with_omnigent_prefix,
    getenv_with_omnigent_prefix,
    omnigent_prefixed_env_name,
)

_logger = logging.getLogger(__name__)

# Protocol families: Anthropic Messages, OpenAI Responses/Chat, and native
# Gemini generateContent (agy). Pi consumes the Anthropic/OpenAI surfaces.
ANTHROPIC_FAMILY = "anthropic"
OPENAI_FAMILY = "openai"
GEMINI_FAMILY = "gemini"
# ``gemini`` joins the inline-credential families so a ``providers: gemini:``
# block (the detected GEMINI_API_KEY path) parses and validates like the
# anthropic / openai families.
_VALID_FAMILIES = (ANTHROPIC_FAMILY, OPENAI_FAMILY, GEMINI_FAMILY)

# Families the unmapped ``pi`` surface can actually consume, in fallback
# preference order. Gemini is EXCLUDED: a gemini key serves ONLY the Gemini
# surface, never pi. The cross-family pi fallbacks below must walk THIS list,
# not ``_VALID_FAMILIES`` — else a machine whose only credential is a gemini
# key resolves pi to a credential pi cannot use.
_PI_FALLBACK_FAMILIES = (ANTHROPIC_FAMILY, OPENAI_FAMILY)

# The pi harness's *default scope*. pi is not a model family — a provider
# entry never carries a ``pi:`` block — but defaults are scoped per harness
# surface, and pi consumes both families, so it gets its own scope name a
# ``default:`` value may reference (``default: ["anthropic", "pi"]``).
# An inline key/gateway/local (with an anthropic/openai family) and a
# databricks profile drive pi directly; a ``cli-config`` may claim the scope
# too (a Databricks Unity Gateway is pi-consumable — Pi speaks its Anthropic
# surface), with the actual gateway capability validated at resolution time.
# A ``subscription`` (CLI login, unusable outside its own CLI) and ``bedrock``
# (native-``omnigent claude`` only) can never drive pi — EXCEPT for a pi
# subscription (``kind="subscription", cli="pi"``), which explicitly opts into
# Pi's own native auth and may default the pi surface. Resolution: an explicit
# pi default wins; otherwise pi falls back to the anthropic then openai family
# default, skipping the non-pi kinds (see :func:`default_provider_for_harness`).
PI_SURFACE = "pi"

# Accepted ``wire_api`` values. ``responses`` is the OpenAI Responses API;
# ``chat`` is Chat Completions. Only meaningful for the ``openai`` family
# (the ``anthropic`` family always speaks the Messages API).
RESPONSES_WIRE_API = "responses"
CHAT_WIRE_API = "chat"
_VALID_WIRE_API = (RESPONSES_WIRE_API, CHAT_WIRE_API)

# Provider kinds (the top-level ``kind:`` discriminator on a provider entry).
# - ``key``: a vendor API key reached via families (Anthropic / OpenAI).
# - ``subscription``: a logged-in CLI (``claude`` / ``codex`` /
#   ``antigravity`` / ``copilot`` / ``pi``) — no families, no base_url; the
#   CLI carries its own auth.
# - ``gateway``: an OpenAI/Anthropic-compatible proxy (OpenRouter, LiteLLM).
# - ``local``: a self-hosted endpoint (Ollama, vLLM) reached via families.
# - ``databricks``: a Databricks profile from ``~/.databrickscfg``.
# - ``cli-config``: a custom model provider the harness CLI's own config
#   file defines and authenticates (today: a ``[model_providers.X]`` table
#   in ``~/.codex/config.toml`` with self-contained auth). The entry pins the
#   provider *by name*; the provider definition and credential stay in the
#   CLI's config file.
KEY_KIND = "key"
SUBSCRIPTION_KIND = "subscription"
GATEWAY_KIND = "gateway"
LOCAL_KIND = "local"
DATABRICKS_KIND: Literal["databricks"] = "databricks"
CLI_CONFIG_KIND = "cli-config"
BEDROCK_KIND = "bedrock"

# The CLIs whose own config file this build knows how to drive for a
# ``cli-config`` provider. A ``cli-config`` entry naming any other CLI is a
# shape from a newer build (or a stale entry a newer build wrote, e.g. a
# ``cli: claude`` gateway): :func:`load_providers` SKIPS it with a warning
# rather than raising, so one such entry cannot crash every turn's config
# parse — the forward-compatibility gap that broke released runners.
_CLI_CONFIG_RECOGNIZED_CLIS = frozenset({"codex"})
_VALID_KINDS = (
    KEY_KIND,
    SUBSCRIPTION_KIND,
    GATEWAY_KIND,
    LOCAL_KIND,
    DATABRICKS_KIND,
    CLI_CONFIG_KIND,
    BEDROCK_KIND,
)

# Provider kinds that resolve their model/credentials from inline families
# (``key`` / ``gateway`` / ``local``) — as opposed to ``subscription`` (a
# CLI login) and ``databricks`` (a profile), neither of which carries
# families. _parse_provider dispatches subscription/databricks first, then
# treats every remaining kind as a family kind.

ProviderKind = Literal[
    "key", "subscription", "gateway", "local", "databricks", "cli-config", "bedrock"
]

# Model families a subscription CLI serves (its default scope). ``copilot``
# serves none — it is never a family default. ``pi`` serves no model family
# either; it may claim only the pi scope (see :data:`PI_SURFACE`). An
# unrecognized CLI serves nothing, as before.
_SUBSCRIPTION_CLI_FAMILIES: dict[str, frozenset[str]] = {
    "claude": frozenset({ANTHROPIC_FAMILY}),
    "codex": frozenset({OPENAI_FAMILY}),
    "antigravity": frozenset({GEMINI_FAMILY}),
    "copilot": frozenset(),
    "pi": frozenset(),
}

# Enterprise tenant allowlist fields a subscription provider may carry,
# keyed by CLI. Each names the tenant(s) a per-user login must belong to
# (workspace / organization / domain / GCP project); server code rejects a
# login outside the list. A field on the wrong CLI — or on a
# non-subscription provider — is a config error, never silently ignored:
# an allowlist that does not apply must not look like it protects anything.
SUBSCRIPTION_TENANT_ALLOWLIST_FIELDS: dict[str, tuple[str, ...]] = {
    "codex": ("allowed_workspace_ids",),
    "claude": ("allowed_organization_ids",),
    "antigravity": ("allowed_domains", "allowed_gcp_projects"),
    "copilot": ("allowed_organizations",),
}
_ALL_TENANT_ALLOWLIST_FIELDS = frozenset(
    field_name
    for field_names in SUBSCRIPTION_TENANT_ALLOWLIST_FIELDS.values()
    for field_name in field_names
)


def _validated_tenant_allowlist(
    provider_name: str, kind: str, cli: str | None, raw_allowlist: dict[str, object]
) -> dict[str, tuple[str, ...]]:
    """Validate raw tenant-allowlist fields for one provider entry.

    Shared by config parsing and :class:`ProviderEntry` construction so a
    programmatically built entry is held to the same rules. Values are
    stripped and de-duplicated (order preserved); case is preserved.

    :param provider_name: Provider name, for error messages.
    :param kind: The provider kind; only ``subscription`` may carry fields.
    :param cli: The subscription CLI, or ``None`` for other kinds.
    :param raw_allowlist: Allowlist fields present on the entry, raw-valued.
    :returns: ``{field: (value, ...)}`` for each field set; ``{}`` when none.
    :raises OmnigentError: If a field does not apply to this kind/CLI, or a
        value is not a non-empty list of non-empty strings. An empty list
        is an error rather than "unset": it would otherwise ambiguously
        mean lock-everyone-out or no restriction.
    """
    if not raw_allowlist:
        return {}
    if kind != SUBSCRIPTION_KIND:
        raise OmnigentError(
            f"provider {provider_name!r}: {sorted(raw_allowlist)} may only be set on a "
            f"'subscription' provider, not kind {kind!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    allowed_fields = SUBSCRIPTION_TENANT_ALLOWLIST_FIELDS.get(cli or "", ())
    unexpected_fields = sorted(set(raw_allowlist) - set(allowed_fields))
    if unexpected_fields:
        allowed_description = (
            f"allowed fields for cli {cli!r}: {list(allowed_fields)}"
            if allowed_fields
            else f"cli {cli!r} accepts no allowlist fields"
        )
        raise OmnigentError(
            f"provider {provider_name!r}: {unexpected_fields} not valid here "
            f"({allowed_description}).",
            code=ErrorCode.INVALID_INPUT,
        )
    validated: dict[str, tuple[str, ...]] = {}
    for field_name in allowed_fields:
        if field_name not in raw_allowlist:
            continue
        values_raw = raw_allowlist[field_name]
        if not isinstance(values_raw, (list, tuple)):
            raise OmnigentError(
                f"provider {provider_name!r}: '{field_name}' must be a list of "
                f"non-empty strings, got {values_raw!r}.",
                code=ErrorCode.INVALID_INPUT,
            )
        if not values_raw:
            raise OmnigentError(
                f"provider {provider_name!r}: '{field_name}' must not be empty; "
                "omit the field for no restriction.",
                code=ErrorCode.INVALID_INPUT,
            )
        values: list[str] = []
        for value in values_raw:
            if not isinstance(value, str) or not value.strip():
                raise OmnigentError(
                    f"provider {provider_name!r}: '{field_name}' entries must be "
                    f"non-empty strings, got {value!r}.",
                    code=ErrorCode.INVALID_INPUT,
                )
            stripped_value = value.strip()
            if stripped_value not in values:
                values.append(stripped_value)
        validated[field_name] = tuple(values)
    return validated


# Maps a canonical harness name to the provider family it consumes. The
# ``pi`` harness consumes both families and so is absent here — callers
# needing a single family for ``pi`` fall back to whichever family the
# active provider configures (see :func:`_family_for_harness`).
_HARNESS_FAMILY: dict[str, str] = {
    "claude-sdk": ANTHROPIC_FAMILY,
    # Native CLI harnesses. Specs (and the omnigent-compat translator)
    # spell these "claude-native" / "codex-native"; the reversed
    # "native-claude" / "native-codex" spellings are also accepted so a
    # caller passing either form resolves. Without the canonical spelling
    # here, a claude-native / codex-native agent's credential failed to
    # resolve for the `/model` readout and the startup-header creds line.
    "claude-native": ANTHROPIC_FAMILY,
    "native-claude": ANTHROPIC_FAMILY,
    "codex": OPENAI_FAMILY,
    "codex-native": OPENAI_FAMILY,
    "native-codex": OPENAI_FAMILY,
    "openai-agents": OPENAI_FAMILY,
    # The workflow's AgentHarnessType spells this "openai-agents-sdk" and
    # normally maps it down via _provider_harness_name; accept both spellings
    # here so callers that pass the spec/CLI spelling directly resolve too.
    "openai-agents-sdk": OPENAI_FAMILY,
    # Antigravity is Gemini-native but routes generic-provider traffic over
    # the OpenAI-compatible wire, so it consumes the ``openai`` family.
    "antigravity": OPENAI_FAMILY,
    "agy": OPENAI_FAMILY,
    # NB: ``kimi`` is intentionally absent. Upstream Kimi Code CLI has no
    # per-spawn provider override flag, so Omnigent cannot thread a generic
    # provider through. Provider routing for kimi lives in ``~/.kimi-code/config.toml``
    # and is managed out-of-band via ``kimi provider add``.
    # Qwen Code is OpenAI-compatible; the native TUI keys both spellings (mirroring
    # codex-native) so a same-agent qwen→qwen fork/switch reads as same-family.
    "qwen": OPENAI_FAMILY,
    "qwen-native": OPENAI_FAMILY,
    "native-qwen": OPENAI_FAMILY,
    # The native agy TUI bridge authenticates via the Gemini OAuth credential
    # (file-based, checked in :mod:`omnigent.onboarding.gemini_auth`) and the
    # detected GEMINI_API_KEY is adopted as a ``gemini``-family key, so the
    # native harness consumes the ``gemini`` family for onboarding / readiness.
    # All spellings and aliases are accepted, mirroring claude-native / native-claude.
    "antigravity-native": GEMINI_FAMILY,
    "native-antigravity": GEMINI_FAMILY,
    "agy-native": GEMINI_FAMILY,
    "native-agy": GEMINI_FAMILY,
}

# Executor-type spellings that ``AgentSpec.harness_kind`` returns for SDK
# harnesses (the executor *type*, not a ``config["harness"]`` value) mapped
# to the canonical harness ids keyed in :data:`_HARNESS_FAMILY`.
_EXECUTOR_TYPE_HARNESS_ALIASES: dict[str, str] = {
    "claude_sdk": "claude-sdk",
    "agents_sdk": "openai-agents",
}


def provider_family_for_harness(harness: str | None) -> str | None:
    """Return the provider family a harness consumes, or ``None``.

    Maps a harness identifier to ``"anthropic"`` / ``"openai"``. Accepts both
    the canonical ids keyed in :data:`_HARNESS_FAMILY` and the executor-type
    spellings :attr:`AgentSpec.harness_kind` returns for SDK harnesses
    (``"claude_sdk"`` → ``"claude-sdk"``, ``"agents_sdk"`` →
    ``"openai-agents"``).

    Used to decide whether model settings (``model_override`` /
    ``reasoning_effort``) survive a fork that switches the agent, and whether
    a fork into a native target can carry history (same-family only): a model
    id is provider-bound, so it only transfers within the same family.

    :param harness: A harness id, e.g. ``"claude-native"`` or
        ``"claude_sdk"``; ``None`` returns ``None``.
    :returns: ``"anthropic"`` / ``"openai"``, else ``None`` when the harness
        is unknown.
    """
    if harness is None:
        return None
    canonical = canonicalize_harness(harness) or harness
    canonical = _EXECUTOR_TYPE_HARNESS_ALIASES.get(canonical, canonical)
    return harness_family(canonical)


@dataclass(frozen=True)
class ModelPricingConfig:
    """Custom per-million-token pricing for self-hosted models.

    Allows users to specify pricing in their provider config when the
    model isn't in the MLflow catalog (e.g., Ollama, vLLM, custom gateways).
    Prices are specified per million tokens and later converted to per-token
    rates for cost computation.

    All price values must be >= 0. When cache pricing is omitted, the cost
    computation will derive it from the input rate using standard fallback
    ratios (cache read ≈ 0.10×, cache write ≈ 1.25×).

    :param input_per_million: Input price per million tokens (USD), e.g.
        ``0.25`` for $0.25 per 1M input tokens.
    :param output_per_million: Output price per million tokens (USD), e.g.
        ``1.0`` for $1.00 per 1M output tokens.
    :param cache_read_per_million: Optional cache-read (cache-hit) price per
        million tokens (USD). Typically ~0.1× the input rate.
    :param cache_write_per_million: Optional cache-write (cache-creation)
        price per million tokens (USD). Typically ~1.25× the input rate.
    :raises ValueError: If any price value is negative.
    """

    input_per_million: float
    output_per_million: float
    cache_read_per_million: float | None = None
    cache_write_per_million: float | None = None

    def __post_init__(self) -> None:
        """Validate that all pricing values are non-negative."""
        if self.input_per_million < 0:
            raise ValueError(f"input_per_million must be >= 0, got {self.input_per_million}")
        if self.output_per_million < 0:
            raise ValueError(f"output_per_million must be >= 0, got {self.output_per_million}")
        if self.cache_read_per_million is not None and self.cache_read_per_million < 0:
            raise ValueError(
                f"cache_read_per_million must be >= 0, got {self.cache_read_per_million}"
            )
        if self.cache_write_per_million is not None and self.cache_write_per_million < 0:
            raise ValueError(
                f"cache_write_per_million must be >= 0, got {self.cache_write_per_million}"
            )


@dataclass(frozen=True)
class FamilyConfig:
    """One provider family (``anthropic`` or ``openai``) for a harness surface.

    Carries the gateway/endpoint base URL plus exactly one secret source:
    an inline ``api_key`` (possibly a ``$VAR`` reference), an
    ``api_key_ref`` (``env:<VAR>`` / ``keychain:<name>``), or a dynamic
    ``auth_command``. The secret is resolved lazily — see
    :meth:`Provider.family` and :func:`resolve_secret` — so a family the
    active harness does not consume never forces its secret to exist.

    :param base_url: Endpoint base URL the harness talks to, e.g.
        ``"https://openrouter.ai/api/v1"`` (a gateway) or
        ``"http://localhost:11434/v1"`` (a local Ollama). Required. As
        stored on :attr:`Provider.families` this may still contain a raw
        ``$VAR`` reference; it is expanded by :meth:`Provider.family`.
    :param api_key: Inline static API key, possibly a ``$VAR`` reference
        (expanded by :meth:`Provider.family`), e.g. ``"$OPENROUTER_API_KEY"``
        or a literal ``"sk-or-..."``. Mutually exclusive with
        :attr:`api_key_ref` and :attr:`auth_command`.
    :param api_key_ref: A reference to a secret stored outside the config
        file: ``"env:<VAR>"`` (read from the environment) or
        ``"keychain:<name>"`` (read from the omnigent secret store — see
        :func:`resolve_secret` and :mod:`omnigent.onboarding.secrets`),
        e.g. ``"keychain:anthropic"``. Mutually exclusive with
        :attr:`api_key` and :attr:`auth_command`.
    :param auth_command: Shell command that prints a bearer token, for
        short-lived / dynamic tokens, e.g. ``"my-cli print-token"``.
        Mutually exclusive with :attr:`api_key` and :attr:`api_key_ref`.
    :param wire_api: Wire protocol for the ``openai`` family —
        ``"responses"`` or ``"chat"``. ``None`` lets the consuming harness
        pick its own default. Ignored for the ``anthropic`` family.
    :param models: Map of role/tier to model id, with an optional
        ``default`` key consulted when the spec declares no model, e.g.
        ``{"default": "gpt-4o", "opus": "claude-opus-4"}``.
    :param pricing: Optional custom per-million-token pricing for
        self-hosted models and gateways (e.g., Ollama, vLLM, custom endpoints).
        When configured, this pricing takes precedence over catalog lookup,
        allowing self-hosted providers serving catalog-known model IDs to use
        their own rates. ``None`` (the default) means no custom pricing — falls
        back to catalog. See :class:`ModelPricingConfig`.
    :param context_window: Optional context window size in tokens for the
        default model (e.g. ``1048576`` for a 1M-context gateway model).
        When set, pi-native sessions advertise this limit in ``models.json``
        so Pi does not fall back to its own 128k default.
    :param max_output_tokens: Optional maximum output token count for the
        default model (e.g. ``65536``). When set, pi-native sessions
        advertise this limit in ``models.json`` instead of Pi's 16k default.
    """

    base_url: str
    api_key: str | None = None
    api_key_ref: str | None = None
    auth_command: str | None = None
    wire_api: str | None = None
    models: dict[str, str] = field(default_factory=dict)
    pricing: ModelPricingConfig | None = None
    context_window: int | None = None
    max_output_tokens: int | None = None

    @property
    def default_model(self) -> str | None:
        """Return the family's default model id, or ``None``.

        :returns: The ``models["default"]`` entry, e.g. ``"gpt-4o"``, or
            ``None`` when the family declares no default.
        """
        return self.models.get("default")

    def resolve_model_tier(self, model_id: str) -> str:
        """Resolve a ``models:`` value that names another tier to its id.

        Deployments alias tier names to ids (``deepseek-pro:
        deepseek-v4-pro``) and reference those aliases from other keys
        (``default: deepseek-pro``). Whatever reaches an endpoint — the
        launch model, the picker's shortlist, the spawn env — must be the
        concrete id, never the alias.

        :param model_id: A ``models`` key or value, e.g. ``"deepseek-pro"``.
        :returns: The concrete id the alias chain ends at, e.g.
            ``"deepseek-v4-pro"``; *model_id* unchanged when it names no
            other tier.
        """
        current = model_id
        for _ in range(8):  # bounded: a cyclic alias map must terminate
            alias = self.models.get(current)
            if not isinstance(alias, str) or not alias or alias == current:
                return current
            current = alias
        return model_id


@dataclass(frozen=True)
class ProviderEntry:
    """A named, kind-typed provider from the ``providers:`` config block.

    The :attr:`kind` discriminates how the provider authenticates:

    - ``key`` / ``gateway`` / ``local`` carry :attr:`families` (and no
      :attr:`cli` / :attr:`profile`).
    - ``subscription`` carries :attr:`cli` (``"claude"`` / ``"codex"`` /
      ``"antigravity"`` / ``"copilot"`` / ``"pi"``) and no
      families/base_url — the CLI's own login supplies auth.
    - ``databricks`` carries :attr:`profile` and no families — auth is
      resolved from ``~/.databrickscfg`` + ucode state by the runtime.
    - ``cli-config`` carries :attr:`cli` (``"codex"`` only today) and
      :attr:`model_provider` — the provider definition and credential live
      in the CLI's own config file (``~/.codex/config.toml``); the entry
      just pins which ``[model_providers.X]`` the launch selects.

    :param name: The provider name as keyed under ``providers:``, e.g.
        ``"anthropic"`` or ``"openrouter"``.
    :param kind: The provider kind, one of ``"key"`` / ``"subscription"``
        / ``"gateway"`` / ``"local"`` / ``"databricks"``.
    :param families: Parsed families keyed by family name
        (``"anthropic"`` / ``"openai"``), e.g.
        ``{"openai": FamilyConfig(...)}``. Empty for ``subscription`` /
        ``databricks`` kinds. The ``base_url`` / ``api_key`` values stored
        here may still hold raw ``$VAR`` references — they are expanded
        lazily by :meth:`family`, so consumers should go through
        :meth:`family` rather than indexing :attr:`families` directly.
    :param cli: For ``kind="subscription"`` and ``kind="cli-config"``: the
        CLI whose login / config file carries auth — ``"claude"``,
        ``"codex"``, ``"antigravity"``, ``"copilot"``, or ``"pi"`` for a
        subscription (``cli-config`` supports only ``"codex"`` today).
        ``None`` otherwise.
    :param tenant_allowlist: For ``kind="subscription"`` only: enterprise
        tenant restrictions keyed by config field name (see
        :data:`SUBSCRIPTION_TENANT_ALLOWLIST_FIELDS`), e.g.
        ``{"allowed_workspace_ids": ("workspace-example",)}``. Empty when
        unrestricted. A field set here means a per-user login must belong
        to one of the listed tenants.
    :param profile: For ``kind="databricks"`` only: the Databricks profile
        name from ``~/.databrickscfg``, e.g. ``"oss"``. ``None`` otherwise.
    :param connection: For managed ``kind="databricks"`` providers, ``"databricks"``
        selects the session owner's connection. Mutually exclusive with ``profile``.
    :param model_provider: For ``kind="cli-config"`` only: the custom
        provider id in the CLI's config file that the launch pins, i.e. the
        ``X`` in ``[model_providers.X]``, e.g. ``"Databricks"``. ``None``
        otherwise.
    :param display_name: For ``kind="cli-config"`` only: the provider's
        human display name (the table's ``name`` field, snapshotted at
        adoption), e.g. ``"Databricks Unity Gateway"``. ``None`` otherwise and
        when the table named none.
    :param default_families: The set of model families this provider is
        the **default** for. Sourced from the entry's ``default:`` flag:
        ``true`` → every family it serves (:func:`provider_families`); a
        family name (``default: openai``) or list (``default: [anthropic]``)
        → just those. Empty when not a default. Per-family scoping lets a
        shared provider (gateway / OpenRouter / Databricks) be the default
        for one harness's surface without claiming the other. At most one
        default may serve a given family (enforced in
        :func:`get_default_provider`). See
        :func:`get_default_provider` / :func:`default_provider_for_harness`.
    """

    name: str
    kind: ProviderKind
    families: dict[str, FamilyConfig] = field(default_factory=dict)
    cli: str | None = None
    profile: str | None = None
    connection: str | None = None
    model_provider: str | None = None
    display_name: str | None = None
    default_families: frozenset[str] = frozenset()
    # Databricks Gemini routing is opt-in and has a separate default scope.
    native_gemini: bool = False
    tenant_allowlist: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Hold direct construction to the same rules as config parsing."""
        if self.tenant_allowlist:
            validated = _validated_tenant_allowlist(
                self.name, self.kind, self.cli, dict(self.tenant_allowlist)
            )
            object.__setattr__(self, "tenant_allowlist", validated)
        if self.kind == SUBSCRIPTION_KIND and self.cli == "copilot" and self.default_families:
            raise OmnigentError(
                f"provider {self.name!r}: a 'copilot' subscription cannot be a "
                "family default (it serves no model family).",
                code=ErrorCode.INVALID_INPUT,
            )

    def allowlist_for(self, field_name: str) -> tuple[str, ...] | None:
        """Return the tenant allowlist for *field_name*, or ``None`` if unset.

        :param field_name: Config field name, e.g. ``"allowed_domains"``.
        :returns: The allowed tenant values, or ``None`` when the field is
            not set (no restriction from that field).
        """
        return self.tenant_allowlist.get(field_name)

    def tenant_allowlist_config(self) -> dict[str, list[str]]:
        """Return the allowlist in config shape, for writing back to YAML.

        Fields are included only when set, so merging this into a provider
        entry leaves an unrestricted entry unchanged.

        :returns: ``{field: [value, ...]}``, e.g.
            ``{"allowed_organizations": ["example-org"]}``; ``{}`` when unset.
        """
        return {field_name: list(values) for field_name, values in self.tenant_allowlist.items()}

    @property
    def default(self) -> bool:
        """Whether this provider is the default for any family it serves.

        Backward-compatible accessor: ``True`` iff :attr:`default_families`
        is non-empty. Use :attr:`default_families` when the *which family*
        matters (per-harness defaults).

        :returns: ``True`` when the provider is a default for ≥1 family.
        """
        return bool(self.default_families)

    def family(self, name: str) -> FamilyConfig | None:
        """Return the parsed family for *name* with ``$VAR`` refs expanded.

        Expansion (and the fail-loud check for unresolved variables) is
        deferred to here rather than done at read time, so a provider that
        declares a family the current harness does not consume never forces
        the unused family's env var to exist. Only the family actually
        retrieved is expanded. ``api_key_ref`` is resolved here too via
        :func:`resolve_secret`.

        :param name: Family key, e.g. ``"anthropic"`` or ``"openai"``.
        :returns: The :class:`FamilyConfig` with ``base_url`` resolved and,
            when present, the inline ``api_key`` / ``api_key_ref`` resolved
            into :attr:`FamilyConfig.api_key`. ``None`` when this provider
            does not configure that family.
        :raises OmnigentError: If the family references an unset
            environment variable, or a ``keychain:`` reference names a
            secret that is not stored (see :func:`resolve_secret`).
        """
        raw = self.families.get(name)
        if raw is None:
            return None
        return _expand_family(self.name, name, raw)

    def family_default_model(self, name: str) -> str | None:
        """Return a family's default model id **without** resolving credentials.

        Unlike :meth:`family`, this does not touch ``api_key`` /
        ``api_key_ref`` / ``base_url``, so it never forces a secret to
        exist. Used to pick a default model before the consuming harness
        (and thus the required family) is known.

        :param name: Family key, e.g. ``"openai"`` or ``"anthropic"``.
        :returns: The family's ``models["default"]``, e.g. ``"gpt-4o"``,
            or ``None`` when the family is absent or declares no default.
        """
        raw = self.families.get(name)
        return raw.default_model if raw is not None else None


@dataclass(frozen=True)
class ResolvedCredential:
    """A human-readable description of the active credential for a harness.

    Built by :func:`describe_active_credential` for the ``/model`` readout
    and the ``models`` command. It never carries the secret value — only a
    descriptor of where the secret comes from (:attr:`source`).

    :param provider_name: The active provider's name, e.g. ``"anthropic"``.
    :param kind: The provider's kind, e.g. ``"key"`` or ``"subscription"``.
    :param family: The family selected for the harness (``"anthropic"`` /
        ``"openai"``), or ``None`` for kinds without families
        (``subscription`` / ``databricks``).
    :param model: The resolved model id (override > family default), e.g.
        ``"claude-sonnet-4-6"``, or ``None`` when no model is determinable
        (e.g. a subscription whose model the CLI picks).
    :param source: A non-secret descriptor of where the credential comes
        from, suitable for display, e.g. ``"$ANTHROPIC_API_KEY"``,
        ``"env:ANTHROPIC_API_KEY"``, ``"keychain:anthropic"``,
        ``"claude CLI login"``, or ``"profile: oss"``.
    :param base_url: The endpoint base URL for inline-family kinds, e.g.
        ``"https://openrouter.ai/api/v1"``, or ``None`` for
        ``subscription`` / ``databricks`` kinds (no inline base URL).
    """

    provider_name: str
    kind: ProviderKind
    family: str | None
    model: str | None
    source: str
    base_url: str | None


def resolve_secret(ref: str) -> str:
    """Resolve a secret *ref* into its plaintext value, failing loud.

    Accepts three shapes:

    - ``"env:<VAR>"`` — read ``<VAR>`` from the environment.
    - a bare inline ``$VAR`` / ``${VAR}`` reference — expanded via
      :func:`os.path.expandvars` with an unresolved-variable check.
    - ``"keychain:<name>"`` — read ``<name>`` from the omnigent secret
      store (OS keychain, else a ``0600`` JSON file). The store is
      populated by ``omnigent setup --no-internal-beta`` — see
      :mod:`omnigent.onboarding.secrets`.

    :param ref: The secret reference, e.g. ``"env:OPENROUTER_API_KEY"``,
        ``"$ANTHROPIC_API_KEY"``, or ``"keychain:anthropic"``.
    :returns: The resolved secret value, e.g. ``"sk-or-..."``.
    :raises OmnigentError: If an ``env:`` / ``$VAR`` reference names an
        unset environment variable, or a ``keychain:`` reference names a
        secret that is not stored.
    """
    if ref.startswith("keychain:"):
        name = ref[len("keychain:") :]
        # Imported lazily to avoid a circular import: secrets.py is a leaf
        # module that must not import provider_config.
        from omnigent.onboarding import secrets

        value = secrets.load_secret(name)
        if value is None:
            raise OmnigentError(
                f"no stored secret named {name!r}; run "
                f"`{cli_invocation()} setup --no-internal-beta` to set it.",
                code=ErrorCode.INVALID_INPUT,
            )
        return value
    if ref.startswith("env:"):
        var = ref[len("env:") :]
        resolved = getenv_with_omnigent_prefix(var)
        if resolved is None:
            prefixed = omnigent_prefixed_env_name(var)
            fallback = f" or ${prefixed}" if prefixed != var else ""
            raise OmnigentError(
                f"Unresolved environment variable '${var}' referenced by "
                f"'env:{var}'. Set ${var}{fallback} in the environment.",
                code=ErrorCode.INVALID_INPUT,
            )
        _actual_var, value = resolved
        # Strip surrounding whitespace: a key exported with a stray trailing
        # newline (e.g. ``export KEY=$(cat file)``) must not be forwarded
        # verbatim to a harness/SDK, where the padding fails auth.
        return value.strip()
    # Local import: the spec parser stack is heavy and `omnigent --help` never reaches it.
    from omnigent.spec.parser import check_unresolved_env_vars

    # Bare inline reference, e.g. "$ANTHROPIC_API_KEY" or a literal value.
    expanded = expand_envvars_with_omnigent_prefix(ref)
    check_unresolved_env_vars(ref, expanded)
    return expanded


def _config_path() -> str:
    """Return the path to the global omnigent config file.

    Respects ``$OMNIGENT_CONFIG_HOME`` for test isolation (matching the
    rest of the onboarding layer).

    :returns: Path to ``config.yaml``, e.g.
        ``"/home/u/.omnigent/config.yaml"``.
    """
    config_home = os.environ.get("OMNIGENT_CONFIG_HOME")
    if config_home:
        return os.path.join(config_home, "config.yaml")
    return os.path.join(os.path.expanduser("~"), ".omnigent", "config.yaml")


#: The last global config file parsed: ``(identity, mapping)``, where the identity is
#: the file's path, inode, size, and modification and change times.
_cached_config: tuple[tuple[str, int, int, int, int], dict[str, object]] | None = None
_cached_config_lock = threading.Lock()
#: File timestamps are coarse, so two quick same-size rewrites can share an
#: identity. A file changed more recently than this is re-read on every call.
_CONFIG_SETTLE_NS = 1_000_000_000


def _load_config() -> dict[str, object]:
    """Load and parse the global config file.

    Every policy-engine build and usage update calls this, on each turn and
    tool call, so the parsed file is cached: while the file is unchanged, a
    call costs one ``stat`` and a copy instead of a read and a YAML parse. An
    edit applies on the next call. Each call returns its own deep copy, which
    the caller may mutate.

    :returns: The parsed YAML mapping, or ``{}`` when the file is missing,
        empty, or unreadable.
    """
    global _cached_config
    import yaml

    path = _config_path()
    try:
        # Read the clock before the stat: a slow parse must not make a snapshot
        # that was unsettled when it was taken look settled.
        checked_at_ns = time.time_ns()
        stat = os.stat(path)
    except OSError:
        return {}
    identity = (path, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    with _cached_config_lock:
        cached = _cached_config
    if cached is not None and cached[0] == identity:
        return copy.deepcopy(cached[1])
    try:
        with open(path) as f:
            raw = yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if checked_at_ns - max(stat.st_mtime_ns, stat.st_ctime_ns) < _CONFIG_SETTLE_NS:
        return raw
    with _cached_config_lock:
        _cached_config = (identity, raw)
    return copy.deepcopy(raw)


def _expand(key: str, value: str) -> str:
    """Expand ``$VAR`` references in *value* and fail loud if unresolved.

    :param key: Config key path for error messages, e.g.
        ``"providers.openrouter.openai.api_key"``.
    :param value: The raw value possibly containing ``$VAR`` / ``${VAR}``
        references, e.g. ``"$OPENROUTER_API_KEY"``.
    :returns: The expanded value, e.g. ``"sk-or-..."``.
    :raises OmnigentError: If a referenced variable is unset.
    """
    from omnigent.spec.parser import check_unresolved_env_vars

    expanded = expand_envvars_with_omnigent_prefix(value)
    check_unresolved_env_vars(key, expanded)
    return expanded


def _expand_family(provider_name: str, family_name: str, family: FamilyConfig) -> FamilyConfig:
    """Return a copy of *family* with ``base_url`` + the secret resolved.

    Called by :meth:`ProviderEntry.family` so resolution (and the
    fail-loud checks) happen only for the family a harness actually
    consumes. The inline ``api_key`` (``$VAR``) and ``api_key_ref``
    (``env:`` / ``keychain:``) are both collapsed into the returned
    family's :attr:`FamilyConfig.api_key`; an ``auth_command`` is left
    untouched (resolved at the harness boundary, not here).

    :param provider_name: Owning provider name, e.g. ``"openrouter"``
        (for error messages).
    :param family_name: Family key being expanded, e.g. ``"openai"``.
    :param family: The raw-valued :class:`FamilyConfig` from
        :attr:`ProviderEntry.families`.
    :returns: A new :class:`FamilyConfig` with ``base_url`` expanded and,
        when a static secret source is present, ``api_key`` resolved (with
        ``api_key_ref`` cleared).
    :raises OmnigentError: If a referenced environment variable is unset,
        or a ``keychain:`` reference names a secret that is not stored.
    """
    prefix = f"providers.{provider_name}.{family_name}"
    base_url = _expand(f"{prefix}.base_url", family.base_url)
    if family.api_key is not None:
        api_key = _expand(f"{prefix}.api_key", family.api_key)
        return replace(family, base_url=base_url, api_key=api_key)
    if family.api_key_ref is not None:
        resolved = resolve_secret(family.api_key_ref)
        return replace(family, base_url=base_url, api_key=resolved, api_key_ref=None)
    # auth_command (or, defensively, nothing) — leave the secret slot empty.
    return replace(family, base_url=base_url)


def _parse_family(provider_name: str, family_name: str, raw: dict[str, object]) -> FamilyConfig:
    """Parse one family entry under a provider into a :class:`FamilyConfig`.

    Performs **structural** validation only (required ``base_url``, exactly
    one credential source, valid ``wire_api``). ``$VAR`` references and
    ``api_key_ref`` are left **unresolved** here — resolved lazily by
    :meth:`ProviderEntry.family` via :func:`_expand_family`.

    :param provider_name: Owning provider name, e.g. ``"openrouter"``
        (for error messages).
    :param family_name: Family key being parsed, e.g. ``"openai"``.
    :param raw: The raw family mapping, e.g.
        ``{"base_url": "...", "api_key_ref": "keychain:openrouter",
        "models": {...}}``.
    :returns: A populated :class:`FamilyConfig` whose ``base_url`` /
        ``api_key`` may still contain raw ``$VAR`` references and whose
        ``api_key_ref`` is unresolved.
    :raises OmnigentError: If ``base_url`` is missing, the credential
        sources are not exactly one, or ``wire_api`` is invalid.
    """
    prefix = f"providers.{provider_name}.{family_name}"
    base_url_raw = raw.get("base_url")
    if not isinstance(base_url_raw, str) or not base_url_raw:
        raise OmnigentError(
            f"{prefix}.base_url is required and must be a string.",
            code=ErrorCode.INVALID_INPUT,
        )

    # Exactly one of {api_key, api_key_ref, auth_command} must be set.
    api_key_raw = raw.get("api_key")
    api_key_ref_raw = raw.get("api_key_ref")
    auth_command_raw = raw.get("auth_command")
    present = [
        ("api_key", api_key_raw),
        ("api_key_ref", api_key_ref_raw),
        ("auth_command", auth_command_raw),
    ]
    set_names = [n for n, v in present if isinstance(v, str) and v]
    if len(set_names) > 1:
        raise OmnigentError(
            f"{prefix} must set exactly one of 'api_key', 'api_key_ref', or "
            f"'auth_command', not multiple ({', '.join(set_names)}).",
            code=ErrorCode.INVALID_INPUT,
        )
    if not set_names:
        raise OmnigentError(
            f"{prefix} requires one of 'api_key', 'api_key_ref', or 'auth_command'.",
            code=ErrorCode.INVALID_INPUT,
        )

    # agy sends static keys in x-goog-api-key; token refresh is not supported.
    if family_name == GEMINI_FAMILY and isinstance(auth_command_raw, str) and auth_command_raw:
        raise OmnigentError(
            f"{prefix}.auth_command is not allowed on a 'gemini' family: "
            "native agy requires a static 'api_key' or 'api_key_ref'.",
            code=ErrorCode.INVALID_INPUT,
        )

    api_key = api_key_raw if isinstance(api_key_raw, str) and api_key_raw else None
    api_key_ref = api_key_ref_raw if isinstance(api_key_ref_raw, str) and api_key_ref_raw else None
    # auth_command is a user-controlled shell command, not a secret value,
    # so it is never env-expanded here (it may reference env vars that exist
    # only in the harness subprocess).
    auth_command = (
        auth_command_raw if isinstance(auth_command_raw, str) and auth_command_raw else None
    )

    wire_api_raw = raw.get("wire_api")
    wire_api: str | None = None
    if wire_api_raw is not None:
        wire_api = str(wire_api_raw)
        if wire_api not in _VALID_WIRE_API:
            raise OmnigentError(
                f"{prefix}.wire_api must be one of {_VALID_WIRE_API}, got {wire_api!r}.",
                code=ErrorCode.INVALID_INPUT,
            )

    models_raw = raw.get("models")
    models = (
        {str(k): str(v) for k, v in models_raw.items()} if isinstance(models_raw, dict) else {}
    )

    # Parse optional custom pricing for self-hosted models
    pricing_raw = raw.get("pricing")
    pricing: ModelPricingConfig | None = None
    if pricing_raw is not None:
        if not isinstance(pricing_raw, dict):
            raise OmnigentError(
                f"{prefix}.pricing must be a mapping, got {type(pricing_raw).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
        input_price = pricing_raw.get("input_per_million")
        output_price = pricing_raw.get("output_per_million")
        if input_price is None or output_price is None:
            raise OmnigentError(
                f"{prefix}.pricing requires both 'input_per_million' and "
                "'output_per_million' fields.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            pricing = ModelPricingConfig(
                input_per_million=float(input_price),
                output_per_million=float(output_price),
                cache_read_per_million=(
                    float(pricing_raw["cache_read_per_million"])
                    if "cache_read_per_million" in pricing_raw
                    else None
                ),
                cache_write_per_million=(
                    float(pricing_raw["cache_write_per_million"])
                    if "cache_write_per_million" in pricing_raw
                    else None
                ),
            )
        except ValueError as exc:
            raise OmnigentError(
                f"{prefix}.pricing: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc

    context_window_raw = raw.get("context_window")
    context_window: int | None = None
    if context_window_raw is not None:
        if not isinstance(context_window_raw, int) or context_window_raw <= 0:
            raise OmnigentError(
                f"{prefix}.context_window must be a positive integer, got {context_window_raw!r}.",
                code=ErrorCode.INVALID_INPUT,
            )
        context_window = context_window_raw

    max_output_tokens_raw = raw.get("max_output_tokens")
    max_output_tokens: int | None = None
    if max_output_tokens_raw is not None:
        if not isinstance(max_output_tokens_raw, int) or max_output_tokens_raw <= 0:
            raise OmnigentError(
                f"{prefix}.max_output_tokens must be a positive integer, "
                f"got {max_output_tokens_raw!r}.",
                code=ErrorCode.INVALID_INPUT,
            )
        max_output_tokens = max_output_tokens_raw

    return FamilyConfig(
        base_url=base_url_raw,
        api_key=api_key,
        api_key_ref=api_key_ref,
        auth_command=auth_command,
        wire_api=wire_api,
        models=models,
        pricing=pricing,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
    )


def _parse_default_families(
    name: str, default_raw: object, served: set[str], *, pi_capable: bool = False
) -> frozenset[str]:
    """Resolve a raw ``default:`` value into the scopes it applies to.

    Accepts every form the config can carry:

    - ``True`` / ``"true"`` → every family the provider serves.
    - ``False`` / ``"false"`` / absent / ``""`` → not a default.
    - a family name (``"openai"``) → just that family.
    - a list of family names (``["anthropic", "openai"]``) → those.

    A pi-capable provider may additionally name the :data:`PI_SURFACE`
    scope explicitly (``default: ["anthropic", "pi"]``). ``default: true``
    deliberately does **not** expand to the pi scope: ``true`` means "all
    families served", and two coexisting ``default: true`` providers (one
    per family) are valid — if ``true`` claimed pi on both, they would
    collide on the pi slot. The pi scope is only ever claimed explicitly.

    :param name: Provider name, for error messages.
    :param default_raw: The raw ``default`` value from the entry.
    :param served: The model families this provider actually serves; a
        default may only name these (plus ``"pi"`` when *pi_capable*).
    :param pi_capable: Whether this provider's kind can drive the pi
        harness (every kind except ``subscription``), allowing an explicit
        ``"pi"`` in the default scope.
    :returns: The (validated) scopes the provider is the default for.
    :raises OmnigentError: If ``default`` is an unsupported type, or names
        a scope the provider does not serve.
    """
    if default_raw is None or default_raw is False:
        return frozenset()
    if default_raw is True:
        return frozenset(served)
    if isinstance(default_raw, str):
        token = default_raw.strip().lower()
        if token in ("", "false"):
            return frozenset()
        if token == "true":
            return frozenset(served)
        requested = {default_raw.strip()}
    elif isinstance(default_raw, (list, tuple)):
        requested = {str(f).strip() for f in default_raw}
    else:
        raise OmnigentError(
            f"provider {name!r}: 'default' must be true/false, a family name, "
            f"or a list of family names, got {default_raw!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    # pi is a valid default scope only when the provider is a pi-capable KIND
    # (``pi_capable``) AND serves a pi-capable FAMILY (anthropic/openai). A
    # gemini-only key is an inline kind (``pi_capable=True``) but serves only
    # the Gemini surface, so it must NOT accept a pi scope — this mirrors
    # ``provider_families`` and rejects a hand-edited ``default: ["gemini",
    # "pi"]`` at parse time (parity with how a subscription's pi scope is
    # rejected), rather than failing loudly only at pi launch.
    pi_ok = pi_capable and (bool(served & frozenset(_PI_FALLBACK_FAMILIES)) or not served)
    allowed = served | {PI_SURFACE} if pi_ok else served
    invalid = requested - allowed
    if invalid:
        raise OmnigentError(
            f"provider {name!r}: 'default' names {sorted(invalid)}, which it does "
            f"not serve (serves {sorted(allowed)}).",
            code=ErrorCode.INVALID_INPUT,
        )
    return frozenset(requested)


def _default_raw_value(default_families: frozenset[str], served: set[str]) -> object:
    """Render *default_families* back to the most compact config form.

    Inverse of :func:`_parse_default_families`: the whole served set →
    ``True`` (stays correct if the provider later serves more families is
    NOT a concern — we re-render on each write); a single family → its
    name; several → a sorted list; none → ``None`` (caller omits the key).

    :param default_families: The scopes the provider is the default for.
    :param served: The scopes the provider serves (may include ``"pi"``).
    :returns: ``True``, a family-name ``str``, a sorted ``list[str]``, or
        ``None`` when not a default.
    """
    if not default_families:
        return None
    # ``True`` round-trips as "all model families served" and never claims
    # the pi scope (see _parse_default_families), so a default set that
    # includes pi must stay explicit — rendering it as ``True`` would drop
    # the pi scope on the next parse.
    if PI_SURFACE not in default_families and default_families == frozenset(served) - {PI_SURFACE}:
        return True
    if len(default_families) == 1:
        return next(iter(default_families))
    return sorted(default_families)


def _default_is_set(default_raw: object) -> bool:
    """Whether a raw ``default:`` value claims any default scope.

    Mirrors the unset forms :func:`_parse_default_families` accepts
    (absent / ``false`` / ``""`` / empty list); anything else — including
    an invalid type — counts as set.
    """
    if default_raw is None or default_raw is False:
        return False
    if isinstance(default_raw, str):
        return default_raw.strip().lower() not in ("", "false")
    if isinstance(default_raw, (list, tuple)):
        return len(default_raw) > 0
    return True


def _parse_tenant_allowlist(
    name: str, kind: str, cli: str | None, raw: dict[str, object]
) -> dict[str, tuple[str, ...]]:
    """Extract and validate any tenant-allowlist fields present on *raw*."""
    present_fields = {
        field_name: raw[field_name]
        for field_name in _ALL_TENANT_ALLOWLIST_FIELDS
        if field_name in raw
    }
    return _validated_tenant_allowlist(name, kind, cli, present_fields)


def _parse_provider(name: str, raw: dict[str, object]) -> ProviderEntry:
    """Parse one entry under ``providers:`` into a :class:`ProviderEntry`.

    Dispatches on the entry's ``kind:``. ``key`` / ``gateway`` / ``local``
    require at least one family; ``subscription`` requires a ``cli``;
    ``databricks`` requires a ``profile``.

    :param name: The provider name keyed under ``providers:``, e.g.
        ``"anthropic"``.
    :param raw: The raw provider mapping, e.g.
        ``{"kind": "subscription", "cli": "claude"}``.
    :returns: A populated :class:`ProviderEntry`.
    :raises OmnigentError: If ``kind`` is missing/invalid or the
        kind-specific required fields are absent.
    """
    kind_raw = raw.get("kind")
    if not isinstance(kind_raw, str) or kind_raw not in _VALID_KINDS:
        raise OmnigentError(
            f"provider {name!r}: 'kind' is required and must be one of "
            f"{_VALID_KINDS}, got {kind_raw!r}.",
            code=ErrorCode.INVALID_INPUT,
        )
    kind: ProviderKind = kind_raw  # type: ignore[assignment]  # validated against _VALID_KINDS above

    # The (possibly family-scoped) default flag — resolved per-kind below
    # once the served families are known. The repo's YAML loader strips
    # implicit scalar resolvers (the Norway-problem guard in
    # omnigent/inner/loader.py), so a YAML ``default: true`` arrives as
    # the string ``"true"``; the programmatic config-writing path uses a
    # real bool / family-name / list — :func:`_parse_default_families`
    # accepts all forms. The per-family "at most one default per family"
    # invariant is enforced in :func:`get_default_provider`.
    default_raw = raw.get("default")

    if kind != SUBSCRIPTION_KIND:
        # Tenant allowlists restrict per-user CLI logins; on any other kind
        # they would be silently inert, so reject rather than ignore them.
        _parse_tenant_allowlist(name, kind, None, raw)

    if kind == SUBSCRIPTION_KIND:
        cli_raw = raw.get("cli")
        if not isinstance(cli_raw, str) or not cli_raw:
            raise OmnigentError(
                f"provider {name!r}: a 'cli' (e.g. 'claude' or 'codex') is "
                "required when kind is 'subscription'.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A subscription serves the family its CLI implies (claude→anthropic,
        # codex→openai, antigravity→gemini); copilot and pi serve no model
        # family directly — pi is pi-capable so it can claim the pi scope
        # explicitly, signalling "use Pi's own native auth"; an unknown CLI
        # serves nothing.
        served = set(_SUBSCRIPTION_CLI_FAMILIES.get(cli_raw, frozenset()))
        if cli_raw == "copilot" and _default_is_set(default_raw):
            raise OmnigentError(
                f"provider {name!r}: a 'copilot' subscription cannot be a family "
                "default (it serves no model family); remove 'default'.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Non-pi subscriptions are locked to their own CLIs and cannot drive
        # pi. A pi subscription explicitly opts into Pi's own native auth
        # and may default the pi surface (pi_capable=True, served={}).
        return ProviderEntry(
            name=name,
            kind=kind,
            cli=cli_raw,
            tenant_allowlist=_parse_tenant_allowlist(name, kind, cli_raw, raw),
            default_families=_parse_default_families(
                name, default_raw, served, pi_capable=(cli_raw == "pi")
            ),
        )

    if kind == CLI_CONFIG_KIND:
        cli_raw = raw.get("cli")
        # Only codex has a model_provider concept; a claude analog (e.g. an
        # wrapper-written settings.json) would be a different mechanism and a
        # deliberate extension, not a value to silently accept here.
        if cli_raw != "codex":
            raise OmnigentError(
                f"provider {name!r}: kind 'cli-config' requires cli: 'codex' "
                f"(the only CLI with config-file model providers), got {cli_raw!r}.",
                code=ErrorCode.INVALID_INPUT,
            )
        model_provider_raw = raw.get("model_provider")
        if not isinstance(model_provider_raw, str) or not model_provider_raw:
            raise OmnigentError(
                f"provider {name!r}: a 'model_provider' (the [model_providers.X] "
                "id in ~/.codex/config.toml, e.g. 'Databricks') is required when "
                "kind is 'cli-config'.",
                code=ErrorCode.INVALID_INPUT,
            )
        display_name_raw = raw.get("display_name")
        return ProviderEntry(
            name=name,
            kind=kind,
            cli=cli_raw,
            model_provider=model_provider_raw,
            display_name=display_name_raw if isinstance(display_name_raw, str) else None,
            # A codex cli-config provider serves the openai surface, like a codex
            # subscription. It may ALSO claim the pi scope (``default: [openai,
            # pi]``) because a Databricks Unity Gateway is pi-consumable (Pi speaks
            # its Anthropic surface natively). This is allowed structurally —
            # without reading the ambient ~/.codex/config.toml at parse — so a
            # user can pin pi→Databricks; whether the pinned provider is a *real*
            # Databricks gateway is validated at pi launch, which falls back to
            # Pi's own login when it is not (see :func:`_cli_config_serves_pi`
            # and ``resolve_pi_native_provider``). A codex subscription stays
            # pi-incapable (its ``default: pi`` is still rejected at parse).
            default_families=_parse_default_families(
                name, default_raw, {OPENAI_FAMILY}, pi_capable=True
            ),
        )

    if kind == DATABRICKS_KIND:
        profile_raw = raw.get("profile")
        connection_raw = raw.get("connection")
        if connection_raw is not None and (
            connection_raw != "databricks" or profile_raw is not None
        ):
            raise OmnigentError(
                f"provider {name!r}: use exactly one of profile or connection: databricks.",
                code=ErrorCode.INVALID_INPUT,
            )
        if connection_raw is None and (not isinstance(profile_raw, str) or not profile_raw):
            raise OmnigentError(
                f"provider {name!r}: a profile or connection: databricks is required.",
                code=ErrorCode.INVALID_INPUT,
            )
        native_gemini = raw.get("native_gemini", False)
        if not isinstance(native_gemini, bool):
            raise OmnigentError(
                f"provider {name!r}: native_gemini must be a boolean", code=ErrorCode.INVALID_INPUT
            )
        if native_gemini and connection_raw is not None:
            raise OmnigentError(
                f"provider {name!r}: native Gemini requires a local Databricks profile; "
                "connection: databricks is not supported. Use omni setup on the host.",
                code=ErrorCode.INVALID_INPUT,
            )
        served = {GEMINI_FAMILY} if native_gemini else set(_PI_FALLBACK_FAMILIES)
        return ProviderEntry(
            name=name,
            kind=kind,
            profile=profile_raw if isinstance(profile_raw, str) else None,
            connection=connection_raw,
            native_gemini=native_gemini,
            default_families=_parse_default_families(
                name, default_raw, served, pi_capable=not native_gemini
            ),
        )

    # Inline-family kinds: key / gateway / local.
    families: dict[str, FamilyConfig] = {}
    for family_name in _VALID_FAMILIES:
        family_raw = raw.get(family_name)
        if isinstance(family_raw, dict):
            families[family_name] = _parse_family(name, family_name, family_raw)
    if not families:
        raise OmnigentError(
            f"provider {name!r} (kind {kind!r}) configures no "
            "'anthropic', 'openai', or 'gemini' family.",
            code=ErrorCode.INVALID_INPUT,
        )
    served_for_default = set(families)
    if kind in {GATEWAY_KIND, LOCAL_KIND} and (
        default_raw is True
        or (isinstance(default_raw, str) and default_raw.strip().lower() == "true")
    ):
        # Legacy gateway/local Gemini blocks must not take over agy on upgrade.
        served_for_default.discard(GEMINI_FAMILY)
    return ProviderEntry(
        name=name,
        kind=kind,
        families=families,
        default_families=_parse_default_families(
            name, default_raw, served_for_default, pi_capable=True
        ),
    )


def load_config() -> dict[str, object]:
    """Load the global ``~/.omnigent/config.yaml`` mapping.

    Public entry point for callers (e.g. the runtime spawn-env builders)
    that need to pass the parsed config into :func:`load_providers` /
    :func:`default_provider_for_harness`. Respects
    ``$OMNIGENT_CONFIG_HOME`` for test isolation, exactly like the rest
    of the onboarding layer, so a single set of providers drives both the
    readout and the routing path.

    :returns: The parsed config mapping, e.g.
        ``{"providers": {"openrouter": {"kind": "gateway", ...}}}``, or
        ``{}`` when the config file is missing, empty, or unreadable.
    """
    from omnigent.inference_config import load_runtime_inference_config

    return load_runtime_inference_config()


def load_providers(config: dict[str, object]) -> dict[str, ProviderEntry]:
    """Parse the ``providers:`` block of *config* into named entries.

    :param config: The parsed ``~/.omnigent/config.yaml`` mapping, e.g.
        ``{"providers": {"anthropic": {"kind": "key", ...}}, "auth": {...}}``.
    :returns: Providers keyed by name, e.g.
        ``{"anthropic": ProviderEntry(...)}``. Empty when no ``providers:``
        block is present.
    :raises OmnigentError: If any provider entry is malformed.
    """
    providers_raw = config.get("providers")
    if not isinstance(providers_raw, dict):
        return {}
    result: dict[str, ProviderEntry] = {}
    for name, raw in providers_raw.items():
        if not isinstance(raw, dict):
            raise OmnigentError(
                f"provider {str(name)!r} must be a mapping.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Forward compatibility: a ``cli-config`` entry naming a CLI this build
        # doesn't drive (e.g. a ``cli: claude`` gateway written by a newer
        # build) is SKIPPED, not fatal. Raising here would propagate out of the
        # whole parse and fail turn setup on every harness — the version-skew
        # break that took down released runners. One unknown provider is
        # ignored; the rest of the config still loads.
        if (
            raw.get("kind") == CLI_CONFIG_KIND
            and raw.get("cli") not in _CLI_CONFIG_RECOGNIZED_CLIS
        ):
            _logger.warning(
                "provider %r: ignoring cli-config entry for unrecognized cli %r "
                "(a newer build may understand it; this build drives %s).",
                str(name),
                raw.get("cli"),
                sorted(_CLI_CONFIG_RECOGNIZED_CLIS),
            )
            continue
        result[str(name)] = _parse_provider(str(name), raw)
    return result


def provider_credential_env_vars(
    config: dict[str, object], *, include_dollar_key_refs: bool = False
) -> frozenset[str]:
    """Return the env var names referenced by provider ``api_key_ref`` entries.

    Scans all inline-family providers (``key`` / ``gateway`` / ``local``) in
    *config* and collects the names of environment variables they reference for
    credentials, including the ``OMNIGENT_``-prefixed alias for each.  Two
    reference shapes are recognised:

    - ``api_key_ref: env:<VAR>`` — the explicit env-ref form.
    - ``api_key: $VAR`` / ``api_key: ${VAR}`` — an inline ``$VAR`` reference
      stored in the raw ``api_key`` field before lazy expansion.

    This is used by the runner-spawn layer to automatically forward custom
    credential env vars into the runner subprocess without requiring the user
    to list them in ``OMNIGENT_RUNNER_ENV_PASSTHROUGH`` by hand.

    Saved sandbox profiles also include dollar references in ``api_key_ref``
    when ``include_dollar_key_refs`` is enabled. ``keychain:`` refs resolve
    through the secret store and are never env vars.  ``auth_command`` is a
    shell command, not a static env var.  ``base_url`` env-refs are omitted
    because the URL is not a credential.

    :param config: The parsed ``~/.omnigent/config.yaml`` mapping.
    :param include_dollar_key_refs: Forward dollar-style ``api_key_ref`` entries
        from a saved sandbox profile; defaults to legacy forwarding behavior.
    :returns: Env var names (and their ``OMNIGENT_`` aliases) that provider
        credential fields reference, e.g.
        ``frozenset({"MY_TOKEN", "OMNIGENT_MY_TOKEN"})``.
    """
    names: set[str] = set()
    for entry in load_providers(config).values():
        for family in entry.families.values():
            # api_key_ref: env:VAR — explicit env reference.
            if family.api_key_ref is not None and family.api_key_ref.startswith("env:"):
                var = family.api_key_ref[len("env:") :]
                for n in env_names_with_omnigent_prefix(var):
                    names.add(n)
            # api_key: $VAR or ${VAR} — inline $VAR reference (unresolved at
            # parse time; expanded lazily by _expand_family).
            dollar_refs = [family.api_key]
            if (
                include_dollar_key_refs
                and family.api_key_ref is not None
                and family.api_key_ref.startswith("$")
            ):
                dollar_refs.append(family.api_key_ref)
            for reference in dollar_refs:
                if reference is None:
                    continue
                for match in _ENV_REF_RE.finditer(reference):
                    var = match.group(1) or match.group(2)
                    for n in env_names_with_omnigent_prefix(var):
                        names.add(n)
    return frozenset(names)


def harness_family(harness: str) -> str | None:
    """Return the single model family a harness consumes, or ``None``.

    Public accessor for the canonical harness→family map. ``None`` means
    the harness is unmapped or spans both families (e.g. ``pi``), so callers
    filtering by surface should treat ``None`` as "both / no single family".

    :param harness: The canonical harness name, e.g. ``"codex"`` or ``"pi"``.
    :returns: ``"anthropic"`` / ``"openai"`` for a single-family harness, or
        ``None`` for an unmapped / both-family harness.
    """
    return _HARNESS_FAMILY.get(harness)


def _cli_config_serves_pi(entry: ProviderEntry) -> bool:
    """Return whether a ``cli-config`` *entry* can drive the ``pi`` harness.

    Most ``cli-config`` providers (a custom codex ``[model_providers.X]``) are
    unusable outside their own CLI, so they never serve pi. The exception is a
    Databricks Unity Gateway: it exposes an Anthropic Messages surface Pi speaks
    natively, and :func:`omnigent.harnesses.pi_native.credentials._cli_config_pi_provider`
    translates it into a Pi gateway config (and the gateway-harness pi path
    routes it too — see ``configure_agent_harness_with_provider``). So a
    cli-config provider serves pi *iff* it is a pi-consumable Databricks gateway.

    The capability check lives in :mod:`omnigent.harnesses.pi_native.credentials` (the
    single source of truth, alongside the gateway-URL allowlist and the codex
    transport reader). It is imported **lazily** here: ``pi_native_credentials``
    imports this module at top level, so a top-level import back would cycle;
    by call time both modules are fully loaded, so the lazy import is safe.

    :param entry: The provider entry to classify.
    :returns: ``True`` iff *entry* is a ``cli-config`` Databricks Unity Gateway
        Pi can route through.
    """
    if entry.kind != CLI_CONFIG_KIND:
        return False
    from omnigent.harnesses.pi_native.credentials import cli_config_pi_provider_capable

    return cli_config_pi_provider_capable(entry)


def provider_families(entry: ProviderEntry) -> frozenset[str]:
    """Return the model families *entry* can serve.

    Defaults are scoped **per family** (the Claude/``anthropic`` surface
    vs the Codex/``openai`` surface), mirroring how multi-model tools key
    defaults by purpose (Zed's per-feature model pointers, Continue's
    per-role models, Goose's lead/worker). This reports which families a
    provider is a default *candidate* for:

    - ``key`` / ``gateway`` / ``local``: the families it declares inline,
      plus the :data:`PI_SURFACE` scope (pi consumes either family).
    - ``subscription`` / ``cli-config``: derived from the CLI — ``claude``
      serves the ``anthropic`` surface, ``codex`` serves the ``openai``
      surface, ``antigravity`` serves the ``gemini`` surface, ``pi``
      serves only the :data:`PI_SURFACE` scope (signals "use Pi's own
      native auth"). ``copilot`` and other CLIs serve nothing.
    - ``databricks``: Gemini only when ``native_gemini`` is enabled;
      otherwise both families plus pi — ucode routes the Claude,
      Codex, and pi surfaces.

    :param entry: The provider entry to classify.
    :returns: The scope names this provider can be the default for, e.g.
        ``frozenset({"anthropic"})`` for a Claude subscription, or
        ``frozenset({"anthropic", "openai", "pi"})`` for a Databricks
        profile.
    """
    if entry.kind == BEDROCK_KIND:
        # Bedrock mode is native-``omnigent claude`` only — the in-process /
        # gateway harnesses (incl. pi) reject it (see
        # configure_agent_harness_with_provider). Surface only its real
        # family (anthropic), never the pi scope.
        return frozenset(entry.families)
    if entry.kind in (KEY_KIND, GATEWAY_KIND, LOCAL_KIND):
        served = frozenset(entry.families)
        # pi consumes the anthropic / openai families only — a gemini-only key
        # serves just the Gemini surface, never pi (see ``_PI_FALLBACK_FAMILIES``).
        # Granting pi here would let the add flow auto-default pi to a gemini key
        # and let set_default_provider accept a pi scope for it, both of which
        # break pi launch. A multi-family key keeps pi via its anthropic/openai
        # family.
        if served & frozenset(_PI_FALLBACK_FAMILIES):
            return served | {PI_SURFACE}
        return served
    if entry.kind in (SUBSCRIPTION_KIND, CLI_CONFIG_KIND):
        if entry.cli == "pi":
            # A pi subscription signals "use Pi's own native auth" — it serves
            # only the pi scope (no model family directly).
            return frozenset({PI_SURFACE})
        if entry.cli == "codex":
            # A codex *cli-config* provider may ALSO serve pi: a Databricks AI
            # Gateway exposes an Anthropic Messages surface Pi speaks natively
            # (pi-native translates it via ``_cli_config_pi_provider``; the
            # gateway-harness pi path routes it via
            # ``configure_agent_harness_with_provider``). This is reported at the
            # KIND level — structurally, without reading the ambient
            # ~/.codex/config.toml — so ``provider_families`` stays pure (the
            # setup menus / ``set_default_provider`` may offer/accept the pi
            # scope for a codex cli-config). Whether the pinned provider is a
            # *real* Databricks gateway is validated at resolution time
            # (``default_provider_for_harness`` fallback + the pi launch), which
            # falls back gracefully when it is not. A codex *subscription* never
            # serves pi — a CLI login is unusable outside its own CLI.
            if entry.kind == CLI_CONFIG_KIND:
                return frozenset({OPENAI_FAMILY, PI_SURFACE})
            return frozenset({OPENAI_FAMILY})
        # claude→anthropic, antigravity→gemini; copilot/unknown serve nothing.
        return _SUBSCRIPTION_CLI_FAMILIES.get(entry.cli or "", frozenset())
    if entry.kind == DATABRICKS_KIND:
        served = frozenset(_PI_FALLBACK_FAMILIES) | {PI_SURFACE}
        return frozenset({GEMINI_FAMILY}) if entry.native_gemini else served
    return frozenset()


def get_default_provider(config: dict[str, object], family: str) -> ProviderEntry | None:
    """Return the ``default: true`` provider serving *family*, if any.

    Defaults are per-family: a Claude (``anthropic``) default and a Codex
    (``openai``) default coexist independently. At most one default may
    serve a given family.

    :param config: The parsed config mapping (``providers:`` block).
    :param family: The scope to resolve a default for, ``"anthropic"``,
        ``"openai"``, or the explicit :data:`PI_SURFACE` scope (``"pi"``).
    :returns: The default :class:`ProviderEntry` serving *family*, or
        ``None`` when none is marked default for it.
    :raises OmnigentError: If any provider is malformed, or more than one
        ``default: true`` provider serves *family*.
    """
    candidates = [
        entry for entry in load_providers(config).values() if family in entry.default_families
    ]
    if not candidates:
        return None
    if len(candidates) > 1:
        names = ", ".join(sorted(e.name for e in candidates))
        raise OmnigentError(
            f"multiple providers set 'default: true' for the {family!r} family "
            f"({names}); at most one may be the default per family.",
            code=ErrorCode.INVALID_INPUT,
        )
    return candidates[0]


def first_available_provider(config: dict[str, object], family: str) -> ProviderEntry | None:
    """
    Return the first configured provider that can serve *family*, or ``None``.

    Unlike :func:`get_default_provider` (which requires an explicit
    ``default:``), this returns the first provider whose served families
    include *family* regardless of default status — the credential a launch
    falls back to when no default is configured for the family. Shared by the
    runtime spawn-env builders (so a head still launches) and the REPL startup
    creds line (so the readout names exactly what the launch will use), keeping
    the two provably in agreement.

    :param config: The parsed config mapping, optionally merged with ambient
        detections (:func:`effective_config_with_detected`).
    :param family: The model family / surface, e.g. ``"openai"`` or
        :data:`PI_SURFACE`.
    :returns: The first :class:`ProviderEntry` serving *family*, in config
        order, or ``None`` when none serves it.
    """
    for entry in load_providers(config).values():
        if family in provider_families(entry):
            return entry
    return None


def default_provider_for_harness(config: dict[str, object], harness: str) -> ProviderEntry | None:
    """Return the default provider for *harness* (resolving its family).

    Maps the harness to its family (claude-sdk/native-claude→anthropic;
    codex/native-codex/openai-agents→openai) and returns that family's
    default. The ``pi`` harness (and any unmapped harness) consumes both
    families: an explicit :data:`PI_SURFACE` default wins; otherwise it
    falls back to the ``anthropic`` then ``openai`` family default,
    skipping ``subscription`` and ``bedrock`` defaults (a CLI login is
    unusable outside its own CLI, and ``bedrock`` is native-``omnigent
    claude`` only — routing pi to either fails). A ``cli-config`` default is
    skipped UNLESS it is a pi-consumable Databricks Unity Gateway (see
    :func:`_cli_config_serves_pi`): such a gateway exposes an Anthropic
    surface Pi speaks natively, so pi-native translates it
    (``_cli_config_pi_provider``) and the gateway-harness pi path routes it
    (``configure_agent_harness_with_provider``). A non-Databricks cli-config
    still falls through (it can't serve pi).

    :param config: The parsed config mapping (``providers:`` block).
    :param harness: The canonical harness name, e.g. ``"claude-sdk"`` or
        ``"pi"``.
    :returns: The default :class:`ProviderEntry` for that harness's family,
        or ``None`` when none is configured.
    :raises OmnigentError: If a provider is malformed, or more than one
        default serves the resolved family.
    """
    family = _HARNESS_FAMILY.get(harness)
    if family is not None:
        return get_default_provider(config, family)
    # Unmapped (e.g. pi): an explicit pi-scope default is authoritative.
    explicit = get_default_provider(config, PI_SURFACE)
    if explicit is not None:
        return explicit
    # Fall back across the pi-capable surfaces — prefer anthropic's default,
    # and skip the CLI-bound kinds (unusable outside their own CLI). Gemini is
    # excluded (a gemini key serves only the Gemini surface, never pi).
    for fam in _PI_FALLBACK_FAMILIES:
        provider = get_default_provider(config, fam)
        if provider is None:
            continue
        # Subscription logins live in the claude/codex CLI's own login, which
        # an unmapped harness doesn't wrap; a bedrock provider is
        # native-``omnigent claude`` only (configure_agent_harness_with_provider
        # raises for it). Neither can serve pi, so skip them and fall through —
        # otherwise a bedrock Claude default would turn a working pi run (own
        # login) into a hard error.
        if provider.kind in (SUBSCRIPTION_KIND, BEDROCK_KIND):
            continue
        # A cli-config provider pins a model_provider in the codex CLI's own
        # config.toml. Most such pins are unusable outside codex, BUT a
        # Databricks Unity Gateway exposes an Anthropic surface Pi speaks natively
        # (translated by ``_cli_config_pi_provider`` for pi-native, and routed
        # by ``configure_agent_harness_with_provider`` for the gateway-harness
        # pi path). Route pi to it rather than skipping; a non-Databricks
        # cli-config still falls through (it can't serve pi).
        if provider.kind == CLI_CONFIG_KIND and not _cli_config_serves_pi(provider):
            continue
        return provider
    return None


def surface_default_provider(config: dict[str, object], surface: str) -> ProviderEntry | None:
    """Return the *effective* default provider for a harness surface.

    The display-side companion to :func:`default_provider_for_harness`,
    keyed by surface name rather than harness id: the ``anthropic`` /
    ``openai`` surfaces resolve their explicit per-family default, and the
    :data:`PI_SURFACE` surface resolves the pi harness's effective default
    (explicit pi scope, else the cross-family fallback). Used by the
    ``setup`` harness menus and the REPL startup header so every surface
    shows the provider its harness would actually route through.

    :param config: The parsed config mapping (``providers:`` block).
    :param surface: ``"anthropic"``, ``"openai"``, or ``"pi"``.
    :returns: The effective default :class:`ProviderEntry` for *surface*,
        or ``None`` when none resolves.
    :raises OmnigentError: If a provider is malformed, or more than one
        default serves a scope.
    """
    if surface == PI_SURFACE:
        return default_provider_for_harness(config, PI_SURFACE)
    return get_default_provider(config, surface)


def surface_default_model(entry: ProviderEntry, surface: str) -> str | None:
    """Return the default model *entry* yields for a harness surface.

    For a model family this is that family's ``models.default``. For the
    :data:`PI_SURFACE` surface — pi consumes whichever family supplies its
    credential, anthropic preferred (see :func:`_family_for_harness`) —
    it is the first configured family's default in that same order.

    :param entry: The provider entry whose model is displayed.
    :param surface: ``"anthropic"``, ``"openai"``, or ``"pi"``.
    :returns: The default model id, e.g. ``"claude-sonnet-4-6"``, or
        ``None`` when the relevant family declares no default (or, for
        ``subscription`` / ``databricks`` kinds, always — the CLI /
        profile picks the model).
    """
    if surface != PI_SURFACE:
        return entry.family_default_model(surface)
    for family_name in _PI_FALLBACK_FAMILIES:
        if family_name in entry.families:
            return entry.family_default_model(family_name)
    return None


def _family_for_harness(provider: ProviderEntry, harness: str) -> str | None:
    """Pick the family name *provider* exposes for *harness*.

    Uses the canonical harness→family map; for the ``pi`` harness (which
    consumes both families) or an unmapped harness, falls back to whichever
    single family the provider configures (anthropic preferred).

    :param provider: The active provider entry.
    :param harness: The canonical harness name, e.g. ``"claude-sdk"`` or
        ``"pi"``.
    :returns: ``"anthropic"`` / ``"openai"`` when the provider configures a
        matching family, else ``None``.
    """
    preferred = _HARNESS_FAMILY.get(harness)
    if preferred is not None and preferred in provider.families:
        return preferred
    if preferred is not None:
        # Harness wants a specific family the provider does not configure.
        return None
    # Unmapped harness (e.g. "pi"): use anthropic if present, else openai.
    # Gemini is excluded (it never drives pi).
    for family_name in _PI_FALLBACK_FAMILIES:
        if family_name in provider.families:
            return family_name
    return None


def _source_descriptor(family: FamilyConfig) -> str:
    """Return a non-secret descriptor of a family's credential source.

    :param family: The (raw, unexpanded) family config.
    :returns: A display string, e.g. ``"$ANTHROPIC_API_KEY"``,
        ``"env:OPENROUTER_API_KEY"``, ``"keychain:anthropic"``, or an
        auth-command descriptor like ``"auth_command: my-cli token"``.
    :raises OmnigentError: If the family has no credential source (should
        not happen post-parse).
    """
    if family.api_key is not None:
        # Show the $VAR reference verbatim, not the resolved secret.
        return family.api_key
    if family.api_key_ref is not None:
        return family.api_key_ref
    if family.auth_command is not None:
        return f"auth_command: {family.auth_command}"
    raise OmnigentError(
        "provider family has no credential source.",
        code=ErrorCode.INVALID_INPUT,
    )


def harness_owns_its_credential(harness: str) -> bool:
    """Whether *harness* carries its own auth, so Omnigent resolves none.

    True for ACP-backed harnesses whose spawn wires no Omnigent provider
    (``acp``/``acp:<slug>``, goose, and unmapped community ACP plugins):
    the external agent authenticates itself, so describing an Omnigent
    provider for one would name a credential the session never uses. Also
    true for ``genie``, which runs on the workspace and model its own
    onboarding configured.

    A harness mapped in :data:`_HARNESS_FAMILY` is provider-routed at spawn
    (e.g. qwen consumes the openai family via its gateway env) even when its
    capability record declares own-auth for the unconfigured fallback, so it
    is never declined here — its family default is genuinely what it runs on.

    :param harness: The harness name, canonical or ``acp:<slug>``.
    :returns: ``True`` when the harness owns its own credential.
    """
    from omnigent.harness_capabilities import AuthModel, IntegrationMode
    from omnigent.harness_plugins import harness_capabilities

    canonical = canonicalize_harness(harness) or harness
    if canonical in _HARNESS_FAMILY:
        return False
    if canonical == "genie":
        # Genie Code CLI reads its workspace credential and model from its own config.
        return True
    caps = harness_capabilities().get(canonical)
    if caps is None:
        return False
    return (
        caps.integration_mode is IntegrationMode.ACP_SUBPROCESS and caps.auth is AuthModel.OWN_AUTH
    )


def describe_active_credential(
    config: dict[str, object],
    harness: str,
    model_override: str | None = None,
) -> ResolvedCredential | None:
    """Describe the active credential for *harness*, for the readout.

    Resolves the default provider for *harness*'s family (per-family
    defaults — see :func:`default_provider_for_harness`), resolves the
    model (``model_override`` beats the family default), and fills a
    :class:`ResolvedCredential` whose :attr:`ResolvedCredential.source` is
    a non-secret descriptor. Never expands or returns the secret value
    itself, so it is safe to call for a family whose secret is unset.

    :param config: The parsed config mapping (``providers:`` block).
    :param harness: The canonical harness name the credential is for, e.g.
        ``"claude-sdk"`` or ``"codex"``.
    :param model_override: An in-session ``/model`` override that beats the
        family default, e.g. ``"openai/gpt-4o"``. ``None`` to use the
        provider's configured default.
    :returns: A :class:`ResolvedCredential`, or ``None`` when no default
        provider serves *harness*'s family.
    :raises OmnigentError: If the resolved provider is malformed, or more
        than one default serves the family.
    """
    if harness_owns_its_credential(harness):
        return None

    provider = default_provider_for_harness(config, harness)
    if provider is None:
        return None

    if provider.kind == SUBSCRIPTION_KIND:
        # The CLI login carries auth; the CLI picks the model unless
        # overridden in-session. No family / base_url.
        return ResolvedCredential(
            provider_name=provider.name,
            kind=provider.kind,
            family=None,
            model=model_override,
            source=f"{provider.cli} CLI login",
            base_url=None,
        )

    if provider.kind == DATABRICKS_KIND:
        # Auth + model resolve from the Databricks profile / ucode state at
        # the harness boundary; the readout reports the profile pointer.
        return ResolvedCredential(
            provider_name=provider.name,
            kind=provider.kind,
            family=None,
            model=model_override,
            source=f"profile: {provider.profile}",
            base_url=None,
        )

    if provider.kind == CLI_CONFIG_KIND:
        # The provider definition + credential live in the CLI's own config
        # file; the launch pins it by name. The CLI picks the model unless
        # overridden in-session. No family / base_url known here.
        return ResolvedCredential(
            provider_name=provider.name,
            kind=provider.kind,
            family=None,
            model=model_override,
            source=f"~/.codex/config.toml provider: {provider.model_provider}",
            base_url=None,
        )

    # Inline-family kinds: key / gateway / local.
    family_name = _family_for_harness(provider, harness)
    if family_name is None:
        return None
    raw_family = provider.families[family_name]
    model = model_override or raw_family.default_model
    return ResolvedCredential(
        provider_name=provider.name,
        kind=provider.kind,
        family=family_name,
        model=model,
        source=_source_descriptor(raw_family),
        # base_url may contain a raw $VAR; expand it for display only.
        base_url=_expand(f"providers.{provider.name}.{family_name}.base_url", raw_family.base_url),
    )


def set_default_provider(
    providers: dict[str, object], name: str, family: str | None = None
) -> dict[str, object]:
    """Return a copy of ``providers:`` with *name* the default for *family*.

    Marks *name* the default for the chosen family/families and removes
    only that family/those families from every other provider's default —
    so a Claude (``anthropic``) default and a Codex (``openai``) default
    coexist untouched (Zed's "don't disturb the other slot"). When a shared
    provider (gateway / Databricks) loses one family it keeps the other:
    its ``default: true`` is rewritten to the remaining family. Defaults are
    marked **inline**, so this is a read-modify-write of the whole
    ``providers:`` block — the caller writes the return value back wholesale.

    :param providers: The current raw ``providers:`` mapping (config shape),
        e.g. ``{"anthropic": {"kind": "key", "default": true, ...},
        "openrouter": {"kind": "gateway", ...}}``.
    :param name: The provider to make the default, e.g. ``"openrouter"``.
    :param family: The single scope to make the default for — ``"anthropic"``,
        ``"openai"``, or ``"pi"`` (the per-harness path). ``None`` makes
        *name* the default for **all** scopes it serves (the legacy
        whole-provider behavior), clearing those scopes from siblings.
    :returns: A new ``providers:`` mapping with *name* default for the chosen
        family/families and that scope cleared on the others.
    :raises OmnigentError: If *name* is absent, an entry is malformed, or
        *family* is given but *name* does not serve it.
    """
    if name not in providers:
        raise OmnigentError(
            f"cannot set default: provider {name!r} is not declared under 'providers:'.",
            code=ErrorCode.INVALID_INPUT,
        )
    target_raw = providers[name]
    if not isinstance(target_raw, dict):
        raise OmnigentError(f"provider {name!r} must be a mapping.", code=ErrorCode.INVALID_INPUT)
    target_entry = _parse_provider(name, target_raw)
    if target_entry.kind == SUBSCRIPTION_KIND and target_entry.cli == "copilot":
        raise OmnigentError(
            f"cannot set default: provider {name!r} is a 'copilot' subscription, "
            "which serves no model family and cannot be a family default.",
            code=ErrorCode.INVALID_INPUT,
        )
    target_served = provider_families(target_entry)
    # The families to (re)assign to *name*: a single scoped family, or all
    # it serves when unscoped.
    if family is None:
        scope = set(target_served)
    else:
        if family not in target_served:
            raise OmnigentError(
                f"cannot set default: provider {name!r} does not serve the "
                f"{family!r} family (serves {sorted(target_served)}).",
                code=ErrorCode.INVALID_INPUT,
            )
        scope = {family}

    result: dict[str, object] = {}
    for provider_name, entry in providers.items():
        if not isinstance(entry, dict):
            result[provider_name] = entry
            continue
        parsed = _parse_provider(provider_name, entry)
        served = _default_render_scopes(parsed)
        if provider_name == name:
            new_defaults = parsed.default_families | scope
        else:
            # Other providers lose exactly the scoped family/families.
            new_defaults = parsed.default_families - scope
        body = {k: v for k, v in entry.items() if k != "default"}
        raw_value = _default_raw_value(new_defaults, served)
        if raw_value is not None:
            body["default"] = raw_value
        result[provider_name] = body
    return result


def _default_render_scopes(entry: ProviderEntry) -> set[str]:
    """Return the scopes :func:`_default_raw_value` may render as ``default: true``."""
    served = set(provider_families(entry))
    if entry.kind in {GATEWAY_KIND, LOCAL_KIND}:
        # Preserve Gemini's explicit opt-in when serializing new defaults.
        served.discard(GEMINI_FAMILY)
    return served


def _parses(name: str, raw: dict[str, object]) -> bool:
    try:
        _parse_provider(name, raw)
    except OmnigentError:
        return False
    return True


def drop_unserved_default_scopes(name: str, entry: dict[str, object]) -> dict[str, object] | None:
    """Return a copy of *entry* whose ``default`` keeps only scopes it serves.

    Repairs an entry whose ``default`` names a family the provider does not
    serve, e.g. one rewritten by a build that read its families differently.

    :param name: Provider name, for error messages, e.g. ``"databricks-gemini-work"``.
    :param entry: The raw provider entry, e.g. ``{"kind": "databricks",
        "profile": "work", "native_gemini": True, "default": "openai"}``.
    :returns: The repaired entry (here without ``default``), or ``None`` when
        the entry is invalid for another reason.
    """
    body = {key: value for key, value in entry.items() if key != "default"}
    try:
        parsed = _parse_provider(name, body)
    except OmnigentError:
        return None
    if _parses(name, entry):
        return dict(entry)
    default_raw = entry.get("default")
    requested = default_raw if isinstance(default_raw, (list, tuple)) else [default_raw]
    kept = frozenset(
        scope
        for scope in requested
        if isinstance(scope, str) and _parses(name, {**body, "default": [scope]})
    )
    default_value = _default_raw_value(kept, _default_render_scopes(parsed))
    if default_value is not None:
        body["default"] = default_value
    return body


def provider_entry_settings(
    name: str, entry: dict[str, object], *, make_default: bool
) -> dict[str, object]:
    """Build a ``{"providers": {name: entry}}`` dict to merge into config.

    Packages a single provider entry ready to deep-merge into
    ``~/.omnigent/config.yaml`` under ``providers:``. When *make_default*
    is set, the entry carries ``default: true`` — but the caller must still
    clear the flag on any other provider (use :func:`set_default_provider`
    over the merged result), since a deep-merge does not touch siblings.

    :param name: Provider name to key under ``providers:``, e.g.
        ``"openrouter"``.
    :param entry: The provider entry body (already in config shape, without
        the ``default`` key), e.g. ``{"kind": "gateway", "openai":
        {"base_url": "...", "api_key_ref": "keychain:openrouter"}}``.
    :param make_default: Whether to mark this entry ``default: true``.
    :returns: A settings dict with a single ``providers`` key, e.g.
        ``{"providers": {"openrouter": {"kind": "gateway", "default": true,
        ...}}}``.
    """
    body = {k: v for k, v in entry.items() if k != "default"}
    if make_default:
        if body.get("kind") == SUBSCRIPTION_KIND and body.get("cli") == "copilot":
            raise OmnigentError(
                f"cannot set default: provider {name!r} is a 'copilot' subscription, "
                "which serves no model family and cannot be a family default.",
                code=ErrorCode.INVALID_INPUT,
            )
        body["default"] = True
    return {"providers": {name: body}}
