"""Rendering + flow helpers for ``omnigent setup --no-internal-beta``.

The user-facing model-selection surface (chunk 2b of
``designs/oss-cuj/04-model-selection-implementation.md``) has two pieces:

- the ``omnigent setup --no-internal-beta`` CLI command (interactive
  add/set-default/remove + a scriptable ``list`` subcommand), and
- the ``/model`` REPL readout/switch (in :mod:`omnigent.repl._repl`).

Both render the **same** grouped, kind-annotated view of the configured
providers and the same per-family default markers, so the heavy lifting
lives here as plain functions that take an already-parsed config and
return display lines. The click command wiring stays in
:mod:`omnigent.cli`; this module owns the look/feel and the
config-shape construction so the two surfaces never drift apart.

Persistence nuance (kept here so callers can't get it wrong): an **add**
deep-merges a single provider entry under ``providers:`` (see
:func:`build_key_provider_entry` etc.), while **set-default** and
**remove** must rewrite the *whole* ``providers:`` block — set-default
clears sibling ``default`` flags per family (a deep-merge cannot), and
remove drops a key. The click handlers call
:func:`~omnigent.onboarding.provider_config.set_default_provider` /
delete a key and write the result wholesale.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace

from omnigent.onboarding.ambient import DetectedProvider
from omnigent.onboarding.databricks_config import databricks_sdk_installed
from omnigent.onboarding.interactive import ACCENT, console, encodable
from omnigent.onboarding.nexus_auth import NEXUS_KIND, NEXUS_PROVIDER, nexus_auth_command
from omnigent.onboarding.provider_config import (
    ANTHROPIC_FAMILY,
    BEDROCK_KIND,
    CHAT_WIRE_API,
    CLI_CONFIG_KIND,
    DATABRICKS_KIND,
    GATEWAY_KIND,
    GEMINI_FAMILY,
    KEY_KIND,
    LOCAL_KIND,
    OPENAI_FAMILY,
    PI_SURFACE,
    RESPONSES_WIRE_API,
    SUBSCRIPTION_KIND,
    ProviderEntry,
    surface_default_provider,
)

# A short glyph per kind for the grouped listing. The glyph is purely
# decorative — the kind word follows it — and degrades to an ASCII stand-in
# (see _KIND_ASCII_GLYPH) on a console that can't encode emoji.
# The ADMISSION TICKETS glyph (subscription) carries a VARIATION SELECTOR-16 so
# terminals render it as a 2-cell emoji (matching 🔑 / 🌐 / 🧱 and the 🎟️ in
# README.oss.md) instead of a cramped 1-cell text glyph — that VS16, not extra
# padding, is what aligns the subscription label with the wider glyphs.
# (rich >= 14's cell_len counts such a VS16-forced wide emoji as 2 cells —
# see omnigent.inner.banner._display_width.)
_KIND_GLYPH: dict[str, str] = {
    KEY_KIND: "\N{KEY}",
    NEXUS_KIND: "\N{KEY}",
    SUBSCRIPTION_KIND: "\N{ADMISSION TICKETS}\N{VARIATION SELECTOR-16}",
    GATEWAY_KIND: "\N{GLOBE WITH MERIDIANS}",
    LOCAL_KIND: "\N{DESKTOP COMPUTER}\N{VARIATION SELECTOR-16}",
    DATABRICKS_KIND: "\N{BRICK}",
    # GEAR carries a VS16 for the same 2-cell-emoji rendering reason as the
    # ADMISSION TICKETS glyph above.
    CLI_CONFIG_KIND: "\N{GEAR}\N{VARIATION SELECTOR-16}",
    # CLOUD for Bedrock-style gateways (AWS Bedrock, enterprise AI gateways)
    BEDROCK_KIND: "\N{CLOUD}",
}


# Stand-ins for a console whose encoding can't carry the emoji above — a
# Windows shell on a legacy ANSI codepage (cp1252) raises UnicodeEncodeError
# on the write instead of rendering it. Each token is 2 ASCII cells, matching
# the emoji's display width so the listing's columns stay aligned.
_KIND_ASCII_GLYPH: dict[str, str] = {
    KEY_KIND: "Ky",
    NEXUS_KIND: "Ky",
    SUBSCRIPTION_KIND: "Sb",
    GATEWAY_KIND: "Gw",
    LOCAL_KIND: "Lc",
    DATABRICKS_KIND: "Db",
    CLI_CONFIG_KIND: "Cf",
    BEDROCK_KIND: "Cl",
}


# Rich style (colour) per kind word in the grouped listing, so the kind
# is scannable at a glance alongside its glyph. Purely cosmetic — the
# kind word itself is the source of truth.
_KIND_STYLE: dict[str, str] = {
    KEY_KIND: "yellow",
    SUBSCRIPTION_KIND: "magenta",
    GATEWAY_KIND: "cyan",
    LOCAL_KIND: "green",
    DATABRICKS_KIND: "red",
    CLI_CONFIG_KIND: "blue",
}

# Human label per harness surface, for the "(default · Claude)" /
# "(default · Codex)" / "(default · Pi)" markers. Anthropic powers the
# Claude surface; openai powers the Codex surface (and the OpenAI-Agents
# SDK harness); the pi surface is the pi harness itself (it consumes both
# model families).
_FAMILY_LABEL: dict[str, str] = {
    ANTHROPIC_FAMILY: "Claude",
    OPENAI_FAMILY: "Codex",
    GEMINI_FAMILY: "Gemini",
    PI_SURFACE: "Pi",
}

# The concrete harness ids each surface powers, shown as a dim annotation
# beside the harness header in ``configure harness`` so the brand label
# ("Claude") is honest about which harnesses it covers.
_FAMILY_HARNESS_IDS: dict[str, str] = {
    ANTHROPIC_FAMILY: "claude-sdk, native-claude",
    OPENAI_FAMILY: "codex, native-codex, openai-agents",
    GEMINI_FAMILY: "antigravity-native (agy)",
    PI_SURFACE: "pi",
}


def family_label(family: str) -> str:
    """Return the harness brand label for a surface.

    Public accessor for :data:`_FAMILY_LABEL`, so the CLI tree renders the
    same brand names as the listing without importing the private map.

    :param family: ``"anthropic"``, ``"openai"``, or ``"pi"``.
    :returns: ``"Claude"`` for anthropic, ``"Codex"`` for openai, ``"Pi"``
        for pi; the family name itself for any other value.
    """
    return _FAMILY_LABEL.get(family, family)


def family_harness_ids(family: str) -> str:
    """Return the dim harness-id annotation for a surface.

    :param family: ``"anthropic"``, ``"openai"``, or ``"pi"``.
    :returns: A comma-separated harness-id string, e.g.
        ``"claude-sdk, native-claude"``; empty for an unknown surface.
    """
    return _FAMILY_HARNESS_IDS.get(family, "")


# Default endpoint base URL per family for a ``key`` provider (a direct
# vendor key, not a gateway). A gateway/local provider supplies its own
# base_url; a ``key`` provider talks to the canonical vendor endpoint.
_FAMILY_DEFAULT_BASE_URL: dict[str, str] = {
    ANTHROPIC_FAMILY: "https://api.anthropic.com",
    OPENAI_FAMILY: "https://api.openai.com/v1",
    # Gemini's model-listing endpoint; native agy resolves it to the API root.
    GEMINI_FAMILY: "https://generativelanguage.googleapis.com/v1beta/openai",
}

# Maps a catalog provider name (from
# :func:`omnigent.onboarding.providers.get_all_providers`) to the
# omnigent family it serves for a ``key`` provider. Anthropic serves the
# Claude (anthropic) surface; OpenAI and OpenAI-compatible vendors serve
# the Codex (openai) surface. Providers absent here have no omnigent
# harness family yet and are not offered for a ``key`` add.
_CATALOG_PROVIDER_FAMILY: dict[str, str] = {
    "anthropic": ANTHROPIC_FAMILY,
    "openai": OPENAI_FAMILY,
    # ``gemini`` serves the Gemini surface (the antigravity harness drives the
    # SDK directly with a GEMINI_API_KEY).
    "gemini": GEMINI_FAMILY,
    "openrouter": OPENAI_FAMILY,
    "groq": OPENAI_FAMILY,
    "deepseek": OPENAI_FAMILY,
    "xai": OPENAI_FAMILY,
    "mistral": OPENAI_FAMILY,
    "together_ai": OPENAI_FAMILY,
    "fireworks_ai": OPENAI_FAMILY,
}


@dataclass(frozen=True)
class _VendorEndpoint:
    """A direct-``key`` vendor's OpenAI-compatible endpoint + wire protocol.

    :param base_url: The vendor's own API base URL, e.g.
        ``"https://openrouter.ai/api/v1"`` — NOT ``api.openai.com``.
    :param wire_api: The vendor's default OpenAI wire protocol. Dual-wire
        vendors also declare ``wire_apis`` so each harness can select one.
    :param wire_apis: Every OpenAI wire protocol this endpoint supports.
    """

    base_url: str
    wire_api: str
    wire_apis: frozenset[str] = frozenset()


# Per-vendor endpoint + wire for direct ``key`` providers that are NOT the
# canonical OpenAI / Anthropic endpoints. These OpenAI-compatible third
# parties are reached at their OWN base_url (the catalog has no base_url, and
# the openai-family default ``api.openai.com`` is wrong for them — the reason
# an OpenRouter key "didn't work"). Most default to Chat Completions; Nexus
# supports both Chat Completions and Responses. ``openai`` / ``anthropic`` are
# intentionally absent: they use
# :func:`default_base_url_for_family` (and openai keeps the Responses default).
_KEY_PROVIDER_ENDPOINT: dict[str, _VendorEndpoint] = {
    "openrouter": _VendorEndpoint("https://openrouter.ai/api/v1", CHAT_WIRE_API),
    "groq": _VendorEndpoint("https://api.groq.com/openai/v1", CHAT_WIRE_API),
    "deepseek": _VendorEndpoint("https://api.deepseek.com", CHAT_WIRE_API),
    "xai": _VendorEndpoint("https://api.x.ai/v1", CHAT_WIRE_API),
    "mistral": _VendorEndpoint("https://api.mistral.ai/v1", CHAT_WIRE_API),
    "together_ai": _VendorEndpoint("https://api.together.xyz/v1", CHAT_WIRE_API),
    "fireworks_ai": _VendorEndpoint(
        "https://api.fireworks.ai/inference/v1",
        RESPONSES_WIRE_API,
        frozenset({RESPONSES_WIRE_API, CHAT_WIRE_API}),
    ),
}

# Curated Nexus model tiers for Pi/Codex ``/model`` when adding a Fireworks key.
_KEY_PROVIDER_MODEL_TIERS: dict[str, dict[str, str]] = {
    "fireworks_ai": {
        "default": "auto",
        "glm": "glm-latest",
        "kimi": "kimi-latest",
    },
}


def key_provider_model_tiers(provider: str) -> dict[str, str] | None:
    """Return a curated ``models:`` tier map for *provider*, if defined.

    :param provider: Catalog provider id, e.g. ``"fireworks_ai"``.
    :returns: Tier map for the provider config, or ``None``.
    """
    tiers = _KEY_PROVIDER_MODEL_TIERS.get(provider)
    return dict(tiers) if tiers is not None else None


def key_provider_models_for_wizard(
    provider: str, default_model: str | None
) -> dict[str, str] | None:
    """Build the ``models:`` block when adding a ``key`` provider interactively.

    Known Nexus providers ship a multi-tier shortlist; *default_model* overrides
    the ``default`` tier when the user types one.

    :param provider: Catalog provider id.
    :param default_model: User-selected default model id, or ``None``.
    :returns: A ``models`` mapping, or ``None`` when no model should be pinned.
    """
    tiers = key_provider_model_tiers(provider)
    if tiers is None:
        return {"default": default_model} if default_model else None
    merged = dict(tiers)
    if default_model:
        merged["default"] = default_model
    return merged if merged.get("default") else None


def key_provider_endpoint(provider: str) -> _VendorEndpoint | None:
    """Return the vendor endpoint + wire for a ``key`` *provider*, if non-default.

    :param provider: A catalog provider id, e.g. ``"openrouter"``.
    :returns: The :class:`_VendorEndpoint` (own base_url + ``wire_api``) for a
        third-party OpenAI-compatible vendor, or ``None`` for ``openai`` /
        ``anthropic`` (which use the canonical family base_url and, for
        openai, the Responses wire default).
    """
    return _KEY_PROVIDER_ENDPOINT.get(provider)


def key_providers() -> list[str]:
    """Return catalog provider names eligible for a ``key`` add.

    A ``key`` provider is a direct vendor API key reached via an
    omnigent family. Only providers in :data:`_CATALOG_PROVIDER_FAMILY`
    (those that map to the ``anthropic`` or ``openai`` surface) qualify;
    the order follows the catalog's popular-first ordering.

    :returns: Catalog provider names, e.g. ``["openai", "anthropic",
        "openrouter", ...]``.
    """
    from omnigent.onboarding.providers import get_all_providers

    return [p for p in get_all_providers() if p in _CATALOG_PROVIDER_FAMILY]


def family_for_key_provider(provider: str) -> str:
    """Return the omnigent family a ``key`` *provider* serves.

    :param provider: Catalog provider name, e.g. ``"anthropic"`` or
        ``"openrouter"``.
    :returns: The family, ``"anthropic"`` or ``"openai"``.
    :raises KeyError: If *provider* is not a key-eligible catalog provider
        (caller should restrict choices to :func:`key_providers`).
    """
    return _CATALOG_PROVIDER_FAMILY[provider]


# Human display names for catalog provider ids, so menus and prompts show
# "OpenAI" / "OpenRouter" rather than the raw lowercase id. Unlisted ids
# fall back to a title-cased form (see :func:`provider_display_name`).
_PROVIDER_DISPLAY_NAME: dict[str, str] = {
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "openrouter": "OpenRouter",
    "nexus": "Nexus",
    "groq": "Groq",
    "deepseek": "DeepSeek",
    "xai": "xAI",
    "mistral": "Mistral",
    "together_ai": "Together AI",
    "fireworks_ai": "Fireworks AI",
    "gemini": "Google Gemini",
    "google": "Google Gemini",
    "databricks": "Databricks",
    "ollama": "Ollama",
}


def provider_display_name(provider: str) -> str:
    """Return a human display name for a provider id.

    :param provider: A provider id, e.g. ``"openai"`` or ``"together_ai"``.
    :returns: A friendly name, e.g. ``"OpenAI"`` or ``"Together AI"``.
        Falls back to a title-cased form for ids not in the map.
    """
    return _PROVIDER_DISPLAY_NAME.get(provider, provider.replace("_", " ").title())


def cli_display_name(cli: str) -> str:
    """Return a human display name for a subscription CLI login.

    :param cli: The CLI name, ``"claude"`` or ``"codex"``.
    :returns: A friendly name, e.g. ``"Claude (Pro/Max)"`` for ``claude``
        or ``"ChatGPT"`` for ``codex`` (the ChatGPT plan drives codex).
        Falls back to a title-cased form for any other value.
    """
    return {"claude": "Claude (Pro/Max)", "codex": "ChatGPT", "pi": "Pi"}.get(cli, cli.title())


def kind_glyph(kind: str) -> str:
    """Return the emoji glyph for a provider *kind*.

    The single source of truth is :data:`_KIND_GLYPH`; this public
    accessor lets other surfaces (e.g. the ``/model`` readout in the
    REPL and the startup-header creds line) render the same glyph as the
    ``configure harness`` menu and listing without importing the private
    map. Every glyph is a 2-cell emoji on modern terminals (the
    subscription ticket via its VARIATION SELECTOR-16), so a single space
    separates it from the following label.

    A console that can't encode the emoji — a Windows shell on a legacy
    ANSI codepage — gets the kind's 2-cell ASCII stand-in instead, so the
    listing degrades rather than dying on the write.

    :param kind: A provider kind, e.g. ``"key"``, ``"subscription"``,
        ``"gateway"``, ``"local"``, or ``"databricks"``.
    :returns: The kind's glyph (e.g. ``"🔑"`` for ``"key"``), or an
        empty string for an unknown kind.
    """
    glyph = _KIND_GLYPH.get(kind, "")
    if glyph and not encodable(glyph, console):
        return _KIND_ASCII_GLYPH.get(kind, "")
    return glyph


def default_marker() -> str:
    """Return the check mark used in the listing's ``default`` marker.

    A legacy-codepage console (e.g. cp1252) cannot encode ``\N{CHECK MARK}``
    either, so the marker degrades to ``*`` there — keeping the listing
    renderable even when the stream itself was not relaxed to replace
    unencodable output.
    """
    check = "\N{CHECK MARK}"
    return check if encodable(check, console) else "*"


def credential_label(
    kind: str,
    provider_name: str,
    *,
    profile: str | None = None,
    display_name: str | None = None,
) -> str:
    """A friendly, jargon-free label for a configured credential.

    The single source of truth for how a credential is named across every
    surface — the ``configure harness`` menus/listing and the ``/model``
    REPL readout — so a subscription always reads as ``"Subscription"``
    (never the raw ``"claude"`` / brand name), a vendor key names the
    vendor + ``"API Key"``, and Databricks names its profile.
    Pair with :func:`kind_glyph` for
    the glyph prefix.

    :param kind: The provider kind, e.g. ``"key"``, ``"subscription"``,
        ``"gateway"``, ``"local"``, ``"databricks"``, or ``"cli-config"``.
    :param provider_name: The provider id keyed under ``providers:``,
        e.g. ``"openai"`` or ``"my-proxy"``.
    :param profile: The Databricks profile name for a ``databricks``
        credential, e.g. ``"oss"``; ``None`` for other kinds (and for a
        databricks credential whose profile is unknown to the caller).
    :param display_name: The provider's own display name for a
        ``cli-config`` credential — the ``name`` field of its
        ``[model_providers.X]`` table, e.g. ``"Databricks Unity Gateway"``;
        ``None`` for other kinds (and when the table named none, falling
        back to *provider_name*).
    :returns: A human label, e.g. ``"Subscription"``, ``"Anthropic API
        Key"``, ``"Databricks (oss)"``, ``"Databricks Unity Gateway"``, or a
        gateway's display name.
    """
    if kind == SUBSCRIPTION_KIND:
        # Within a harness there is only one subscription, so the plan
        # name adds no information — just "Subscription".
        return "Subscription"
    if kind == DATABRICKS_KIND:
        return f"Databricks ({profile})" if profile else "Databricks"
    if kind == CLI_CONFIG_KIND:
        # Use the entry name (e.g. "isaac-databricks-codex" → "Isaac-Databricks-Codex")
        # so cli-config providers show consistently alongside other provider kinds.
        return provider_display_name(provider_name)
    if kind == NEXUS_KIND or (kind == KEY_KIND and provider_name == NEXUS_PROVIDER):
        return "Nexus sign-in"
    if kind == KEY_KIND:
        return f"{provider_display_name(provider_name)} API Key"
    if kind == BEDROCK_KIND:
        # The credential is always AWS Bedrock; the entry name is user-chosen
        # (like a gateway), so naming it after the provider id gave "Bedrock
        # Bedrock". Show "AWS Bedrock", qualified by the entry name only when it
        # isn't the generic default — clean for the common single-provider case,
        # still distinguishable when several are configured.
        if provider_name == BEDROCK_KIND:
            return "AWS Bedrock"
        return f"AWS Bedrock ({provider_name})"
    return provider_display_name(provider_name)


@dataclass(frozen=True)
class AddOption:
    """One intuitive entry in the ``configure harness`` add menu.

    Flattens the kind + provider/cli choice into a single credential-aware
    option so the user picks ``"OpenAI — API key"`` or
    ``"Claude — subscription"`` directly, rather than a bare ``key`` then
    ``openai`` two-step.

    :param label: The menu label, e.g. ``"OpenAI — API key"``.
    :param description: A one-line hint shown under the selected option,
        e.g. ``"Use an OpenAI API key (platform.openai.com)."``.
    :param kind: The provider kind this resolves to, e.g. ``"key"``.
    :param provider: For a fixed ``key`` option, the catalog provider id
        (e.g. ``"openai"``); ``None`` when the user picks it next.
    :param cli: For a ``subscription`` option, the CLI login
        (``"claude"`` / ``"codex"``); ``None`` otherwise.
    :param other: ``True`` for the catch-all ``key`` option that prompts
        for a provider from the remaining catalog (Groq, DeepSeek, …).
    """

    label: str
    description: str
    kind: str
    provider: str | None = None
    cli: str | None = None
    other: bool = False


# Catalog providers surfaced as their own top-level add option; the rest
# are reachable via the "Other provider" catch-all so the menu stays short.
# ``gemini`` has its own "Gemini — API key" entry (it is the antigravity
# surface, a distinct family), so it must be excluded here too — otherwise it
# leaks into the openai-family "Other provider" catch-all, whose tail is
# documented as "all openai-family" (see :func:`_add_option_families`).
_PRESET_KEY_PROVIDERS: tuple[str, ...] = ("openai", "anthropic", "openrouter", "gemini")


def add_menu_options() -> list[AddOption]:
    """Return the flat, credential-aware add-menu options in display order.

    Common provider+credential combinations are surfaced directly
    (``"OpenAI — API key"``, ``"Claude — subscription"``); the long tail of
    API-key providers folds into a single ``"Other provider — API key"``
    entry, and any OpenAI/Anthropic-compatible proxy uses the gateway entry.

    :returns: The ordered :class:`AddOption` list backing the add menu.
        Each label is prefixed with its kind glyph (🔑 / 🎟️ / 🌐 / 🧱).

        Order is chosen so it reads well both in the full menu and in
        each family-scoped subset (:func:`add_menu_options_for_family`,
        which filters while preserving this order): the first-party API
        key(s) and subscription(s) lead, the cross-vendor extras
        (Gateway, OpenRouter) follow alphabetically, and Databricks sits
        just above the catch-all "Other provider" at the bottom. Scoped
        to one family this collapses to: API key → subscription →
        Gateway [→ OpenRouter] → Databricks [→ Other].
    """

    def _opt(text: str, description: str, kind: str, **kw: object) -> AddOption:
        """Build an :class:`AddOption` whose label is glyph-prefixed for *kind*."""
        return AddOption(
            label=f"{kind_glyph(kind)} {text}",
            description=description,
            kind=kind,
            **kw,  # type: ignore[arg-type]  # provider/cli/other forwarded to AddOption
        )

    return [
        # API keys, then subscriptions, for the two first-party vendors —
        # so each family-scoped menu leads with "<vendor> API key" then
        # "<vendor> subscription".
        _opt(
            "OpenAI — API key",
            "Use an OpenAI API key (platform.openai.com).",
            KEY_KIND,
            provider="openai",
        ),
        _opt(
            "Anthropic — API key",
            "Use an Anthropic API key (console.anthropic.com).",
            KEY_KIND,
            provider="anthropic",
        ),
        _opt(
            "Gemini — API key",
            "Use a Google Gemini API key (aistudio.google.com) for native agy.",
            KEY_KIND,
            provider="gemini",
        ),
        _opt(
            "ChatGPT — subscription",
            "Use your ChatGPT plan via the codex CLI login.",
            SUBSCRIPTION_KIND,
            cli="codex",
        ),
        _opt(
            "Claude — subscription (Pro/Max)",
            "Use your Claude Pro/Max plan via the claude CLI login.",
            SUBSCRIPTION_KIND,
            cli="claude",
        ),
        _opt(
            "Pi — original auth",
            "Use Pi's own auth (~/.pi/agent) as-is, without Omnigent managing the provider.",
            SUBSCRIPTION_KIND,
            cli="pi",
        ),
        # Cross-vendor extras, alphabetical (Gateway before OpenRouter).
        _opt(
            "Gateway — custom base URL + key",
            "A gateway serving OpenAI, Anthropic, or the native Gemini API.",
            GATEWAY_KIND,
        ),
        _opt(
            "OpenRouter — API key",
            "One key, many models (openrouter.ai).",
            KEY_KIND,
            provider="openrouter",
        ),
        # Databricks sits just above the catch-all "Other provider". The
        # option stays visible without the `databricks` extra (so it remains
        # discoverable), but its description carries the install hint and
        # selecting it aborts with the same hint (_configure_harness_add).
        _opt(
            "Databricks — workspace",
            "Route harnesses through a Databricks workspace's Unity Gateway (via ucode)."
            if databricks_sdk_installed()
            # Markup-safe (rendered via Text.from_markup): no literal
            # brackets, so the extra is named in prose here and the exact
            # `omnigent[databricks]` command appears on selection.
            else "Requires the Databricks extra — select for the install command.",
            DATABRICKS_KIND,
        ),
        _opt(
            "Other provider — API key",
            "Groq, DeepSeek, xAI, Mistral, Together AI, Fireworks, …",
            KEY_KIND,
            other=True,
        ),
        # AWS Bedrock / Bedrock-compatible gateway — anthropic-only, drives the
        # native ``omnigent claude`` terminal in Bedrock mode. Listed last so it
        # never shifts the first-party / extras order users already know.
        _opt(
            "AWS Bedrock — API key",
            "AWS Bedrock or a Bedrock-compatible gateway for the native Claude "
            "terminal (omnigent claude). Claude only.",
            BEDROCK_KIND,
        ),
        _opt(
            "Nexus — browser sign-in",
            "Use your Nexus login without pasting an API key. Requires the Nexus CLI.",
            NEXUS_KIND,
            provider=NEXUS_PROVIDER,
        ),
    ]


def _add_option_families(opt: AddOption) -> frozenset[str]:
    """Return the surfaces an add-menu *opt* can serve.

    Used to scope the add menu to the harness the user drilled into
    (``configure harness`` → Claude / Codex / Gemini / Pi → "Add a
    provider"): a Claude add should not offer an OpenAI-only key, and vice
    versa. Gemini gateways and Gemini-scoped Databricks profiles drive native
    agy. Gemini credentials never drive Pi.

    :param opt: One add-menu option.
    :returns: The surfaces this option can configure — a subset of
        ``{"anthropic", "openai", "gemini", "pi"}``.
    """
    if opt.kind == NEXUS_KIND:
        return frozenset({OPENAI_FAMILY, PI_SURFACE})
    if opt.kind in {GATEWAY_KIND, DATABRICKS_KIND}:
        return frozenset({ANTHROPIC_FAMILY, OPENAI_FAMILY, GEMINI_FAMILY, PI_SURFACE})
    if opt.kind == BEDROCK_KIND:
        # Bedrock mode drives only the native Claude terminal (anthropic
        # family); codex/pi reject it, so it never serves their surfaces.
        return frozenset({ANTHROPIC_FAMILY})
    if opt.kind == SUBSCRIPTION_KIND:
        if opt.cli == "claude":
            return frozenset({ANTHROPIC_FAMILY})
        if opt.cli == "codex":
            return frozenset({OPENAI_FAMILY})
        if opt.cli == "pi":
            return frozenset({PI_SURFACE})
        return frozenset()
    if opt.kind == KEY_KIND:
        if opt.other:
            # The catch-all tail (Groq, DeepSeek, …) are all openai-family.
            return frozenset({OPENAI_FAMILY, PI_SURFACE})
        if opt.provider is not None:
            family = family_for_key_provider(opt.provider)
            # The Gemini surface (antigravity) is not a pi model family — pi
            # consumes the anthropic / openai families only. So a gemini key
            # serves ONLY the Gemini surface; anthropic / openai keys also drive
            # pi.
            if family == GEMINI_FAMILY:
                return frozenset({GEMINI_FAMILY})
            return frozenset({family, PI_SURFACE})
    return frozenset()


def add_menu_options_for_family(family: str) -> list[AddOption]:
    """Return the add-menu options relevant to a single harness surface.

    Scopes :func:`add_menu_options` to *family* so the ``configure
    harness`` per-harness "Add a provider" flow only offers credentials
    that can drive that harness (plus gateways / Databricks, which serve
    every surface). Order is preserved from :func:`add_menu_options`.

    :param family: ``"anthropic"`` (Claude), ``"openai"`` (Codex), or
        ``"pi"`` (Pi).
    :returns: The subset of :func:`add_menu_options` serving *family*.
    """
    options = [opt for opt in add_menu_options() if family in _add_option_families(opt)]
    if family == GEMINI_FAMILY:
        for index, opt in enumerate(options):
            if opt.kind == DATABRICKS_KIND:
                options[index] = replace(
                    opt,
                    label=f"{kind_glyph(DATABRICKS_KIND)} Databricks — profile",
                    description=(
                        "Use a Databricks CLI profile with the workspace's native Gemini API."
                        if databricks_sdk_installed()
                        else opt.description
                    ),
                )
            elif opt.kind == GATEWAY_KIND:
                options[index] = replace(
                    opt,
                    label=f"{kind_glyph(GATEWAY_KIND)} Gemini API gateway — URL + key",
                    description=(
                        "Requires native Gemini requests and x-goog-api-key authentication. "
                        "OpenAI Responses / Chat Completions gateways are not supported."
                    ),
                )
    return options


def other_key_providers() -> list[str]:
    """Return key-eligible catalog providers not surfaced as preset options.

    Backs the ``"Other provider — API key"`` secondary pick — the long tail
    of API-key providers (Groq, DeepSeek, xAI, …) not already a top-level
    :func:`add_menu_options` entry. The ``"Other provider"`` option is scoped
    to the openai family (see :func:`_add_option_families`), so the tail is
    filtered to ``OPENAI_FAMILY`` rather than only excluding the preset list:
    that way a future non-openai catalog family (the gemini case) cannot leak
    into the openai-only catch-all even if it is omitted from
    :data:`_PRESET_KEY_PROVIDERS`.

    :returns: openai-family catalog provider ids excluding
        :data:`_PRESET_KEY_PROVIDERS`, in catalog (popular-first) order.
    """
    return [
        p
        for p in key_providers()
        if p not in _PRESET_KEY_PROVIDERS and family_for_key_provider(p) == OPENAI_FAMILY
    ]


def render_provider_listing_by_harness(
    config: dict[str, object],
    providers: dict[str, ProviderEntry],
) -> None:
    """Render configured providers grouped under each harness family.

    Like :func:`render_provider_listing`, but organized by harness — an
    accent ``Credentials (by harness)`` header, then one bold surface header
    per harness (Claude, Codex, Pi) followed by the providers that can drive
    it, each with the per-surface default marked. A provider that serves
    several surfaces is listed under each. Used by ``omnigent config list``.

    :param config: The parsed config mapping (``providers:`` block), used to
        resolve per-surface defaults.
    :param providers: Parsed provider entries keyed by name (from
        :func:`~omnigent.onboarding.provider_config.load_providers`).
    :returns: None. Side effect: writes the listing to the shared console.
    """
    from omnigent.onboarding.provider_config import provider_families

    console.print(f"[{ACCENT}]Credentials (by harness)[/]")
    if not providers:
        console.print("  [dim]none configured yet[/dim]")
        return
    for family in (ANTHROPIC_FAMILY, OPENAI_FAMILY, GEMINI_FAMILY, PI_SURFACE):
        console.print(f"  [bold]{_FAMILY_LABEL[family]}[/]")
        serving = [
            (name, entry)
            for name, entry in providers.items()
            if family in provider_families(entry)
        ]
        if not serving:
            console.print("    [dim](none configured)[/dim]")
            continue
        for name, entry in serving:
            glyph = kind_glyph(entry.kind)
            kind_style = _KIND_STYLE.get(entry.kind, "white")
            summary = _entry_models_summary(entry)
            line = (
                f"    {glyph} [{kind_style}]{entry.kind}[/] [bold]{name}[/] [dim]{summary}[/dim]"
            )
            if family in _provider_default_families(entry, config):
                line += f" [green]{default_marker()} default[/green]"
            console.print(line)


def _provider_default_families(entry: ProviderEntry, config: dict[str, object]) -> list[str]:
    """Return the surfaces *entry* is the effective default for.

    Cross-checks the per-surface default resolved from *config* against
    *entry* so the listing marks ``(default · Claude)`` / ``(default ·
    Codex)`` / ``(default · Pi)`` only on the provider that actually wins
    that surface. Pi resolves its *effective* default (explicit pi scope,
    else the cross-family fallback), so the marker names the provider the
    pi harness would really route through.

    :param entry: The provider entry being rendered.
    :param config: The parsed config mapping (``providers:`` block), used
        to resolve each surface's default.
    :returns: Surface names this entry is the default for, in
        ``[anthropic, openai, gemini, pi]`` order, e.g. ``["anthropic", "pi"]``.
    """
    result: list[str] = []
    for family in (ANTHROPIC_FAMILY, OPENAI_FAMILY, GEMINI_FAMILY, PI_SURFACE):
        default = surface_default_provider(config, family)
        if default is not None and default.name == entry.name:
            result.append(family)
    return result


def _subscription_auth_summary(entry: ProviderEntry) -> str:
    """Return the auth summary for a ``subscription`` provider row.

    A codex "subscription" entry covers *any* usable ``~/.codex/auth.json``,
    but that file's credential may be an API key rather than a ChatGPT plan
    (``codex`` itself reports ``auth_mode: apikey``). Naming the effective
    mode keeps a quota diagnosis pointed at the right credential — a bare
    "subscription" label looks healthy when the real problem is a dead key.

    :param entry: A ``kind: subscription`` provider entry.
    :returns: A display string, e.g. ``"via claude CLI"``,
        ``"via codex CLI (API key login)"``.
    """
    from omnigent.onboarding.ambient import codex_cli_effective_auth_mode

    base = f"via {entry.cli} CLI"
    if entry.cli != "codex":
        return base
    mode = codex_cli_effective_auth_mode()
    if mode == "apikey":
        return f"{base} (API key login, not a ChatGPT plan)"
    if mode == "pat":
        return f"{base} (personal access token)"
    return base


def _entry_models_summary(entry: ProviderEntry) -> str:
    """Return a short model summary for a provider listing row.

    For inline-family kinds (``key`` / ``gateway`` / ``local``) this is
    the family default model(s); subscription/databricks describe their
    auth source instead (the model is picked by the CLI / profile).

    :param entry: The provider entry to summarize.
    :returns: A display string, e.g. ``"claude-sonnet-4-6"`` (a key with a
        default), ``"base_url set"`` (a gateway with no default model),
        ``"via claude CLI"`` (a subscription), or ``"profile: oss"`` (a
        databricks profile).
    """
    if entry.kind == SUBSCRIPTION_KIND:
        return _subscription_auth_summary(entry)
    if entry.kind == DATABRICKS_KIND:
        return f"profile: {entry.profile}"
    if entry.kind == CLI_CONFIG_KIND:
        return f"~/.{entry.cli}/config.toml: {entry.model_provider}"
    # Inline-family kinds: list each family's default model, else note the
    # base_url is set (a gateway without a pinned default model still works
    # — the spec/override picks the model).
    models: list[str] = []
    for family in (ANTHROPIC_FAMILY, OPENAI_FAMILY, GEMINI_FAMILY):
        default_model = entry.family_default_model(family)
        if default_model:
            models.append(default_model)
    if models:
        return ", ".join(models)
    return "base_url set"


def render_provider_listing(
    config: dict[str, object],
    providers: dict[str, ProviderEntry],
    detected: list[DetectedProvider],
) -> None:
    """Render the grouped, kind-annotated provider listing.

    Prints (via the shared :data:`~omnigent.onboarding.interactive.console`)
    a theme-picker-styled view: an accent ``Configured providers`` header,
    one styled line per provider (kind glyph + colour-styled kind word +
    bold name + dim model/auth summary + a green per-family ``✓ default ·
    Claude`` / ``· Codex`` marker), and a dim ``Detected (not
    configured):`` section for ambient credentials the user has but has
    not added. The provider order follows the ``providers:`` block's
    declared order.

    :param config: The parsed config mapping (``providers:`` block), used
        to resolve per-family defaults.
    :param providers: Parsed provider entries keyed by name (from
        :func:`~omnigent.onboarding.provider_config.load_providers`).
    :param detected: Ambient detections from
        :func:`~omnigent.onboarding.ambient.detect_providers`; entries
        whose name is already configured — or whose CLI is already wrapped
        by a configured ``subscription`` provider — are omitted from the
        hint section.
    :returns: None. Side effect: writes the listing to the shared console.
    """
    if providers:
        console.print(f"[{ACCENT}]Configured providers[/]")
        for name, entry in providers.items():
            glyph = kind_glyph(entry.kind)
            kind_style = _KIND_STYLE.get(entry.kind, "white")
            summary = _entry_models_summary(entry)
            default_families = _provider_default_families(entry, config)
            line = f"  {glyph} [{kind_style}]{entry.kind}[/] [bold]{name}[/] [dim]{summary}[/dim]"
            if default_families:
                labels = " · ".join(_FAMILY_LABEL[f] for f in default_families)
                line += f" [green]{default_marker()} default · {labels}[/green]"
            console.print(line)
    else:
        console.print("[dim]No providers configured yet.[/dim]")

    configured_names = set(providers)
    # A detected CLI login (``det.name`` is the CLI, e.g. ``"claude"``) is
    # already configured when a ``subscription`` provider wraps that CLI —
    # but that provider is named e.g. ``"claude-subscription"``, so the
    # plain name check above misses it and the login wrongly shows as "not
    # configured". Also exclude detections whose name matches a configured
    # subscription's CLI.
    configured_subscription_clis = {
        entry.cli for entry in providers.values() if entry.kind == SUBSCRIPTION_KIND and entry.cli
    }
    hints = [
        det
        for det in detected
        if det.name not in configured_names and det.name not in configured_subscription_clis
    ]
    if hints:
        console.print()
        console.print("[dim]Detected (not configured):[/dim]")
        for det in hints:
            console.print(f"  [cyan]{det.name}[/cyan] [dim]({det.source})[/dim]")


def build_key_provider_entry(
    family: str,
    base_url: str,
    api_key_ref: str,
    default_model: str | None,
    *,
    wire_api: str | None = None,
    wire_apis: Collection[str] | None = None,
    models: dict[str, str] | None = None,
) -> dict[str, object]:
    """Build a ``kind: key`` provider entry body (config shape).

    :param family: The family this key serves, ``"anthropic"`` or
        ``"openai"``.
    :param base_url: The endpoint base URL, e.g.
        ``"https://api.anthropic.com"``.
    :param api_key_ref: The secret reference, e.g. ``"keychain:anthropic"``
        or ``"env:ANTHROPIC_API_KEY"``.
    :param default_model: The family default model id, e.g.
        ``"claude-sonnet-4-6"``, or ``None`` to omit the ``models`` block when
        *models* is also ``None``.
    :param models: Optional full ``models:`` tier map (``default`` plus named
        tiers for ``/model``). When set, written as-is; otherwise a lone
        *default_model* becomes ``{"default": ...}``.
    :param wire_api: OpenAI wire protocol for an ``openai``-family key —
        ``"chat"`` for third-party vendors (OpenRouter, Groq, …) that only
        speak Chat Completions. Written onto the family block; ``None`` omits
        it (the executor defaults to the Responses API, correct for OpenAI).
    :param wire_apis: Optional protocols supported by a dual-wire endpoint.
        Harnesses select their required protocol from this set.
    :returns: A provider entry body, e.g.
        ``{"kind": "key", "anthropic": {"base_url": "...",
        "api_key_ref": "keychain:anthropic",
        "models": {"default": "claude-sonnet-4-6"}}}``.
    """
    family_block: dict[str, object] = {"base_url": base_url, "api_key_ref": api_key_ref}
    if models:
        family_block["models"] = models
    elif default_model:
        family_block["models"] = {"default": default_model}
    if wire_api is not None and family == OPENAI_FAMILY:
        family_block["wire_api"] = wire_api
    if wire_apis and family == OPENAI_FAMILY:
        family_block["wire_apis"] = sorted(wire_apis)
    return {"kind": KEY_KIND, family: family_block}


def build_nexus_provider_entry(*, auth_command: str | None = None) -> dict[str, object]:
    """Build the login-backed Nexus provider entry."""
    endpoint = _KEY_PROVIDER_ENDPOINT["fireworks_ai"]
    return {
        "kind": KEY_KIND,
        OPENAI_FAMILY: {
            "base_url": endpoint.base_url,
            "auth_command": auth_command or nexus_auth_command(),
            "wire_api": endpoint.wire_api,
            "wire_apis": sorted(endpoint.wire_apis),
            "models": key_provider_models_for_wizard("fireworks_ai", None),
        },
    }


def build_bedrock_provider_entry(
    base_url: str,
    api_key_ref: str,
    default_model: str | None,
) -> dict[str, object]:
    """Build a ``kind: bedrock`` provider entry body (config shape).

    A Bedrock provider serves only the ``anthropic`` family and drives the
    native ``omnigent claude`` terminal in AWS Bedrock mode (the in-process /
    gateway harnesses reject it). ``base_url`` is the regional Bedrock-runtime
    endpoint or a Bedrock-compatible gateway; ``api_key_ref`` resolves the AWS
    bearer token delivered via ``AWS_BEARER_TOKEN_BEDROCK``.

    :param base_url: The Bedrock endpoint, e.g.
        ``"https://bedrock-runtime.us-east-1.amazonaws.com"``.
    :param api_key_ref: The secret reference, e.g. ``"keychain:bedrock"`` or
        ``"env:AWS_BEARER_TOKEN_BEDROCK"``.
    :param default_model: A Bedrock model id / inference profile, e.g.
        ``"us.anthropic.claude-opus-4-5-20251101-v1:0"``, or ``None`` to omit
        the ``models`` block (not recommended — Claude then picks its own
        default, usually not enabled on a Bedrock account).
    :returns: A provider entry body, e.g. ``{"kind": "bedrock", "anthropic":
        {"base_url": "...", "api_key_ref": "...", "models": {"default": "..."}}}``.
    """
    family_block: dict[str, object] = {"base_url": base_url, "api_key_ref": api_key_ref}
    if default_model:
        family_block["models"] = {"default": default_model}
    return {"kind": BEDROCK_KIND, ANTHROPIC_FAMILY: family_block}


def default_base_url_for_family(family: str) -> str:
    """Return the canonical vendor base URL for a ``key`` provider family.

    :param family: ``"anthropic"``, ``"openai"``, or ``"gemini"``.
    :returns: The default endpoint base URL, e.g.
        ``"https://api.anthropic.com"`` (anthropic),
        ``"https://api.openai.com/v1"`` (openai), or Gemini's
        OpenAI-compatible endpoint (gemini).
    :raises KeyError: If *family* is not a known family.
    """
    return _FAMILY_DEFAULT_BASE_URL[family]


def build_subscription_provider_entry(cli: str) -> dict[str, object]:
    """Build a ``kind: subscription`` provider entry body.

    :param cli: The CLI whose login carries auth, ``"claude"`` or
        ``"codex"``.
    :returns: A provider entry body, e.g.
        ``{"kind": "subscription", "cli": "claude"}``.
    """
    return {"kind": SUBSCRIPTION_KIND, "cli": cli}


def build_cli_config_provider_entry(
    cli: str,
    model_provider: str,
    display_name: str | None,
) -> dict[str, object]:
    """Build a ``kind: cli-config`` provider entry body (config shape).

    A cli-config provider pins a custom model provider defined in the
    harness CLI's own config file (today: a ``[model_providers.X]`` table
    in ``~/.codex/config.toml`` with self-contained auth, e.g. the
    Databricks Unity Gateway set up by a Codex setup). The
    provider definition and credential stay in that file; this entry only
    records which provider the launch selects.

    :param cli: The CLI whose config file defines the provider —
        ``"codex"`` (the only CLI with config-file model providers today).
    :param model_provider: The ``[model_providers.X]`` id to pin, e.g.
        ``"Databricks"``.
    :param display_name: The provider table's ``name`` field, snapshotted
        for display, e.g. ``"Databricks Unity Gateway"``; ``None`` omits it
        (labels fall back to the entry name).
    :returns: A provider entry body, e.g. ``{"kind": "cli-config", "cli":
        "codex", "model_provider": "Databricks", "display_name":
        "Databricks Unity Gateway"}``.
    """
    body: dict[str, object] = {
        "kind": CLI_CONFIG_KIND,
        "cli": cli,
        "model_provider": model_provider,
    }
    if display_name:
        body["display_name"] = display_name
    return body


def build_gateway_provider_entry(
    base_url: str,
    api_key_ref: str,
    *,
    families: list[str],
    wire_api: str | None = None,
    models: dict[str, str] | None = None,
) -> dict[str, object]:
    """Build a ``kind: gateway`` provider entry body (config shape).

    Each requested protocol family gets a block with the supplied URL and key.
    Gemini uses an API root; agy appends /v1beta/models/... at request time.

    :param base_url: The gateway base URL, e.g.
        ``"https://openrouter.ai/api/v1"``.
    :param api_key_ref: The secret reference, e.g.
        ``"keychain:openrouter"`` or ``"env:OPENROUTER_API_KEY"``.
    :param families: The families the gateway serves, a non-empty subset
        of ``["openai", "anthropic", "gemini"]``.
    :param wire_api: Wire protocol for the **openai** family —
        ``"responses"`` (OpenAI / LiteLLM) or ``"chat"`` (OpenRouter and
        most OSS-model gateways, which don't implement the Responses API).
        Written only onto the ``openai`` block; the ``anthropic`` block
        (Messages API) has no wire choice. ``None`` omits it (the codex
        executor then defaults to the Responses API). Getting this wrong is
        the usual reason an OpenRouter gateway fails while LiteLLM works.
    :param models: Optional per-family default model id, e.g.
        ``{"openai": "qwen/qwen3.7-plus"}``. Written as ``models.default``
        onto each named family's block — important for a gateway, which has
        no catalog default, so without it routing falls back to a vendor
        model the gateway may not host. ``None`` / a family absent from the
        map omits the pin for that family.
    :returns: A provider entry body, e.g.
        ``{"kind": "gateway", "openai": {"base_url": "...",
        "api_key_ref": "keychain:openrouter", "wire_api": "chat",
        "models": {"default": "qwen/qwen3.7-plus"}}}``.
    :raises ValueError: If *families* is empty.
    """
    if not families:
        raise ValueError("a gateway must serve at least one family")
    if GEMINI_FAMILY in families:
        from omnigent.onboarding.gemini_gateway import validate_gemini_base_url

        base_url = validate_gemini_base_url(base_url)
    models = models or {}
    body: dict[str, object] = {"kind": GATEWAY_KIND}
    for family in families:
        block: dict[str, object] = {"base_url": base_url, "api_key_ref": api_key_ref}
        if family == OPENAI_FAMILY and wire_api is not None:
            block["wire_api"] = wire_api
        if models.get(family):
            block["models"] = {"default": models[family]}
        body[family] = block
    return body


def build_databricks_provider_entry(profile: str) -> dict[str, object]:
    """Build a ``kind: databricks`` provider entry body.

    :param profile: The Databricks profile name from
        ``~/.databrickscfg``, e.g. ``"oss"``.
    :returns: A provider entry body, e.g.
        ``{"kind": "databricks", "profile": "oss"}``.
    """
    return {"kind": DATABRICKS_KIND, "profile": profile}
