"""Tests for omnigent.onboarding.provider_config."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.onboarding.provider_config import (
    ANTHROPIC_FAMILY,
    GEMINI_FAMILY,
    OPENAI_FAMILY,
    PI_SURFACE,
    FamilyConfig,
    ProviderEntry,
    default_provider_for_harness,
    drop_unserved_default_scopes,
    harness_family,
    load_providers,
    provider_entry_settings,
    provider_families,
    provider_family_for_harness,
    resolve_secret,
    set_default_provider,
    surface_default_model,
    surface_default_provider,
)


@pytest.mark.parametrize(
    "harness,expected",
    [
        ("claude-sdk", ANTHROPIC_FAMILY),
        # Native CLI harnesses — the canonical spec spellings. These were
        # missing from the family map, so a claude-native / codex-native
        # agent's credential failed to resolve for the /model readout and the
        # startup-header creds line (nessie's sub-agents use exactly these).
        ("claude-native", ANTHROPIC_FAMILY),
        ("codex-native", OPENAI_FAMILY),
        # The reversed spellings are also accepted.
        ("native-claude", ANTHROPIC_FAMILY),
        ("native-codex", OPENAI_FAMILY),
        ("codex", OPENAI_FAMILY),
        ("openai-agents", OPENAI_FAMILY),
        # Qwen Code is OpenAI-compatible; the native TUI harness keys both
        # spellings so a same-agent qwen→qwen fork/switch reads same-family.
        ("qwen", OPENAI_FAMILY),
        ("qwen-native", OPENAI_FAMILY),
        ("native-qwen", OPENAI_FAMILY),
        # Antigravity SDK harness and aliases consume OpenAI family.
        ("antigravity", OPENAI_FAMILY),
        ("agy", OPENAI_FAMILY),
        # Antigravity native CLI harness and aliases consume Gemini family.
        ("antigravity-native", GEMINI_FAMILY),
        ("native-antigravity", GEMINI_FAMILY),
        ("agy-native", GEMINI_FAMILY),
        ("native-agy", GEMINI_FAMILY),
        # An unknown harness has no family (caller falls back / shows nothing).
        ("some-unknown-harness", None),
    ],
)
def test_harness_family_maps_native_harness_spellings(harness: str, expected: str | None) -> None:
    """``harness_family`` resolves both native-harness spellings to a family.

    Proves the fix for the multi-vendor startup header / ``/model`` readout:
    nessie's sub-agents declare ``claude-native`` / ``codex-native``, which
    the family map previously didn't carry (it only had the reversed
    ``native-claude`` / ``native-codex``), so the openai family went
    undetected. A regression that drops the canonical spellings returns
    ``None`` here and the creds line would silently omit Codex.
    """
    assert harness_family(harness) == expected


@pytest.mark.parametrize(
    "harness,expected",
    [
        # Canonical ids keyed in the family map.
        ("claude-native", ANTHROPIC_FAMILY),
        ("codex-native", OPENAI_FAMILY),
        ("claude-sdk", ANTHROPIC_FAMILY),
        ("openai-agents", OPENAI_FAMILY),
        # Executor-type spellings AgentSpec.harness_kind returns for SDK
        # harnesses — these are NOT keys in _HARNESS_FAMILY, so they only
        # resolve via the executor-type alias map. A regression dropping the
        # alias returns None and a same-family SDK fork would be misjudged
        # cross-family (model settings + native carry wrongly reset).
        ("claude_sdk", ANTHROPIC_FAMILY),
        ("agents_sdk", OPENAI_FAMILY),
        # The "claude" shorthand canonicalizes to claude-sdk.
        ("claude", ANTHROPIC_FAMILY),
        ("some-unknown-harness", None),
        (None, None),
    ],
)
def test_provider_family_for_harness_accepts_executor_type_spellings(
    harness: str | None, expected: str | None
) -> None:
    """``provider_family_for_harness`` resolves SDK executor-type spellings.

    The fork agent-switch reads ``AgentSpec.harness_kind``, which returns
    executor types (``claude_sdk`` / ``agents_sdk``) for SDK agents — not
    the canonical ``claude-sdk`` / ``openai-agents`` keys. This helper must
    bridge both so a claude_sdk → claude-native switch is recognised as
    same-family (anthropic) and carries history.
    """
    assert provider_family_for_harness(harness) == expected


def test_resolve_secret_env_ref_accepts_omnigent_prefixed_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``env:ANTHROPIC_API_KEY`` falls back to ``OMNIGENT_ANTHROPIC_API_KEY``."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("OMNIGENT_ANTHROPIC_API_KEY", "sk-ant-prefixed")

    assert resolve_secret("env:ANTHROPIC_API_KEY") == "sk-ant-prefixed"
    assert resolve_secret("$ANTHROPIC_API_KEY") == "sk-ant-prefixed"


def test_provider_config_import_leaves_spec_stack_unloaded() -> None:
    """``omnigent --help`` imports this module, so it must not load the spec stack."""
    module = "omnigent.onboarding.provider_config"
    probe = f"import sys, {module}; print('omnigent.spec' in sys.modules)"
    command = [sys.executable, "-c", probe]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    assert result.stdout.strip() == "False"


def test_default_provider_for_pi_skips_subscription_defaults() -> None:
    """For the unmapped ``pi`` harness, a subscription default is skipped.

    A subscription entry's credential is the claude/codex CLI's own login,
    which pi does not wrap and cannot read —
    ``configure_agent_harness_with_provider`` no-ops on subscription kind, so
    routing pi to one spawns the harness with no auth at all ("No API key
    found", observed live on the nessie ``pi`` sub-agent). The resolver must
    fall through to the next family's default instead. A regression here
    re-selects the claude subscription and the pi worker spawns authless.
    """
    config = {
        "providers": {
            "claude": {"kind": "subscription", "default": True, "cli": "claude"},
            "databricks": {"kind": "databricks", "default": "openai", "profile": "p1"},
        }
    }
    # pi skips the anthropic-family subscription and lands on the openai-
    # family databricks default, which it CAN consume (ucode/gateway path).
    assert default_provider_for_harness(config, "pi").name == "databricks"
    # The mapped claude-sdk harness still takes the subscription — it wraps
    # the claude CLI, so the CLI login is exactly its credential.
    assert default_provider_for_harness(config, "claude-sdk").name == "claude"


def test_default_provider_for_pi_none_when_only_subscriptions() -> None:
    """Subscription-only configs resolve no default for ``pi``.

    With nothing but CLI-login providers configured, pi has no consumable
    provider: the resolver must return ``None`` (the spawn builder then
    leaves auth to pi's own login state) rather than a claude/codex login
    pi cannot read. Returning the subscription here would also make
    credential readouts claim pi runs on "claude CLI login".
    """
    config = {
        "providers": {
            "claude": {"kind": "subscription", "default": True, "cli": "claude"},
            "codex": {"kind": "subscription", "default": True, "cli": "codex"},
        }
    }
    assert default_provider_for_harness(config, "pi") is None


_DATABRICKS_CODEX_CONFIG_TOML = """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Databricks Unity Gateway"
base_url = "https://4242424242424242.ai-gateway.cloud.databricks.com/codex/v1"
wire_api = "responses"

[model_providers.Databricks.auth]
command = "jq"
args = ["-r", ".access_token", "/Users/me/.databricks/model-serving-token.json"]
timeout_ms = 5000
"""


def _write_codex_toml(home: Path, body: str) -> None:
    """Write a ``~/.codex/config.toml`` under *home* (resolver reads $HOME)."""
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True, exist_ok=True)
    (codex_dir / "config.toml").write_text(body, encoding="utf-8")


def test_default_provider_for_pi_selects_cli_config_databricks_gateway(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """For the unmapped ``pi`` harness, a cli-config Databricks gateway IS selected.

    A cli-config entry pins a provider table in ~/.codex/config.toml. PR #1251
    made a Databricks Unity Gateway cli-config pi-consumable (Pi speaks its
    Anthropic surface natively), and pi resolution now routes it (pi-native
    translates it; the gateway-harness pi path translates it too). So when the
    pinned ``[model_providers.X]`` resolves to a real Databricks gateway, the
    shared selection returns it for pi — the previous "skip all cli-config for
    pi" behavior was the bug.
    """
    _write_codex_toml(tmp_path, _DATABRICKS_CODEX_CONFIG_TOML)
    monkeypatch.setenv("HOME", str(tmp_path))

    config = {
        "providers": {
            "codex-databricks": {
                "kind": "cli-config",
                "default": True,
                "cli": "codex",
                "model_provider": "Databricks",
            },
        }
    }
    pi_default = default_provider_for_harness(config, "pi")
    assert pi_default is not None
    assert pi_default.name == "codex-databricks"
    # The codex harness still takes the cli-config default — it is exactly the
    # CLI whose config.toml carries the provider table.
    assert default_provider_for_harness(config, "codex").name == "codex-databricks"


def test_default_provider_for_pi_skips_non_databricks_cli_config_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A NON-Databricks (or unresolvable) cli-config default is still skipped for pi.

    Selecting a non-Databricks cli-config for pi would just drop to Pi's own
    login (``_cli_config_pi_provider`` returns None for it), so the pi fallback
    must skip it. Here the pinned table points at a generic proxy, so pi
    resolves no default (the REPL header / setup must show pi credential-less),
    while codex still takes it.
    """
    _write_codex_toml(
        tmp_path,
        """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Some Other Proxy"
base_url = "https://proxy.example.com/v1"

[model_providers.Databricks.auth]
command = "printf"
args = ["%s", "sk-static"]
""",
    )
    monkeypatch.setenv("HOME", str(tmp_path))

    config = {
        "providers": {
            "codex-databricks": {
                "kind": "cli-config",
                "default": True,
                "cli": "codex",
                "model_provider": "Databricks",
            },
        }
    }
    # A non-Databricks cli-config is not pi-consumable → pi falls back to None.
    assert default_provider_for_harness(config, "pi") is None
    # The codex harness still takes the cli-config default.
    assert default_provider_for_harness(config, "codex").name == "codex-databricks"


# ── the pi default scope ──────────────────────────────────────────────


def _key_entry(
    family: str, *, default: object = None, model: str | None = None
) -> dict[str, object]:
    """Build a raw ``kind: key`` provider entry for one family.

    :param family: The family the key serves, ``"anthropic"`` or ``"openai"``.
    :param default: The raw ``default:`` value to carry, e.g. ``True`` or
        ``["openai", "pi"]``; ``None`` omits the key.
    :param model: The family's ``models.default`` pin, e.g. ``"gpt-5.5"``;
        ``None`` omits the ``models`` block.
    :returns: The raw entry mapping, ready for a ``providers:`` block.
    """
    block: dict[str, object] = {
        "base_url": "https://api.example.com/v1",
        "api_key_ref": f"env:{family.upper()}_KEY",
    }
    if model is not None:
        block["models"] = {"default": model}
    entry: dict[str, object] = {"kind": "key", family: block}
    if default is not None:
        entry["default"] = default
    return entry


def test_pi_scope_parses_and_outranks_fallback() -> None:
    """An explicit ``"pi"`` in ``default:`` parses and wins pi resolution.

    The authoritative-setup invariant: a key marked ``default: ["openai",
    "pi"]`` must beat the anthropic-preferred fallback (which would
    otherwise pick the anthropic-family default). A regression that drops
    the pi scope from parsing (or from resolution precedence) returns the
    anthropic key here.
    """
    config = {
        "providers": {
            "anthropic": _key_entry(ANTHROPIC_FAMILY, default=True),
            "openai": _key_entry(OPENAI_FAMILY, default=["openai", "pi"]),
        }
    }
    # The openai entry carries the pi scope after parsing.
    assert PI_SURFACE in load_providers(config)["openai"].default_families
    # Explicit pi scope outranks the anthropic-first fallback.
    assert default_provider_for_harness(config, "pi").name == "openai"
    # The single-family surfaces are untouched by the pi scope.
    assert surface_default_provider(config, ANTHROPIC_FAMILY).name == "anthropic"
    assert surface_default_provider(config, OPENAI_FAMILY).name == "openai"


def test_default_true_never_claims_pi_scope() -> None:
    """``default: true`` expands to the served model families only — never pi.

    Two coexisting ``default: true`` keys (one per family) are a valid,
    common config. If ``true`` expanded to the pi scope, both would claim
    it and pi resolution would fail loud on the clash; instead pi must
    resolve via the anthropic-preferred fallback.
    """
    config = {
        "providers": {
            "anthropic": _key_entry(ANTHROPIC_FAMILY, default=True),
            "openai": _key_entry(OPENAI_FAMILY, default=True),
        }
    }
    providers = load_providers(config)
    # `true` claims only the model family each key serves.
    assert providers["anthropic"].default_families == frozenset({ANTHROPIC_FAMILY})
    assert providers["openai"].default_families == frozenset({OPENAI_FAMILY})
    # No clash: pi falls back to the anthropic-family default.
    assert default_provider_for_harness(config, "pi").name == "anthropic"


def test_gemini_key_never_becomes_pi_default() -> None:
    """A gemini key serves ONLY the Gemini surface — never pi.

    pi consumes the anthropic / openai families only (a gemini key's
    add-surface scoping is ``frozenset({GEMINI_FAMILY})`` — no pi scope). So
    a machine whose only configured provider is a gemini key must leave pi
    UNRESOLVED: the cross-family pi fallback must skip gemini. A regression
    that walks gemini in the pi fallback silently routes pi through a
    credential it cannot use (incorrect default, broken pi launches).
    """
    config = {"providers": {"gemini": _key_entry(GEMINI_FAMILY, default=True)}}
    # The gemini (antigravity-native) surface still resolves to its key…
    assert default_provider_for_harness(config, "antigravity-native").name == "gemini"
    # …but pi does NOT — gemini is not a pi-capable family.
    assert default_provider_for_harness(config, "pi") is None
    assert surface_default_provider(config, PI_SURFACE) is None


def test_gemini_key_not_pi_capable_surface() -> None:
    """A gemini key's served-surface set excludes pi (no auto/explicit pi default).

    ``provider_families`` drives the add flow's "default every served surface"
    step AND set_default_provider's scope validation. If a gemini key reported
    pi, adding it would auto-write a pi default (and the Pi credential menu
    would list it), wedging pi on a credential it cannot consume. So a gemini
    key must serve only the Gemini surface, and scoping it to pi must fail loud
    (parity with subscriptions, which also cannot drive pi).
    """
    config = {"providers": {"gemini": _key_entry(GEMINI_FAMILY, default=True)}}
    entry = load_providers(config)["gemini"]
    assert provider_families(entry) == frozenset({GEMINI_FAMILY})
    # set_default_provider refuses to scope a gemini key to pi.
    block = {"gemini": _key_entry(GEMINI_FAMILY)}
    with pytest.raises(OmnigentError):
        set_default_provider(block, "gemini", PI_SURFACE)


def test_gemini_key_cannot_claim_pi_scope_at_parse() -> None:
    """A hand-edited ``default: ["gemini","pi"]`` / ``"pi"`` on a gemini key
    fails LOUD at parse, not silently at pi launch.

    ``default_provider_for_harness(config, "pi")`` matches on
    ``entry.default_families`` directly, bypassing ``provider_families``. So a
    gemini key's pi scope must be rejected at PARSE time (parity with how a
    subscription claiming pi is rejected) — otherwise a hand-edited config is
    accepted, resolves pi to the gemini key, and only fails when pi launches.
    """
    for bad in (["gemini", "pi"], "pi"):
        raw = {
            "kind": "key",
            "gemini": {"base_url": "https://x/v1", "api_key_ref": "env:K"},
            "default": bad,
        }
        with pytest.raises(OmnigentError):
            load_providers({"providers": {"gemini": raw}})


def test_databricks_does_not_serve_gemini_surface() -> None:
    """Existing Databricks providers require an explicit native Gemini opt-in."""
    config = {"providers": {"dbx": {"kind": "databricks", "profile": "ws", "default": True}}}
    entry = load_providers(config)["dbx"]
    assert provider_families(entry) == frozenset({ANTHROPIC_FAMILY, OPENAI_FAMILY, PI_SURFACE})
    assert GEMINI_FAMILY not in provider_families(entry)
    # A default databricks profile does NOT become the gemini-surface default.
    assert default_provider_for_harness(config, "antigravity-native") is None
    # And a databricks profile cannot name the gemini scope at parse.
    bad = {"providers": {"dbx": {"kind": "databricks", "profile": "ws", "default": ["gemini"]}}}
    with pytest.raises(OmnigentError):
        load_providers(bad)


@pytest.mark.parametrize(
    "entry,expected",
    [
        (
            {"kind": "databricks", "profile": "ws", "native_gemini": True, "default": "openai"},
            {"kind": "databricks", "profile": "ws", "native_gemini": True},
        ),
        (
            {
                "kind": "databricks",
                "profile": "ws",
                "native_gemini": True,
                "default": ["openai", "gemini"],
            },
            {"kind": "databricks", "profile": "ws", "native_gemini": True, "default": True},
        ),
        (
            {"kind": "databricks", "profile": "ws", "default": ["anthropic", "pi", "gemini"]},
            {"kind": "databricks", "profile": "ws", "default": ["anthropic", "pi"]},
        ),
        (
            {
                "kind": "gateway",
                "anthropic": {"base_url": "https://gw.example.com/a", "api_key_ref": "env:K"},
                "gemini": {"base_url": "https://gw.example.com/g", "api_key_ref": "env:G"},
                "default": ["anthropic", "gemini", "openai"],
            },
            {
                "kind": "gateway",
                "anthropic": {"base_url": "https://gw.example.com/a", "api_key_ref": "env:K"},
                "gemini": {"base_url": "https://gw.example.com/g", "api_key_ref": "env:G"},
                "default": ["anthropic", "gemini"],
            },
        ),
        ({"kind": "databricks", "native_gemini": True, "default": "openai"}, None),
    ],
)
def test_drop_unserved_default_scopes(
    entry: dict[str, object], expected: dict[str, object] | None
) -> None:
    repaired = drop_unserved_default_scopes("dbx", entry)
    assert repaired == expected
    if repaired is not None:
        load_providers({"providers": {"dbx": repaired}})


@pytest.mark.parametrize("native_gemini", [False, True])
def test_managed_databricks_connection_native_gemini_support(native_gemini: bool) -> None:
    config = {
        "providers": {
            "dbx": {
                "kind": "databricks",
                "connection": "databricks",
                "native_gemini": native_gemini,
                "default": True,
            }
        }
    }
    if native_gemini:
        with pytest.raises(
            OmnigentError, match="native Gemini requires a local Databricks profile"
        ):
            load_providers(config)
    else:
        entry = load_providers(config)["dbx"]
        assert entry.connection == "databricks"
        assert entry.profile is None
        assert provider_families(entry) == frozenset({ANTHROPIC_FAMILY, OPENAI_FAMILY, PI_SURFACE})


@pytest.mark.parametrize("kind", ["gateway", "local"])
def test_gateway_local_serves_declared_gemini_surface(kind: str) -> None:
    raw = {
        "kind": kind,
        "anthropic": {"base_url": "https://gw/anthropic", "api_key_ref": "env:K"},
        "gemini": {"base_url": "https://gw/gemini", "api_key_ref": "env:G"},
        "default": ["gemini"],
    }
    config = {"providers": {"gw": raw}}
    entry = load_providers(config)["gw"]
    assert provider_families(entry) == frozenset({ANTHROPIC_FAMILY, GEMINI_FAMILY, PI_SURFACE})
    assert default_provider_for_harness(config, "antigravity-native") == entry
    assert default_provider_for_harness(config, "claude-native") is None
    assert default_provider_for_harness(config, "pi") is None
    for legacy_default in (True, "true"):
        raw["default"] = legacy_default
        assert default_provider_for_harness(config, "antigravity-native") is None
        assert default_provider_for_harness(config, "claude-native").name == "gw"
    config["providers"] = set_default_provider(config["providers"], "gw", GEMINI_FAMILY)
    assert default_provider_for_harness(config, "antigravity-native").name == "gw"
    assert default_provider_for_harness(config, "claude-native").name == "gw"


@pytest.mark.parametrize("kind", ["gateway", "local"])
def test_gemini_only_gateway_local_defaults_native_agy_only(kind: str) -> None:
    raw = {
        "kind": kind,
        "gemini": {"base_url": "https://gw/gemini", "api_key_ref": "env:G"},
        "default": ["gemini"],
    }
    config = {"providers": {"gw": raw}}
    entry = load_providers(config)["gw"]
    assert provider_families(entry) == frozenset({GEMINI_FAMILY})
    assert default_provider_for_harness(config, "antigravity-native") == entry
    for other in ("pi", "claude-native", "codex-native", "antigravity"):
        assert default_provider_for_harness(config, other) is None
    with pytest.raises(OmnigentError):
        set_default_provider(config["providers"], "gw", PI_SURFACE)


def test_gemini_auth_command_rejected_at_parse() -> None:
    """A ``gemini:`` family with ``auth_command`` (no static key) fails loud at parse.

    The Gemini surface is consumed only by the antigravity harness, which
    drives the google SDK with a STATIC GEMINI_API_KEY. ``auth_command`` mints a
    bearer token the SDK cannot use as a key, so the block is nonsensical.
    Rejecting it at PARSE (rather than only at the runtime spawn / ``/models``
    guard) keeps every layer — provider_families, default-resolution, the
    display+readiness check, spawn, ``/models`` — consistent by construction: an
    auth_command gemini key can no longer leak a false "Gemini ready" into the
    configure-harness readiness path while spawn rejects it.
    """
    raw = {"kind": "key", "gemini": {"base_url": "https://x/v1beta", "auth_command": "echo tok"}}
    with pytest.raises(OmnigentError, match="auth_command is not allowed on a 'gemini' family"):
        load_providers({"providers": {"google": raw}})


def test_auth_command_still_valid_for_non_gemini_families() -> None:
    """``auth_command`` remains valid for anthropic/openai families — no over-restriction.

    The gemini parse-rejection is gemini-SPECIFIC: gateways and dynamic-token
    setups still mint bearers via ``auth_command`` for the anthropic/openai
    surfaces. A regression that rejected ``auth_command`` family-wide would break
    every gateway, so assert these parse cleanly and keep the auth_command source.
    """
    gateway = {
        "kind": "gateway",
        "anthropic": {"base_url": "https://gw", "auth_command": "mint-anthropic-tok"},
        "openai": {"base_url": "https://gw/v1", "auth_command": "mint-openai-tok"},
    }
    entry = load_providers({"providers": {"gw": gateway}})["gw"]
    assert entry.families[ANTHROPIC_FAMILY].auth_command == "mint-anthropic-tok"
    assert entry.families[OPENAI_FAMILY].auth_command == "mint-openai-tok"
    # And a ``key`` provider's openai family may also use auth_command.
    key = {"kind": "key", "openai": {"base_url": "https://x/v1", "auth_command": "mint-tok"}}
    key_entry = load_providers({"providers": {"k": key}})["k"]
    assert key_entry.families[OPENAI_FAMILY].auth_command == "mint-tok"


def test_key_with_gemini_block_still_serves_gemini() -> None:
    """A ``key`` provider with a ``gemini:`` block DOES report the Gemini surface.

    The contrast case to the gateway/local rejection: a real GEMINI_API_KEY is
    exactly what the antigravity harness consumes, so a ``key`` keeps the
    Gemini surface (and only that — gemini is not pi-capable).
    """
    raw = {"kind": "key", "gemini": {"base_url": "https://x/v1beta", "api_key_ref": "env:G"}}
    entry = load_providers({"providers": {"google": raw}})["google"]
    assert provider_families(entry) == frozenset({GEMINI_FAMILY})
    # A multi-family key keeps every served surface, gemini included.
    multi = {
        "kind": "key",
        "openai": {"base_url": "https://x/v1", "api_key_ref": "env:K"},
        "gemini": {"base_url": "https://y/v1beta", "api_key_ref": "env:G"},
    }
    multi_entry = load_providers({"providers": {"multi": multi}})["multi"]
    assert provider_families(multi_entry) == frozenset({OPENAI_FAMILY, GEMINI_FAMILY, PI_SURFACE})


def test_subscription_cannot_claim_pi_scope() -> None:
    """A claude/codex subscription cannot claim the pi scope.

    Both at parse time (a hand-edited config) and via set_default_provider
    (the menu path) — a claude/codex subscription can never drive pi, so
    persisting the scope would wedge pi on an unusable credential.
    """
    raw = {"kind": "subscription", "cli": "claude", "default": ["pi"]}
    with pytest.raises(OmnigentError):
        load_providers({"providers": {"claude-subscription": raw}})
    block = {"claude-subscription": {"kind": "subscription", "cli": "claude"}}
    with pytest.raises(OmnigentError):
        set_default_provider(block, "claude-subscription", PI_SURFACE)


def test_pi_subscription_claims_pi_scope() -> None:
    """A pi subscription (cli: pi) can default the pi surface.

    ``kind="subscription", cli="pi"`` signals "use Pi's own native auth". It
    may claim the pi scope, be set as the pi-surface default via
    ``set_default_provider``, and be returned by ``default_provider_for_harness``.
    """
    raw = {"kind": "subscription", "cli": "pi", "default": "pi"}
    providers = load_providers({"providers": {"pi-subscription": raw}})
    entry = providers["pi-subscription"]
    assert entry.kind == "subscription"
    assert entry.cli == "pi"
    assert PI_SURFACE in entry.default_families
    # A pi subscription serves no model family directly.
    assert ANTHROPIC_FAMILY not in entry.default_families
    assert OPENAI_FAMILY not in entry.default_families
    # default_provider_for_harness picks it up as the explicit pi default.
    config = {"providers": {"pi-subscription": raw}}
    assert default_provider_for_harness(config, "pi").name == "pi-subscription"
    # set_default_provider accepts the pi scope (this was the bug:
    # provider_families returned {} so the scope check rejected it).
    block: dict[str, object] = {"pi-subscription": {"kind": "subscription", "cli": "pi"}}
    result = set_default_provider(block, "pi-subscription", PI_SURFACE)
    reparsed = load_providers({"providers": result})
    assert PI_SURFACE in reparsed["pi-subscription"].default_families


def test_set_default_provider_pi_scope_round_trips_and_moves() -> None:
    """Setting the pi scope persists in a re-parseable form and moves cleanly.

    The ``default: true`` compact form must NOT absorb the pi scope on
    rewrite (re-parsing ``true`` would drop it — the round-trip bug), and
    moving the pi default to another provider must clear it from the first
    while leaving both providers' family defaults untouched.
    """
    providers: dict[str, object] = {
        "anthropic": _key_entry(ANTHROPIC_FAMILY, default=True),
        "openai": _key_entry(OPENAI_FAMILY, default=True),
    }
    after_first = set_default_provider(providers, "anthropic", PI_SURFACE)
    parsed = load_providers({"providers": after_first})
    # The pi scope survived a write→parse round-trip (not collapsed to true).
    assert parsed["anthropic"].default_families == frozenset({ANTHROPIC_FAMILY, PI_SURFACE})

    after_move = set_default_provider(after_first, "openai", PI_SURFACE)
    moved = load_providers({"providers": after_move})
    # pi moved to openai; each key kept its own family default.
    assert moved["anthropic"].default_families == frozenset({ANTHROPIC_FAMILY})
    assert moved["openai"].default_families == frozenset({OPENAI_FAMILY, PI_SURFACE})


@pytest.mark.parametrize(
    "raw,expect_pi",
    [
        # An inline key/gateway/local serves pi when it declares a pi-capable
        # family (anthropic / openai); databricks routes pi too.
        ({"kind": "key", "openai": {"base_url": "https://x/v1", "api_key_ref": "env:K"}}, True),
        (
            {"kind": "gateway", "anthropic": {"base_url": "https://x", "api_key_ref": "env:K"}},
            True,
        ),
        ({"kind": "databricks", "profile": "my-ws"}, True),
        # Bedrock mode is native-`omnigent claude` only — pi cannot use it.
        (
            {"kind": "bedrock", "anthropic": {"base_url": "https://x", "api_key_ref": "env:K"}},
            False,
        ),
        # A gemini-only inline key serves ONLY the Gemini surface, never pi.
        ({"kind": "key", "gemini": {"base_url": "https://x/v1", "api_key_ref": "env:K"}}, False),
        # A multi-family inline entry keeps pi via its anthropic / openai family.
        (
            {
                "kind": "gateway",
                "anthropic": {"base_url": "https://x", "api_key_ref": "env:K"},
                "gemini": {"base_url": "https://y/v1", "api_key_ref": "env:G"},
            },
            True,
        ),
        (
            {
                "kind": "key",
                "openai": {"base_url": "https://x/v1", "api_key_ref": "env:K"},
                "gemini": {"base_url": "https://y/v1", "api_key_ref": "env:G"},
            },
            True,
        ),
        # A claude/codex CLI login is unusable outside its own CLI — never pi-capable.
        ({"kind": "subscription", "cli": "claude"}, False),
        # A pi subscription explicitly opts into Pi's own native auth — pi-capable.
        ({"kind": "subscription", "cli": "pi"}, True),
    ],
)
def test_provider_families_pi_capability(raw: dict[str, object], expect_pi: bool) -> None:
    """``provider_families`` reports the pi scope only for pi-capable providers.

    pi-capable = an inline key/gateway/local declaring an anthropic or openai
    family, a databricks profile, or a pi subscription. A gemini-only key
    (Gemini surface only) and a claude/codex subscription (CLI-bound) are NOT
    pi-capable. This drives both the Pi page's credential list (which rows
    appear) and set-default validation — a regression in either direction lets
    the menu offer a credential pi can't use, or hides one it can.
    """
    entry = load_providers({"providers": {"p": raw}})["p"]
    assert (PI_SURFACE in provider_families(entry)) is expect_pi


def test_surface_default_model_prefers_anthropic_for_pi() -> None:
    """``surface_default_model`` mirrors pi's anthropic-preferred auth pick.

    A two-family gateway shows its anthropic default model under the Pi
    page (matching `_apply_provider_to_pi`'s auth-source order); a
    codex-only key shows its openai model; the family surfaces are
    unchanged direct lookups.
    """
    gateway = load_providers(
        {
            "providers": {
                "gw": {
                    "kind": "gateway",
                    "anthropic": {
                        "base_url": "https://gw",
                        "api_key_ref": "env:K",
                        "models": {"default": "claude-sonnet-4-6"},
                    },
                    "openai": {
                        "base_url": "https://gw/v1",
                        "api_key_ref": "env:K",
                        "models": {"default": "gpt-5.5"},
                    },
                }
            }
        }
    )["gw"]
    assert surface_default_model(gateway, PI_SURFACE) == "claude-sonnet-4-6"
    assert surface_default_model(gateway, OPENAI_FAMILY) == "gpt-5.5"

    openai_only = load_providers(
        {"providers": {"openai": _key_entry(OPENAI_FAMILY, model="gpt-5.5")}}
    )["openai"]
    assert surface_default_model(openai_only, PI_SURFACE) == "gpt-5.5"


# ── cli-config kind: parsing, families, readout ─────────────────────────────


def test_parse_cli_config_entry() -> None:
    """A cli-config entry parses with its pin fields and openai family.

    Failure means adoption-written entries stop loading (every configure
    open would crash) or the entry loses its harness surface.
    """
    from omnigent.onboarding.provider_config import load_providers, provider_families

    entry = load_providers(
        {
            "providers": {
                "codex-databricks": {
                    "kind": "cli-config",
                    "cli": "codex",
                    "model_provider": "Databricks",
                    "display_name": "Databricks Unity Gateway",
                    "default": True,
                }
            }
        }
    )["codex-databricks"]
    assert entry.kind == "cli-config"
    assert entry.cli == "codex"
    assert entry.model_provider == "Databricks"
    assert entry.display_name == "Databricks Unity Gateway"
    # A codex cli-config serves the openai surface AND is structurally
    # pi-capable: a Databricks Unity Gateway is reusable by Pi (its Anthropic
    # surface), so it can claim the pi scope. (``default: true`` deliberately
    # never expands to pi — only an explicit ``pi`` does — so default_families
    # stays openai-only here.)
    assert provider_families(entry) == frozenset({OPENAI_FAMILY, PI_SURFACE})
    assert entry.default_families == frozenset({OPENAI_FAMILY})


@pytest.mark.parametrize(
    "body,message_fragment",
    [
        # A `cli: codex` cli-config is recognized, so a missing model_provider
        # (its whole point) is a real error and must fail loud. (An unrecognized
        # cli like `claude` is instead SKIPPED by load_providers for forward
        # compatibility — see
        # test_load_providers_skips_unrecognized_cli_config_cli_without_raising —
        # so it is intentionally NOT in this "fails loud" list.)
        ({"kind": "cli-config", "cli": "codex"}, "'model_provider'"),
    ],
)
def test_parse_cli_config_entry_invalid(body: dict[str, object], message_fragment: str) -> None:
    """Malformed cli-config entries fail loud with a pointed message.

    Failure means a broken entry would parse into a launch that pins
    nothing (or the wrong CLI) at run time.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.provider_config import load_providers

    with pytest.raises(OmnigentError, match=r"cli-config|model_provider|cli"):
        load_providers({"providers": {"bad": body}})
    try:
        load_providers({"providers": {"bad": body}})
    except OmnigentError as exc:
        # The message names the missing/wrong field so the user can fix
        # config.yaml without reading source.
        assert message_fragment in str(exc)


def test_describe_active_credential_cli_config() -> None:
    """The /model readout describes a cli-config default truthfully.

    Failure means the readout would crash on (or misname) an adopted
    isaac-style provider.
    """
    from omnigent.onboarding.provider_config import describe_active_credential

    config = {
        "providers": {
            "codex-databricks": {
                "kind": "cli-config",
                "cli": "codex",
                "model_provider": "Databricks",
                "default": True,
            }
        }
    }
    cred = describe_active_credential(config, "codex")
    assert cred is not None
    assert cred.kind == "cli-config"
    assert cred.provider_name == "codex-databricks"
    # The source names the file and the pinned provider — the two facts a
    # user needs to find/edit the underlying credential.
    assert cred.source == "~/.codex/config.toml provider: Databricks"
    # No inline endpoint/model: both live in the CLI's own config.
    assert cred.base_url is None
    assert cred.model is None


def test_bedrock_kind_rejected_for_non_native_harnesses() -> None:
    """`kind: bedrock` is native-`omnigent claude` only; in-process harnesses fail loud.

    ``configure_agent_harness_with_provider`` has no Bedrock path — emitting the
    generic ``HARNESS_*_GATEWAY_*`` vars would silently point claude-sdk / pi at
    the Bedrock endpoint as if it were the Anthropic Messages API. Each non-native
    harness must raise rather than mis-configure.
    """
    from omnigent.errors import ErrorCode
    from omnigent.runtime.workflow import configure_agent_harness_with_provider

    entry = load_providers(
        {
            "providers": {
                "b": {
                    "kind": "bedrock",
                    "anthropic": {
                        "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                        "api_key": "k",
                        "models": {"default": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
                    },
                }
            }
        }
    )["b"]
    for harness in ("claude-sdk", "pi"):
        env: dict[str, str] = {}
        with pytest.raises(OmnigentError) as exc:
            configure_agent_harness_with_provider(env, entry, harness_type=harness)
        assert exc.value.code == ErrorCode.INVALID_INPUT
        assert env == {}  # nothing written before the raise


def test_default_provider_for_pi_skips_bedrock_default() -> None:
    """A bedrock Claude default is not handed to pi (native-claude only).

    pi can't drive Bedrock mode (configure_agent_harness_with_provider raises),
    so the unmapped-harness fallback must skip a kind: bedrock default and fall
    through to the next family — otherwise adding a Bedrock Claude default would
    turn a previously-working pi run (its own login) into a hard INVALID_INPUT
    error. The mapped claude-sdk harness still takes the bedrock default (its
    family); the fail-loud there is by design.
    """
    config = {
        "providers": {
            "bedrock": {
                "kind": "bedrock",
                "default": True,
                "anthropic": {
                    "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                    "api_key": "k",
                    "models": {"default": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
                },
            },
            "oai": {
                "kind": "key",
                "default": True,
                "openai": {"base_url": "https://api.openai.com/v1", "api_key": "k"},
            },
        }
    }
    assert default_provider_for_harness(config, "pi").name == "oai"
    assert default_provider_for_harness(config, "claude-sdk").name == "bedrock"


def test_default_provider_for_pi_none_when_only_bedrock_default() -> None:
    """A bedrock-only Claude default leaves pi with no provider (own login).

    With nothing pi can consume, the fallback returns None so pi uses its own
    auth, rather than handing it a bedrock provider that would fail loud.
    """
    config = {
        "providers": {
            "bedrock": {
                "kind": "bedrock",
                "default": True,
                "anthropic": {
                    "base_url": "https://bedrock-runtime.us-east-1.amazonaws.com",
                    "api_key": "k",
                    "models": {"default": "us.anthropic.claude-haiku-4-5-20251001-v1:0"},
                },
            }
        }
    }
    assert default_provider_for_harness(config, "pi") is None


def test_provider_credential_env_vars_collects_api_key_ref() -> None:
    """``provider_credential_env_vars`` collects ``api_key_ref: env:VAR`` names.

    When a gateway provider uses ``api_key_ref: env:MY_TOKEN``, both
    ``MY_TOKEN`` and its ``OMNIGENT_MY_TOKEN`` alias must be returned so the
    runner-spawn layer can forward them into the runner subprocess.
    """
    from omnigent.onboarding.provider_config import provider_credential_env_vars

    config = {
        "providers": {
            "my-gateway": {
                "kind": "gateway",
                "openai": {
                    "api_key_ref": "env:MY_TOKEN",
                    "base_url": "https://example.com/v1",
                    "models": {"default": "m"},
                },
            }
        }
    }
    result = provider_credential_env_vars(config)
    assert "MY_TOKEN" in result
    assert "OMNIGENT_MY_TOKEN" in result


def test_provider_credential_env_vars_collects_inline_dollar_ref() -> None:
    """``provider_credential_env_vars`` collects ``api_key: $VAR`` names.

    An inline ``$VAR`` reference in ``api_key`` must also be returned, since
    it is resolved lazily from the environment just like ``api_key_ref: env:VAR``.
    """
    from omnigent.onboarding.provider_config import provider_credential_env_vars

    config = {
        "providers": {
            "vendor": {
                "kind": "key",
                "anthropic": {
                    "api_key": "$CUSTOM_KEY",
                    "base_url": "https://api.anthropic.com",
                    "models": {"default": "m"},
                },
            }
        }
    }
    result = provider_credential_env_vars(config)
    assert "CUSTOM_KEY" in result
    assert "OMNIGENT_CUSTOM_KEY" in result


def test_provider_credential_env_vars_empty_for_keychain_and_auth_command() -> None:
    """``provider_credential_env_vars`` skips ``keychain:`` refs and ``auth_command``.

    Neither ``keychain:`` refs nor ``auth_command`` fields resolve from the
    environment, so they must not appear in the returned set.
    """
    from omnigent.onboarding.provider_config import provider_credential_env_vars

    config = {
        "providers": {
            "vendor": {
                "kind": "gateway",
                "openai": {
                    "auth_command": "my-cli token",
                    "base_url": "https://example.com/v1",
                    "models": {"default": "m"},
                },
            }
        }
    }
    assert provider_credential_env_vars(config) == frozenset()


def test_load_providers_skips_unrecognized_cli_config_cli_without_raising() -> None:
    """A `cli-config` entry naming an unknown CLI is skipped, not fatal.

    This is the version-skew guard: the first attempt persisted a
    `cli: claude` cli-config entry that OLDER runners' parser rejected, and
    because `load_providers` had no per-entry isolation, that single entry
    raised and crashed turn setup for EVERY harness. Now such an entry is
    dropped with a warning and the rest of the config still loads.
    """
    from omnigent.onboarding.provider_config import load_providers

    config = {
        "providers": {
            # The poison pill a newer build might write / that the reverted
            # build left in the field.
            "claude-databricks": {
                "kind": "cli-config",
                "cli": "claude",
                "display_name": "Databricks Unity Gateway",
                "default": True,
            },
            "openai": {
                "kind": "key",
                "openai": {"api_key": "sk-x", "base_url": "https://api.openai.com/v1"},
            },
        }
    }
    parsed = load_providers(config)  # must NOT raise
    assert set(parsed) == {"openai"}
    assert "claude-databricks" not in parsed


def test_load_providers_still_accepts_codex_cli_config() -> None:
    """The recognized `cli: codex` cli-config still parses (no over-broad skip)."""
    from omnigent.onboarding.provider_config import load_providers

    parsed = load_providers(
        {
            "providers": {
                "codex-databricks": {
                    "kind": "cli-config",
                    "cli": "codex",
                    "model_provider": "Databricks",
                }
            }
        }
    )
    assert parsed["codex-databricks"].cli == "codex"
    assert parsed["codex-databricks"].model_provider == "Databricks"


def test_load_providers_still_raises_on_malformed_known_shape() -> None:
    """Resilience is targeted: a malformed KNOWN shape still fails loud.

    Skipping is only for an unrecognized cli-config CLI (a newer-build shape).
    A recognized shape with a real error (a `key` provider configuring no
    family) must still raise so user typos aren't silently dropped.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.provider_config import load_providers

    with pytest.raises(OmnigentError):
        load_providers({"providers": {"bad": {"kind": "key"}}})


def test_claude_sdk_resolution_survives_stray_cli_config_claude_entry() -> None:
    """The EXACT reverted failure: claude-sdk resolution over a poisoned config.

    The revert stack was `_build_claude_sdk_spawn_env` →
    `_resolve_provider_for_build` → `default_provider_for_harness("claude-sdk")`
    → `load_providers` → raise. With resilience the stray entry is skipped, so
    resolution returns the next usable anthropic default (or None) instead of
    crashing every claude-sdk turn.
    """
    from omnigent.onboarding.provider_config import default_provider_for_harness

    config = {
        "providers": {
            "claude-databricks": {"kind": "cli-config", "cli": "claude", "default": True},
            "vendor-anthropic": {
                "kind": "key",
                "default": "anthropic",
                "anthropic": {"api_key": "sk-x", "base_url": "https://api.anthropic.com"},
            },
        }
    }
    entry = default_provider_for_harness(config, "claude-sdk")  # must NOT raise
    assert entry is not None and entry.name == "vendor-anthropic"


def test_resolve_model_tier_follows_alias_chain() -> None:
    """A ``models:`` value that names another tier resolves to its id.

    Deployments alias tier names to ids (``deepseek-pro: deepseek-v4-pro``)
    and reference the alias from other keys (``default: deepseek-pro``), so
    both accessors must agree on which string is the concrete id.
    """
    family = FamilyConfig(
        base_url="http://bifrost.example.com/v1",
        models={
            "default": "deepseek-pro",
            "deepseek-pro": "deepseek-v4-pro",
            "glm": "GLM-5.3",
        },
    )
    # ``default_model`` stays the raw accessor; resolution is explicit.
    assert family.default_model == "deepseek-pro"
    assert family.resolve_model_tier(family.default_model or "") == "deepseek-v4-pro"
    # An entry naming no other tier passes through untouched.
    assert family.resolve_model_tier("GLM-5.3") == "GLM-5.3"


def test_resolve_model_tier_is_bounded_on_cyclic_aliases() -> None:
    """A cyclic alias map terminates instead of looping."""
    family = FamilyConfig(base_url="http://bifrost.example.com/v1", models={"a": "b", "b": "a"})
    assert family.resolve_model_tier("a") == "a"
    assert family.resolve_model_tier("b") == "b"


def test_resolve_model_tier_without_models_map_is_passthrough() -> None:
    """No ``models:`` map → nothing to resolve."""
    family = FamilyConfig(base_url="http://bifrost.example.com/v1")
    assert family.resolve_model_tier("gpt-5") == "gpt-5"


@pytest.mark.parametrize(
    "raw,expected_allowlist,expected_defaults",
    [
        (
            {
                "kind": "subscription",
                "cli": "codex",
                "default": True,
                "allowed_workspace_ids": ["workspace-example", "workspace-example-2"],
            },
            {"allowed_workspace_ids": ("workspace-example", "workspace-example-2")},
            frozenset({OPENAI_FAMILY}),
        ),
        (
            {
                "kind": "subscription",
                "cli": "claude",
                "default": True,
                "allowed_organization_ids": ["org-example"],
            },
            {"allowed_organization_ids": ("org-example",)},
            frozenset({ANTHROPIC_FAMILY}),
        ),
        (
            {
                "kind": "subscription",
                "cli": "antigravity",
                "default": True,
                "allowed_domains": ["example.com"],
                "allowed_gcp_projects": ["example-project"],
            },
            {
                "allowed_domains": ("example.com",),
                "allowed_gcp_projects": ("example-project",),
            },
            frozenset({GEMINI_FAMILY}),
        ),
        (
            {
                "kind": "subscription",
                "cli": "copilot",
                "allowed_organizations": ["example-org"],
            },
            {"allowed_organizations": ("example-org",)},
            frozenset(),
        ),
    ],
)
def test_subscription_tenant_allowlist_parses_per_cli(
    raw: dict[str, object],
    expected_allowlist: dict[str, tuple[str, ...]],
    expected_defaults: frozenset[str],
) -> None:
    """Each subscription CLI parses its own tenant-allowlist fields.

    The parsed values are exposed on the entry for server-side login
    checks, and the CLI's family default is unchanged by the allowlist
    (antigravity defaults the gemini family; copilot defaults nothing).
    """
    entry = load_providers({"providers": {"subscription": raw}})["subscription"]
    assert entry.tenant_allowlist == expected_allowlist
    assert entry.default_families == expected_defaults
    for field_name, values in expected_allowlist.items():
        assert entry.allowlist_for(field_name) == values
    assert entry.allowlist_for("allowed_domains") == expected_allowlist.get("allowed_domains")


def test_antigravity_subscription_defaults_gemini_family_only() -> None:
    """An antigravity subscription is the gemini default, nothing else."""
    raw = {"kind": "subscription", "cli": "antigravity", "default": "gemini"}
    config: dict[str, object] = {"providers": {"antigravity-subscription": raw}}
    entry = load_providers(config)["antigravity-subscription"]
    assert provider_families(entry) == frozenset({GEMINI_FAMILY})
    resolved = default_provider_for_harness(config, "antigravity-native")
    assert resolved is not None and resolved.name == "antigravity-subscription"
    for bad_default in ("openai", "anthropic", "pi"):
        with pytest.raises(OmnigentError):
            load_providers(
                {
                    "providers": {
                        "antigravity-subscription": {
                            "kind": "subscription",
                            "cli": "antigravity",
                            "default": bad_default,
                        }
                    }
                }
            )


@pytest.mark.parametrize(
    "raw",
    [
        {"kind": "subscription", "cli": "codex", "allowed_domains": ["example.com"]},
        {"kind": "subscription", "cli": "claude", "allowed_workspace_ids": ["workspace-example"]},
        {"kind": "subscription", "cli": "antigravity", "allowed_organizations": ["example-org"]},
        {"kind": "subscription", "cli": "copilot", "allowed_gcp_projects": ["example-project"]},
        {"kind": "subscription", "cli": "pi", "allowed_organizations": ["example-org"]},
        {"kind": "subscription", "cli": "some-cli", "allowed_domains": ["example.com"]},
        {
            "kind": "key",
            "openai": {"base_url": "https://example.com/v1", "api_key_ref": "env:K"},
            "allowed_domains": ["example.com"],
        },
        {
            "kind": "databricks",
            "profile": "example-profile",
            "allowed_organizations": ["example-org"],
        },
    ],
)
def test_tenant_allowlist_field_on_wrong_cli_or_kind_is_an_error(raw: dict[str, object]) -> None:
    """An allowlist field that does not apply is rejected, never ignored.

    Silently dropping it would leave a login restriction the operator
    believes is enforced actually inert.
    """
    with pytest.raises(OmnigentError, match="allowed_"):
        load_providers({"providers": {"provider": raw}})


@pytest.mark.parametrize(
    "bad_value",
    [[], "workspace-example", [123], [""], ["  "], None, {"id": "workspace-example"}],
)
def test_tenant_allowlist_invalid_values_are_errors(bad_value: object) -> None:
    """Empty/non-list/non-string allowlists fail closed at parse time.

    An empty list in particular must not silently mean either
    lock-everyone-out or no restriction.
    """
    raw = {"kind": "subscription", "cli": "codex", "allowed_workspace_ids": bad_value}
    with pytest.raises(OmnigentError, match="allowed_workspace_ids"):
        load_providers({"providers": {"codex-subscription": raw}})


def test_tenant_allowlist_values_are_stripped_and_deduplicated() -> None:
    raw = {
        "kind": "subscription",
        "cli": "copilot",
        "allowed_organizations": [" example-org ", "example-org", "other-example-org"],
    }
    entry = load_providers({"providers": {"copilot-subscription": raw}})["copilot-subscription"]
    assert entry.allowlist_for("allowed_organizations") == ("example-org", "other-example-org")


@pytest.mark.parametrize("default_value", [True, "true", "openai", ["openai"], "pi"])
def test_copilot_subscription_cannot_be_a_family_default(default_value: object) -> None:
    """Copilot serves no family, so any ``default:`` claim is an error."""
    raw = {
        "kind": "subscription",
        "cli": "copilot",
        "default": default_value,
        "allowed_organizations": ["example-org"],
    }
    with pytest.raises(OmnigentError, match=r"copilot.*cannot be a family default"):
        load_providers({"providers": {"copilot-subscription": raw}})


@pytest.mark.parametrize("default_value", [False, "false", ""])
def test_copilot_subscription_without_default_parses(default_value: object) -> None:
    raw = {"kind": "subscription", "cli": "copilot", "default": default_value}
    entry = load_providers({"providers": {"copilot-subscription": raw}})["copilot-subscription"]
    assert entry.default_families == frozenset()
    assert provider_families(entry) == frozenset()


def test_copilot_default_rejected_by_write_paths() -> None:
    """The menu/write helpers refuse to make copilot a default too."""
    block: dict[str, object] = {
        "copilot-subscription": {
            "kind": "subscription",
            "cli": "copilot",
            "allowed_organizations": ["example-org"],
        }
    }
    with pytest.raises(OmnigentError, match="copilot"):
        set_default_provider(block, "copilot-subscription")
    with pytest.raises(OmnigentError, match="copilot"):
        set_default_provider(block, "copilot-subscription", OPENAI_FAMILY)
    entry = {"kind": "subscription", "cli": "copilot", "allowed_organizations": ["example-org"]}
    with pytest.raises(OmnigentError, match="copilot"):
        provider_entry_settings("copilot-subscription", entry, make_default=True)
    settings = provider_entry_settings("copilot-subscription", entry, make_default=False)
    assert settings == {"providers": {"copilot-subscription": entry}}


def test_tenant_allowlist_round_trips_through_config_shape() -> None:
    """Parse → config fragment → re-parse preserves the allowlist exactly."""
    raw = {
        "kind": "subscription",
        "cli": "antigravity",
        "default": True,
        "allowed_domains": ["example.com", "example.org"],
        "allowed_gcp_projects": ["example-project"],
    }
    entry = load_providers({"providers": {"antigravity-subscription": raw}})[
        "antigravity-subscription"
    ]
    rebuilt = {"kind": "subscription", "cli": "antigravity", "default": True}
    rebuilt.update(entry.tenant_allowlist_config())
    reparsed = load_providers({"providers": {"antigravity-subscription": rebuilt}})[
        "antigravity-subscription"
    ]
    assert reparsed.tenant_allowlist == entry.tenant_allowlist
    assert reparsed.default_families == entry.default_families


def test_set_default_provider_preserves_tenant_allowlist() -> None:
    """Rewriting defaults keeps allowlist fields; unset stays omitted."""
    block: dict[str, object] = {
        "antigravity-subscription": {
            "kind": "subscription",
            "cli": "antigravity",
            "allowed_domains": ["example.com"],
        },
        "claude-subscription": {"kind": "subscription", "cli": "claude", "default": True},
    }
    result = set_default_provider(block, "antigravity-subscription", GEMINI_FAMILY)
    antigravity_body = result["antigravity-subscription"]
    assert isinstance(antigravity_body, dict)
    assert antigravity_body["allowed_domains"] == ["example.com"]
    assert antigravity_body["default"] is True
    claude_body = result["claude-subscription"]
    assert isinstance(claude_body, dict)
    assert not any(field_name.startswith("allowed_") for field_name in claude_body)
    reparsed = load_providers({"providers": result})
    assert reparsed["antigravity-subscription"].allowlist_for("allowed_domains") == (
        "example.com",
    )
    assert reparsed["claude-subscription"].tenant_allowlist == {}
    assert reparsed["claude-subscription"].tenant_allowlist_config() == {}


def test_drop_unserved_default_scopes_preserves_tenant_allowlist() -> None:
    """Repairing a copilot entry's stray default keeps its allowlist."""
    entry = {
        "kind": "subscription",
        "cli": "copilot",
        "default": True,
        "allowed_organizations": ["example-org"],
    }
    repaired = drop_unserved_default_scopes("copilot-subscription", entry)
    assert repaired == {
        "kind": "subscription",
        "cli": "copilot",
        "allowed_organizations": ["example-org"],
    }


@pytest.mark.parametrize(
    "cli,default_value,expected_defaults",
    [
        ("claude", True, frozenset({ANTHROPIC_FAMILY})),
        ("codex", True, frozenset({OPENAI_FAMILY})),
        ("pi", "pi", frozenset({PI_SURFACE})),
        ("some-cli", None, frozenset()),
    ],
)
def test_existing_subscriptions_without_allowlist_still_parse(
    cli: str, default_value: object, expected_defaults: frozenset[str]
) -> None:
    """Pre-existing subscription shapes are unchanged (no allowlist)."""
    raw: dict[str, object] = {"kind": "subscription", "cli": cli}
    if default_value is not None:
        raw["default"] = default_value
    entry = load_providers({"providers": {"subscription": raw}})["subscription"]
    assert entry.default_families == expected_defaults
    assert entry.tenant_allowlist == {}


def test_provider_entry_direct_construction_validates_allowlist() -> None:
    """Programmatic entries get the same fail-closed checks as parsing."""
    entry = ProviderEntry(
        name="copilot-subscription",
        kind="subscription",
        cli="copilot",
        tenant_allowlist={"allowed_organizations": ["example-org"]},  # type: ignore[dict-item]
    )
    assert entry.allowlist_for("allowed_organizations") == ("example-org",)
    with pytest.raises(OmnigentError, match="allowed_domains"):
        ProviderEntry(
            name="copilot-subscription",
            kind="subscription",
            cli="copilot",
            tenant_allowlist={"allowed_domains": ("example.com",)},
        )
    with pytest.raises(OmnigentError, match="copilot"):
        ProviderEntry(
            name="copilot-subscription",
            kind="subscription",
            cli="copilot",
            default_families=frozenset({OPENAI_FAMILY}),
        )
