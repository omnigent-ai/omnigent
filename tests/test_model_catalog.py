"""Unit tests for ``omnigent/model_catalog.py``.

The catalog backs ``sys_list_models`` and the dispatch gate's
canonical→local model-id normalization: provider resolution must mirror
the spawn paths' precedence, and enumeration must hit each provider
kind's real listing endpoint. HTTP is mocked at the transport boundary
(``httpx.MockTransport``) with realistic provider payloads; the
Databricks credential mint is stubbed with the real
:class:`WorkspaceCreds` type.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cachetools import TTLCache

import omnigent.models.model_catalog as model_catalog
from omnigent.models.model_catalog import (
    ModelEntry,
    ModelListing,
    ResolvedModelProvider,
    catalog_for_spec,
    catalog_model_entries,
    list_models_for_worker,
    model_configuration_source,
    model_family_token,
    resolve_catalog_model,
    resolve_model_provider,
    spec_harness,
)
from omnigent.models.model_fallbacks import _SMART_ROUTING_FALLBACKS
from omnigent.models.model_metadata import (
    ModelCapability,
    ModelCostTier,
    ModelIntent,
    ModelMetadata,
    ModelReasoningMetadata,
    ModelReasoningMode,
    ModelWireAPI,
)
from omnigent.models.model_resolver import ModelResolutionError, ModelResolutionSource
from omnigent.onboarding.ambient import DetectedProvider
from omnigent.onboarding.providers import ModelInfo
from omnigent.runtime.credentials.databricks import WorkspaceCreds
from omnigent.spec.types import AgentSpec, ApiKeyAuth, DatabricksAuth, ExecutorSpec, ProviderAuth


@pytest.fixture(autouse=True)
def _fresh_catalog_cache() -> Iterator[None]:
    """Reset the module TTL cache so tests never replay each other's listings.

    :yields: None.
    """
    model_catalog.clear_model_catalog_cache()
    yield
    model_catalog.clear_model_catalog_cache()


@pytest.fixture(autouse=True)
def _no_ambient_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable ambient credential detection for hermetic resolution.

    Without this, a dev box's env keys / CLI logins leak into the
    no-explicit-default fallthrough and resolution becomes
    machine-dependent.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr("omnigent.onboarding.detected.detect_providers", list)


def _isolate_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, yaml_text: str) -> None:
    """Point the provider config layer at an isolated config file.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir to hold ``config.yaml``.
    :param yaml_text: The config file contents, e.g. a ``providers:`` block.
    """
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DISABLE_KEYRING", "1")
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    (tmp_path / "config.yaml").write_text(yaml_text)


def _worker_spec(harness: str, **executor_kwargs: object) -> AgentSpec:
    """Build a real worker spec declaring *harness*.

    :param harness: The worker harness, e.g. ``"claude-native"``.
    :param executor_kwargs: Extra :class:`ExecutorSpec` fields, e.g.
        ``auth=DatabricksAuth(profile="p")``.
    :returns: An :class:`AgentSpec` shaped like a polly worker.
    """
    return AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}, **executor_kwargs),  # type: ignore[arg-type]
    )


_CODEX_WRAPPER_CONFIG = (
    "harness:\n  codex-native:\n    app_server:\n      command: wrap\n      args: [codex]\n"
)


@pytest.mark.parametrize("codex_wrapper", [False, True], ids=["direct", "codex-wrapper"])
@pytest.mark.parametrize("cache_state", ["fresh", "stale", "missing"])
@pytest.mark.parametrize(
    "provider_config",
    ["{}", "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: true\n"],
    ids=["unconfigured", "subscription"],
)
def test_managed_claude_gateway_uses_native_catalog(
    cache_state: str,
    provider_config: str,
    codex_wrapper: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _no_configured_codex_app_server_command: Callable[[], tuple[str, ...]],
) -> None:
    from omnigent.harnesses.claude_native.main import claude_catalog_fingerprint
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    if codex_wrapper:
        # A Codex app-server wrapper leaves the Claude catalog alone.
        monkeypatch.setattr(
            app_server, "_configured_app_server_command", _no_configured_codex_app_server_command
        )
        provider_config = provider_config.removeprefix("{}") + _CODEX_WRAPPER_CONFIG
    _isolate_config(monkeypatch, tmp_path, provider_config)
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                "apiKeyHelper": "echo test-token",
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    monkeypatch.setattr(model_catalog_store, "_data_dir", lambda: tmp_path)
    model_id = "system.ai.claude-sonnet-5-5[1m]"
    fingerprint = claude_catalog_fingerprint(None)
    if cache_state != "missing":
        model_catalog_store.write_catalog(
            "claude-native",
            fingerprint,
            [
                {"id": "sonnet", "model": model_id, "isDefault": True},
                {"id": model_id, "model": model_id},
            ],
        )
        if cache_state == "stale":
            old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
            os.utime(model_catalog_store.catalog_path("claude-native", fingerprint), (old, old))
    spec = _worker_spec("claude-native")

    provider = resolve_model_provider(spec, "claude-native")
    assert provider.kind == "cli-config"
    assert provider.cli == "claude"
    assert provider.base_url == "https://gateway.example/anthropic"
    listing = list_models_for_worker(spec, "claude-native")
    assert listing.source == ("static" if cache_state == "missing" else "cli")
    assert listing.verified is (cache_state == "fresh")
    assert [model.id for model in listing.models] == (
        [] if cache_state == "missing" else [model_id]
    )
    assert "no usable model provider" not in listing.note
    assert "app-server command" not in listing.note


@pytest.mark.parametrize("harness", ["claude-native", "native-claude", "claude-sdk"])
def test_managed_claude_gateway_preserves_explicit_provider(
    harness: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_config(monkeypatch, tmp_path, "{}")
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                "apiKeyHelper": "echo test-token",
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    spec = _worker_spec(harness, auth=DatabricksAuth(profile="explicit"))

    provider = resolve_model_provider(spec, harness)
    assert provider.kind == "databricks"
    assert provider.profile == "explicit"
    unconfigured = resolve_model_provider(_worker_spec(harness), harness)
    assert unconfigured.kind == ("none" if harness == "claude-sdk" else "cli-config")
    monkeypatch.delenv("OMNIGENT_TEST_MISSING_KEY", raising=False)
    (tmp_path / "config.yaml").write_text(
        "providers:\n  explicit:\n    kind: key\n    anthropic:\n"
        "      base_url: https://api.anthropic.com\n"
        "      api_key: $OMNIGENT_TEST_MISSING_KEY\n"
    )
    unusable = _worker_spec(harness, auth=ProviderAuth(name="explicit"))
    assert resolve_model_provider(unusable, harness).kind == "none"


def test_managed_claude_gateway_beats_global_auth_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A spec pinning no route is labelled with the managed gateway, not global ``auth:``."""
    _isolate_config(monkeypatch, tmp_path, "auth:\n  type: databricks\n  profile: oss\n")
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                "apiKeyHelper": "echo test-token",
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )

    provider = resolve_model_provider(_worker_spec("claude-native"), "claude-native")
    assert provider.kind == "cli-config"
    assert provider.base_url == "https://gateway.example/anthropic"
    pinned = _worker_spec("claude-native", auth=DatabricksAuth(profile="explicit"))
    assert resolve_model_provider(pinned, "claude-native").profile == "explicit"


def test_managed_claude_gateway_keeps_ambient_key_label(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Managed settings only displace a global ``auth:``, not an ambient key route."""
    _isolate_config(monkeypatch, tmp_path, "{}")
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps(
            {
                "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                "apiKeyHelper": "echo test-token",
            }
        )
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
    monkeypatch.setattr(
        "omnigent.onboarding.detected.detect_providers",
        lambda: [
            DetectedProvider(
                name="anthropic", kind="key", family="anthropic", source="$ANTHROPIC_API_KEY"
            )
        ],
    )

    provider = resolve_model_provider(_worker_spec("claude-native"), "claude-native")
    assert provider.kind == "key"


@pytest.mark.parametrize(
    ("managed_url", "helper"),
    [
        ("https://gateway.example/anthropic", None),
        ("https://api.anthropic.com", "echo test-token"),
        (None, "echo test-token"),
    ],
)
def test_managed_claude_settings_require_gateway_and_credential(
    managed_url: str | None, helper: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_config(monkeypatch, tmp_path, "{}")
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(
        json.dumps({"env": {"ANTHROPIC_BASE_URL": managed_url}, "apiKeyHelper": helper})
    )
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )

    assert resolve_model_provider(_worker_spec("claude-native"), "claude-native").kind == "none"


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        pytest.param(ResolvedModelProvider(kind="none"), None, id="none"),
        pytest.param(
            ResolvedModelProvider(kind="subscription", cli="claude"),
            {"kind": "subscription", "label": "Subscription", "name": "claude"},
            id="subscription",
        ),
        pytest.param(
            ResolvedModelProvider(kind="databricks", profile="production-west"),
            {"kind": "databricks", "label": "Workspace", "name": "production-west"},
            id="databricks",
        ),
        pytest.param(
            ResolvedModelProvider(
                kind="gateway",
                detail="provider 'production'",
                base_url="https://gateway.example.com/v1",
            ),
            {
                "kind": "gateway",
                "label": "AI Gateway",
                "name": "production",
                "host": "gateway.example.com",
            },
            id="gateway",
        ),
        pytest.param(
            ResolvedModelProvider(
                kind="local",
                detail="provider 'ollama'",
                base_url="http://localhost:11434/v1",
            ),
            {
                "kind": "local",
                "label": "Local",
                "name": "ollama",
                "host": "localhost:11434",
            },
            id="local",
        ),
        pytest.param(
            ResolvedModelProvider(
                kind="bedrock",
                family="anthropic",
                detail="provider 'production-bedrock'",
                base_url="https://bedrock-runtime.us-west-2.amazonaws.com",
            ),
            {
                "kind": "bedrock",
                "label": "Bedrock",
                "name": "production-bedrock",
                "host": "bedrock-runtime.us-west-2.amazonaws.com",
            },
            id="bedrock",
        ),
        pytest.param(
            ResolvedModelProvider(kind="cli-config", cli="codex", detail="config.toml"),
            {"kind": "cli-config", "label": "CLI config", "name": "config.toml"},
            id="cli-config",
        ),
        pytest.param(
            ResolvedModelProvider(
                kind="key",
                family="anthropic",
                base_url="https://must-not-leak:secret@api.anthropic.com:8443/v1",
                api_key="must-not-leak",
            ),
            {
                "kind": "key",
                "label": "API key",
                "name": "anthropic",
                "host": "api.anthropic.com:8443",
            },
            id="api-key",
        ),
        pytest.param(
            ResolvedModelProvider(
                kind="gateway",
                detail="provider 'production'",
                base_url="https://[malformed/v1",
            ),
            {"kind": "gateway", "label": "AI Gateway", "name": "production"},
            id="malformed-url",
        ),
    ],
)
def test_model_configuration_source_exposes_only_safe_coordinates(
    provider: ResolvedModelProvider, expected: dict[str, str] | None
) -> None:
    """Composer metadata identifies the connection without serializing credentials."""
    source = model_configuration_source(provider)
    assert source == expected
    assert "must-not-leak" not in repr(source)
    assert "secret" not in repr(source)


def test_native_claude_legacy_api_key_source_is_its_cli_subscription() -> None:
    """Native Claude ignores legacy API-key auth while SDK Claude consumes it."""
    provider = ResolvedModelProvider(
        kind="key",
        family="anthropic",
        api_key="must-not-leak",
        detail="api_key auth",
    )

    assert model_configuration_source(provider, harness="claude-native") == {
        "kind": "subscription",
        "label": "Subscription",
        "name": "claude",
    }
    assert model_configuration_source(provider, harness="claude-sdk") == {
        "kind": "key",
        "label": "API key",
        "name": "anthropic",
    }


_DATABRICKS_DEFAULT_CONFIG = (
    "providers:\n  workspace:\n    kind: databricks\n    profile: prof-a\n    default: true\n"
)


# Helper for Unity Catalog model-services fixtures (pi path only).
def _uc_service(name: str, api_types: list[str]) -> dict:
    return {"name": f"model-services/{name}", "supported_api_types": api_types}


# Realistic legacy serving-endpoints page used when UC discovery fails.
_SERVING_ENDPOINTS_PAGE = {
    "endpoints": [
        {
            "name": "databricks-claude-sonnet-4-6",
            "creator": "system",
            "task": "llm/v1/chat",
            "state": {"ready": "READY"},
        },
        {
            "name": "databricks-gpt-5-4",
            "creator": "system",
            "task": "llm/v1/chat",
            "state": {"ready": "READY"},
        },
        {
            "name": "databricks-meta-llama-3-3-70b-instruct",
            "creator": "system",
            "task": "llm/v1/chat",
            "state": {"ready": "READY"},
        },
        {
            "name": "databricks-bge-large-en",
            "creator": "system",
            "task": "llm/v1/embeddings",
            "state": {"ready": "READY"},
        },
    ]
}


# ── Provider resolution ────────────────────────────────────


def test_resolve_provider_databricks_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A databricks default provider resolves to its profile for every worker.

    If this regressed, the dispatch gate could not localize canonical
    ids for gateway children and ``sys_list_models`` would report no
    gateway source.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    for harness in ("claude-native", "codex-native", "pi", "pi-native", "native-pi"):
        provider = resolve_model_provider(_worker_spec(harness), harness)
        assert provider.kind == "databricks", f"harness {harness}: {provider}"
        assert provider.profile == "prof-a"


@pytest.mark.parametrize(
    "harness",
    ["antigravity-native", "native-antigravity", "agy-native", "native-agy"],
)
def test_resolve_provider_antigravity_native_aliases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, harness: str
) -> None:
    """Every native agy spelling reaches the same provider resolver."""
    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec(harness, auth=ApiKeyAuth(api_key="gemini-test-key"))
    provider = resolve_model_provider(spec, harness)
    assert provider.kind == "key"
    assert provider.api_key == "gemini-test-key"


def test_resolve_provider_key_kind_resolves_family_credential(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A key provider resolves base_url + secret for the harness family.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  anthropic:\n"
        "    kind: key\n"
        "    default: true\n"
        "    anthropic:\n"
        "      base_url: https://api.anthropic.com\n"
        "      api_key: $ANTHROPIC_API_KEY\n",
    )
    provider = resolve_model_provider(_worker_spec("claude-native"), "claude-native")
    assert provider.kind == "key"
    assert provider.family == "anthropic"
    assert provider.base_url == "https://api.anthropic.com"
    # The $VAR reference resolved to the real secret — the enumerator
    # authenticates with this value.
    assert provider.api_key == "sk-ant-test"


def test_resolve_provider_subscription_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A subscription default resolves to its CLI (static enumeration).

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: true\n",
    )
    provider = resolve_model_provider(_worker_spec("claude-native"), "claude-native")
    assert provider.kind == "subscription"
    assert provider.cli == "claude"


def test_resolve_provider_cli_config_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config default resolves as usable, never "no credentials".

    The entry's credential lives in the codex CLI's own ``config.toml``
    (an auth command / env key codex runs at launch), so the catalog has
    nothing to resolve statically — falling into the inline-family loop
    used to misreport the worker as having no resolvable credentials.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  codex-gateway:\n    kind: cli-config\n    cli: codex\n"
        "    model_provider: Databricks\n    default: true\n",
    )
    provider = resolve_model_provider(_worker_spec("codex-native"), "codex-native")
    assert provider.kind == "cli-config"
    assert provider.cli == "codex"
    assert "codex-gateway" in provider.detail
    assert "Databricks" in provider.detail


@pytest.mark.parametrize("harness", ["cursor", "cursor-native", "native-cursor"])
def test_resolve_provider_cursor_is_cli_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, harness: str
) -> None:
    """Cursor harnesses resolve to cursor-agent's own login, not ``none``.

    cursor-agent has no omnigent-side provider config — it always brings
    its own stored login — so the resolution must not fall through to the
    "harness has no model-provider resolution" dead-worker note.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    :param harness: The cursor harness spelling under test.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    provider = resolve_model_provider(_worker_spec(harness), harness)
    assert provider.kind == "subscription"
    assert provider.cli == "cursor-agent"


def test_resolve_provider_spec_databricks_auth_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit spec ``auth: {type: databricks}`` resolves to that profile.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec("claude-native", auth=DatabricksAuth(profile="spec-prof"))
    provider = resolve_model_provider(spec, "claude-native")
    assert provider.kind == "databricks"
    assert provider.profile == "spec-prof"


def test_resolve_provider_spec_api_key_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit ``api_key`` auth resolves to a vendor-direct key provider.

    The claude-family harness maps to the anthropic family with the
    vendor's canonical base URL when the spec names none.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec("claude-native", auth=ApiKeyAuth(api_key="sk-ant-inline"))
    provider = resolve_model_provider(spec, "claude-native")
    assert provider.kind == "key"
    assert provider.family == "anthropic"
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.api_key == "sk-ant-inline"


def test_resolve_provider_legacy_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A legacy ``executor.config["profile"]`` resolves to databricks.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(
            type="omnigent", config={"harness": "codex-native", "profile": "legacy-prof"}
        ),
    )
    provider = resolve_model_provider(spec, "codex-native")
    assert provider.kind == "databricks"
    assert provider.profile == "legacy-prof"


@pytest.mark.parametrize(
    "model",
    ["databricks-claude-opus-4-8", "system.ai.claude-opus-4-8"],
)
def test_resolve_provider_databricks_model_prefix_uses_env_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str
) -> None:
    """A Databricks spec model routes via the runner-env profile.

    Mirrors the spawn builders' model-prefix heuristic plus the native
    launch paths' ``DATABRICKS_CONFIG_PROFILE`` fallback.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    monkeypatch.setenv("DATABRICKS_CONFIG_PROFILE", "env-prof")
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(
            type="omnigent",
            config={"harness": "pi"},
            model=model,
        ),
    )
    provider = resolve_model_provider(spec, "pi")
    assert provider.kind == "databricks"
    assert provider.profile == "env-prof"


@pytest.mark.parametrize(
    ("spec", "harness"),
    [
        # No providers, no auth, no ambient → nothing resolves.
        pytest.param(_worker_spec("claude-native"), "claude-native", id="nothing-configured"),
        # A harness outside the provider-resolution map.
        pytest.param(_worker_spec("unknown-harness"), "unknown-harness", id="unknown-harness"),
        # A structural stub without spec attributes must degrade, not raise.
        pytest.param(
            SimpleNamespace(executor=SimpleNamespace(type="omnigent", config={})),
            "claude-native",
            id="structural-stub",
        ),
    ],
)
def test_resolve_provider_none_cases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    spec: object,
    harness: str,
) -> None:
    """Unresolvable workers come back as kind ``"none"``, never an exception.

    The gate passes models through unchanged on ``"none"`` and the tool
    reports the row as a dead worker — a raise here would crash both.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    :param spec: The worker spec under test.
    :param harness: The worker harness under test.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    provider = resolve_model_provider(spec, harness)
    assert provider.kind == "none"
    # The detail is what surfaces in the tool's note — it must say why.
    assert provider.detail != ""


# ── Per-harness legacy auth parity with the spawn-env builders ─────


@pytest.mark.parametrize("harness", ["codex-native", "pi"])
@pytest.mark.parametrize(
    "executor_kwargs",
    [
        pytest.param({"auth": ApiKeyAuth(api_key="sk-unconsumed")}, id="api-key-auth"),
        pytest.param({"auth": DatabricksAuth(profile="unconsumed-prof")}, id="databricks-auth"),
        pytest.param({"profile": "top-level-prof"}, id="top-level-executor-profile"),
    ],
)
def test_resolve_provider_codex_pi_ignore_legacy_auth_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness: str,
    executor_kwargs: dict[str, object],
) -> None:
    """codex / pi report ``none`` for legacy auth fields their builders skip.

    ``_build_codex_spawn_env`` / ``_build_pi_spawn_env`` consume ONLY
    ``config["profile"]`` and the ``databricks-*`` model prefix — never
    ``auth:`` blocks or top-level ``executor.profile``. If the catalog
    resolved these fields anyway, ``sys_list_models`` would advertise
    models the spawned child has no credentials to reach (the resolution
    parity gap).

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    :param harness: The worker harness under test.
    :param executor_kwargs: The legacy auth field the builder ignores.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    provider = resolve_model_provider(_worker_spec(harness, **executor_kwargs), harness)
    assert provider.kind == "none", f"{harness} must not consume {executor_kwargs}: {provider}"
    # The note must steer the author to the config shape the spawn path
    # actually reads, not just say "unconfigured".
    assert "does not consume legacy auth" in provider.detail
    assert "providers" in provider.detail


def test_resolve_provider_claude_sdk_consumes_top_level_executor_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """claude-sdk DOES consume the deprecated top-level ``executor.profile``.

    The contrast case to the codex/pi test above:
    ``_build_claude_sdk_spawn_env`` reads ``config["profile"] or
    executor.profile``, so the catalog must resolve it too — reporting
    ``none`` here would mark a perfectly routable claude worker dead.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec("claude-native", profile="top-level-prof")
    provider = resolve_model_provider(spec, "claude-native")
    assert provider.kind == "databricks"
    assert provider.profile == "top-level-prof"


def test_resolve_provider_openai_agents_api_key_auth_keeps_base_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """openai-agents resolves spec ``api_key`` auth with its base_url.

    ``_build_openai_agents_sdk_spawn_env`` threads ``auth.base_url``
    into ``HARNESS_OPENAI_AGENTS_GATEWAY_BASE_URL``, so the listing must
    enumerate that gateway — falling back to the vendor default would
    list api.openai.com models the child never talks to.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec(
        "openai-agents",
        auth=ApiKeyAuth(api_key="sk-oai-inline", base_url="https://gw.example.com/v1"),
    )
    provider = resolve_model_provider(spec, "openai-agents")
    assert provider.kind == "key"
    assert provider.family == "openai"
    assert provider.base_url == "https://gw.example.com/v1"
    assert provider.api_key == "sk-oai-inline"


def test_resolve_provider_global_auth_consumed_by_claude_sdk_not_codex(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A global ``auth:`` api_key block routes claude-sdk but not codex.

    ``_build_claude_sdk_spawn_env`` falls through to
    ``_load_global_auth()`` (→ ``apiKeyHelper``); the codex builder
    never reads the global block. One config, two verdicts — collapsing
    them either way mis-advertises one of the workers.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "auth:\n  type: api_key\n  api_key: sk-global\n")
    claude = resolve_model_provider(_worker_spec("claude-native"), "claude-native")
    # claude-sdk consumes the global key via apiKeyHelper → vendor API.
    assert claude.kind == "key"
    assert claude.family == "anthropic"
    assert claude.api_key == "sk-global"
    codex = resolve_model_provider(_worker_spec("codex-native"), "codex-native")
    # The codex spawn path never reads the global auth: block.
    assert codex.kind == "none"


# ── Enumeration per provider kind ──────────────────────────


def _databricks_transport(
    requests_seen: list[httpx.Request],
) -> httpx.MockTransport:
    """Build a transport serving the realistic serving-endpoints page.

    :param requests_seen: Mutable list capturing each request for
        header/path assertions.
    :returns: The mock transport.
    """

    _UC_PAGE = {
        "model_services": [
            _uc_service("system.ai.claude-sonnet-4-6", ["anthropic/v1/messages"]),
            _uc_service(
                "system.ai.gpt-5-4", ["mlflow/v1/chat/completions", "openai/v1/responses"]
            ),
            _uc_service("system.ai.gpt-responses-only", ["openai/v1/responses"]),
            _uc_service("system.ai.gpt-5-6-sol", ["codex/v1/responses"]),
            _uc_service("system.ai.meta-llama-3-3-70b-instruct", ["mlflow/v1/chat/completions"]),
            _uc_service("system.ai.qwen3-embedding", ["mlflow/v1/embeddings"]),
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve the UC model-services listing and its legacy fallback."""
        requests_seen.append(request)
        if request.url.path == "/api/2.0/serving-endpoints":
            return httpx.Response(200, json=_SERVING_ENDPOINTS_PAGE)
        if request.url.path == "/api/2.1/unity-catalog/model-services":
            return httpx.Response(200, json=_UC_PAGE)
        return httpx.Response(404, json={"error": str(request.url)})

    return httpx.MockTransport(_handler)


def _stub_workspace_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the Databricks credential mint with real ``WorkspaceCreds``.

    :param monkeypatch: Pytest monkeypatch fixture.
    """
    monkeypatch.setattr(
        model_catalog,
        "resolve_databricks_workspace",
        lambda profile: WorkspaceCreds(host="https://workspace.example.com", token="dapi-test"),
    )


def test_databricks_listing_filters_to_llm_wire_surfaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The gateway listing keeps supported LLM wires and tags families.

    The embeddings endpoint must be excluded — including it would let an
    orchestrator dispatch a worker onto a non-chat endpoint.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    requests_seen: list[httpx.Request] = []

    listing = list_models_for_worker(
        _worker_spec("pi"), "pi", transport=_databricks_transport(requests_seen)
    )

    assert listing.source == "gateway"
    assert listing.verified is True
    # The profile's minted token authenticated the listing call.
    assert requests_seen[0].headers["authorization"] == "Bearer dapi-test"
    by_id = {m.id: m for m in listing.models}
    # Databricks workers use UC model-services ids; embeddings are excluded.
    assert set(by_id) == {
        "system.ai.claude-sonnet-4-6",
        "system.ai.gpt-5-4",
        "system.ai.gpt-responses-only",
        "system.ai.gpt-5-6-sol",
        "system.ai.meta-llama-3-3-70b-instruct",
    }
    assert by_id["system.ai.claude-sonnet-4-6"].family == "claude"
    assert by_id["system.ai.gpt-5-4"].family == "openai"
    assert by_id["system.ai.meta-llama-3-3-70b-instruct"].family == "other"
    assert by_id["system.ai.claude-sonnet-4-6"].metadata.wire_apis == frozenset(
        {ModelWireAPI.ANTHROPIC_MESSAGES}
    )
    assert by_id["system.ai.gpt-5-4"].metadata.wire_apis == frozenset(
        {ModelWireAPI.OPENAI_CHAT, ModelWireAPI.OPENAI_RESPONSES}
    )
    assert by_id["system.ai.gpt-responses-only"].metadata.wire_apis == frozenset(
        {ModelWireAPI.OPENAI_RESPONSES}
    )
    # The Codex Responses marker is the same wire; dropping it would hide
    # Codex-only services such as Sol from Smart Routing.
    assert by_id["system.ai.gpt-5-6-sol"].metadata.wire_apis == frozenset(
        {ModelWireAPI.OPENAI_RESPONSES}
    )


def test_pi_filter_drops_unsupported_models_case_insensitively(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pi's unsupported-model filter matches regardless of the id's casing.

    ``unsupported_in_pi`` takes the lowercased id; a listing spelling
    ``gpt-oss`` with any uppercase letters must still be excluded for pi.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    page = {
        "model_services": [
            _uc_service("system.ai.GPT-OSS-120b", ["mlflow/v1/chat/completions"]),
            _uc_service("system.ai.claude-sonnet-4-6", ["anthropic/v1/messages"]),
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve the UC model-services page."""
        return httpx.Response(200, json=page)

    listing = list_models_for_worker(
        _worker_spec("pi"), "pi", transport=httpx.MockTransport(_handler)
    )

    assert {m.id for m in listing.models} == {"system.ai.claude-sonnet-4-6"}


def test_custom_serving_endpoints_join_the_model_services_listing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A customer-created LLM endpoint stays listed beside the model services.

    Model services cover only ``system.ai`` foundation models, so the
    serving-endpoints listing still supplies custom endpoints; its foundation
    entries must not duplicate the model services.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    model_services = {
        "model_services": [_uc_service("system.ai.claude-sonnet-4-6", ["anthropic/v1/messages"])]
    }
    serving_endpoints = {
        "endpoints": [
            {"name": "databricks-claude-sonnet-4-6", "task": "llm/v1/chat"},
            {"name": "acme-claude-proxy", "task": "llm/v1/chat"},
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve both workspace listings."""
        if request.url.path == "/api/2.0/serving-endpoints":
            return httpx.Response(200, json=serving_endpoints)
        return httpx.Response(200, json=model_services)

    listing = list_models_for_worker(
        _worker_spec("claude-native"), "claude-native", transport=httpx.MockTransport(_handler)
    )

    assert [m.id for m in listing.models] == ["system.ai.claude-sonnet-4-6", "acme-claude-proxy"]


def test_databricks_listing_skips_explicitly_non_ready_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Endpoints whose state says not-ready are skipped; absent state stays.

    Listing a provisioning/failed endpoint would let an orchestrator
    dispatch a worker onto an endpoint that immediately errors. But the
    serving-endpoints API may omit ``state`` entirely, so dropping
    absent-state endpoints would hide every model on those workspaces —
    only an EXPLICIT non-READY value excludes.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    # Pi uses the UC model-services API — all listed services are available
    # (UC has no per-service ready/not-ready flag).
    page = {
        "model_services": [
            _uc_service("system.ai.claude-ready", ["mlflow/v1/chat/completions"]),
            _uc_service("system.ai.claude-stateless", ["mlflow/v1/chat/completions"]),
        ]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve the UC model-services page for pi."""
        return httpx.Response(200, json=page)

    listing = list_models_for_worker(
        _worker_spec("pi"), "pi", transport=httpx.MockTransport(_handler)
    )

    assert {m.id for m in listing.models} == {
        "system.ai.claude-ready",
        "system.ai.claude-stateless",
    }


@pytest.mark.parametrize(
    ("harness", "expected_ids"),
    [
        pytest.param("claude-native", {"system.ai.claude-sonnet-4-6"}, id="claude-family-only"),
        pytest.param(
            "codex-native",
            {"system.ai.gpt-5-4", "system.ai.gpt-responses-only", "system.ai.gpt-5-6-sol"},
            id="openai-family-only",
        ),
        # The executor-type spelling spec_harness() yields when a spec
        # declares no config harness must filter like its canonical
        # sibling — an unrecognized spelling silently disables the
        # filter and lists wrong-family models.
        pytest.param("claude_sdk", {"system.ai.claude-sonnet-4-6"}, id="claude-sdk-executor-type"),
        pytest.param("claude-sdk", {"system.ai.claude-sonnet-4-6"}, id="claude-sdk-spelling"),
        pytest.param(
            "codex",
            {"system.ai.gpt-5-4", "system.ai.gpt-responses-only", "system.ai.gpt-5-6-sol"},
            id="codex-spelling",
        ),
        # openai-agents / openai-agents-sdk / agents_sdk outcomes are
        # deliberately NOT pinned here: a later change relaxes that harness to
        # multi-model (any validated id), flipping the expected set.
        pytest.param(
            "pi",
            # Pi keeps every chat-capable UC model service.
            {
                "system.ai.claude-sonnet-4-6",
                "system.ai.gpt-5-4",
                "system.ai.gpt-responses-only",
                "system.ai.gpt-5-6-sol",
                "system.ai.meta-llama-3-3-70b-instruct",
            },
            id="pi-everything",
        ),
    ],
)
def test_family_filter_per_harness(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness: str,
    expected_ids: set[str],
) -> None:
    """Each worker's list is filtered to the family its harness can run.

    This reuses the family rule: an id that survives the filter is
    exactly an id the dispatch gate would accept for that worker.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    :param harness: The worker harness under test.
    :param expected_ids: The ids that must survive the filter.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    requests_seen: list[httpx.Request] = []

    listing = list_models_for_worker(
        _worker_spec(harness), harness, transport=_databricks_transport(requests_seen)
    )

    assert {m.id for m in listing.models} == expected_ids


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("databricks-claude-opus-4-8", "claude"),
        ("claude-sonnet-5", "claude"),
        ("databricks-gpt-5-5", "openai"),
        ("gpt-5.1-codex", "openai"),
        # GLM / Kimi are codex-runnable, so they carry the codex-compatible
        # token — a candidate filter keyed on it must not strip them.
        ("glm-5-2", "openai"),
        ("databricks-glm-5-2", "openai"),
        ("system.ai.glm-5-2", "openai"),
        ("kimi-k2", "openai"),
        ("databricks-kimi-k2-6", "openai"),
        ("system.ai.kimi-k2-instruct", "openai"),
        ("kimi-for-coding", "openai"),
        ("databricks-meta-llama-3.3-70b-instruct", "other"),
        ("gemini-3.5-flash", "other"),
        # Segment matching, not substring: an unrelated endpoint name that
        # happens to contain the letters is not the GLM family.
        ("glmqlfit-eval", "other"),
    ],
)
def test_model_family_token_tags_codex_compatible_families(model_id: str, expected: str) -> None:
    """The family token names the harness family that can serve the id.

    :param model_id: Model id under test.
    :param expected: The family token it must carry.
    """
    assert model_family_token(model_id) == expected


def test_codex_worker_listing_keeps_glm_and_kimi_endpoints(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A codex worker's list keeps the GLM/Kimi endpoints it can serve.

    The workspace serves these over the same Responses wire codex speaks,
    so filtering them out would hide runnable models from the router while
    the dispatch gate would have accepted them.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    page = {
        "model_services": [
            _uc_service(name, ["openai/v1/responses"])
            for name in (
                "system.ai.gpt-5-5",
                "system.ai.glm-5-2",
                "system.ai.kimi-k2-6",
                "system.ai.claude-sonnet-4-6",
                "system.ai.meta-llama-3-3-70b-instruct",
            )
        ]
        # A service advertising only the Codex Responses marker is servable too.
        + [_uc_service("system.ai.gpt-5-6-sol", ["codex/v1/responses"])]
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve the Unity Catalog model-services page for the codex worker."""
        return httpx.Response(200, json=page)

    listing = list_models_for_worker(
        _worker_spec("codex-native"), "codex-native", transport=httpx.MockTransport(_handler)
    )

    assert {m.id for m in listing.models} == {
        "system.ai.gpt-5-5",
        "system.ai.gpt-5-6-sol",
        "system.ai.glm-5-2",
        "system.ai.kimi-k2-6",
    }


def test_openai_compatible_listing_maps_ids_and_context_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An OpenRouter-style ``/v1/models`` page maps ids + context windows.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test")
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  openrouter:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://openrouter.ai/api/v1\n"
        "      api_key: $OPENROUTER_API_KEY\n"
        "      wire_api: chat\n",
    )
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve a realistic OpenRouter models page."""
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "openai/gpt-5.4",
                        "name": "OpenAI: GPT-5.4",
                        "context_length": 400000,
                        "pricing": {"prompt": "0.000002", "completion": "0.00001"},
                    },
                    {
                        "id": "moonshotai/kimi-k2.6",
                        "name": "Kimi K2.6",
                        "context_length": 262144,
                        "pricing": {"prompt": "0.0000005", "completion": "0.000002"},
                    },
                ]
            },
        )

    listing = list_models_for_worker(
        _worker_spec("codex-native"), "codex-native", transport=httpx.MockTransport(_handler)
    )

    # The base URL already ends in /v1, so the listing URL appends /models.
    assert str(requests_seen[0].url) == "https://openrouter.ai/api/v1/models"
    assert requests_seen[0].headers["authorization"] == "Bearer sk-or-test"
    assert listing.source == "openai-compatible"
    assert listing.verified is True
    # codex-native keeps the codex-compatible ids (GPT plus the Kimi family
    # it serves over the same wire); the provider-reported context window
    # rides along.
    assert [(m.id, m.context_window) for m in listing.models] == [
        ("openai/gpt-5.4", 400000),
        ("moonshotai/kimi-k2.6", 262144),
    ]


def test_anthropic_api_listing_uses_api_key_headers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real Anthropic key enumerates via ``/v1/models`` with vendor headers.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  anthropic:\n"
        "    kind: key\n"
        "    default: true\n"
        "    anthropic:\n"
        "      base_url: https://api.anthropic.com\n"
        "      api_key: $ANTHROPIC_API_KEY\n",
    )
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve a realistic Anthropic models page."""
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "type": "model",
                        "id": "claude-opus-4-8",
                        "display_name": "Claude Opus 4.8",
                        "max_input_tokens": 1_000_000,
                        "capabilities": {
                            "thinking": {
                                "supported": True,
                                "types": {
                                    "enabled": {"supported": False},
                                    "adaptive": {"supported": True},
                                },
                            },
                            "effort": {
                                "supported": True,
                                "low": {"supported": True},
                                "medium": {"supported": True},
                                "high": {"supported": True},
                                "xhigh": {"supported": True},
                                "max": {"supported": True},
                            },
                        },
                    },
                    {
                        "type": "model",
                        "id": "claude-sonnet-4-6",
                        "display_name": "Claude Sonnet 4.6",
                    },
                ],
                "has_more": False,
            },
        )

    listing = list_models_for_worker(
        _worker_spec("claude-native"), "claude-native", transport=httpx.MockTransport(_handler)
    )

    assert str(requests_seen[0].url) == "https://api.anthropic.com/v1/models"
    # The Anthropic API authenticates via x-api-key + anthropic-version,
    # NOT a bearer header — a Bearer here means the wrong fetcher ran.
    assert requests_seen[0].headers["x-api-key"] == "sk-ant-test"
    assert requests_seen[0].headers["anthropic-version"] == "2023-06-01"
    assert listing.source == "anthropic-api"
    assert [m.id for m in listing.models] == ["claude-opus-4-8", "claude-sonnet-4-6"]
    opus = listing.models[0]
    assert opus.context_window == 1_000_000
    assert opus.metadata.supports(ModelCapability.REASONING) is True
    assert opus.metadata.reasoning is not None
    assert opus.metadata.reasoning.modes == frozenset({ModelReasoningMode.ADAPTIVE})


def test_subscription_listing_is_static_and_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A subscription CLI yields an empty static listing, ``verified=False``.

    The curated stand-in lists are gone: the live harness probes are the
    source of truth, so this path honestly reports nothing rather than a
    plausible-but-stale catalog.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: true\n",
    )
    listing = list_models_for_worker(_worker_spec("claude-native"), "claude-native")
    assert listing.source == "static"
    assert listing.verified is False
    assert listing.models == ()
    assert "probing the harness" in listing.note
    payload = model_catalog._listing_payload(listing)
    assert "static_fallback" not in payload


@pytest.mark.parametrize("cache_state", ["fresh", "stale", "empty", "missing"])
@pytest.mark.parametrize("explicit", [False, True], ids=["default-provider", "spec-provider"])
def test_codex_cli_config_uses_native_catalog(
    cache_state: str, explicit: bool, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Discovery uses the selected worker's cached wire IDs, not another provider's."""
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  ambient:\n    kind: cli-config\n    cli: codex\n"
        f"    model_provider: Ambient\n    default: {str(explicit).lower()}\n"
        "  codex-gateway:\n    kind: cli-config\n    cli: codex\n"
        f"    model_provider: Databricks\n    default: {str(not explicit).lower()}\n",
    )
    source = tmp_path / "codex-source"
    source.mkdir()
    (source / "config.toml").write_text('model_provider = "Ambient"\n')
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    monkeypatch.setattr(app_server, "_find_codex_cli", lambda: "/test-bin/codex")
    monkeypatch.setattr(model_catalog_store, "_data_dir", lambda: tmp_path / "data")
    spec = _worker_spec(
        "codex-native", **({"auth": ProviderAuth(name="codex-gateway")} if explicit else {})
    )
    launch = app_server.resolve_native_codex_launch(model=None, spec=spec)
    fingerprint = app_server.codex_catalog_fingerprint(launch)
    model_id = "system.ai.gpt-5-6-sol"
    if explicit:
        ambient = app_server.resolve_native_codex_launch(model=None)
        model_catalog_store.write_catalog(
            "codex-native",
            app_server.codex_catalog_fingerprint(ambient),
            [{"id": "system.ai.gpt-other-provider", "isDefault": True}],
        )
    if cache_state != "missing":
        rows = (
            []
            if cache_state == "empty"
            else [
                {"id": "gpt-5.6-sol", "model": model_id, "isDefault": True},
                {"id": model_id, "model": model_id},
                {"id": "gpt-5.6-terra"},
            ]
        )
        model_catalog_store.write_catalog("codex-native", fingerprint, rows)
        if cache_state == "stale":
            old = time.time() - model_catalog_store.CATALOG_STALE_AFTER_S - 60
            os.utime(model_catalog_store.catalog_path("codex-native", fingerprint), (old, old))

    row = catalog_for_spec(spec)["self"]

    assert row["source"] == ("static" if cache_state == "missing" else "cli")
    assert row["verified"] is (cache_state in {"fresh", "empty"})
    assert row["models"] == (
        []
        if cache_state in {"empty", "missing"}
        else [
            {"id": model_id, "family": "openai"},
            {"id": "gpt-5.6-terra", "family": "openai"},
        ]
    )
    if cache_state == "stale":
        assert "refresh" in str(row["note"])
    assert "no usable model provider" not in str(row["note"])


def test_cli_config_listing_is_static_and_unverified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cli-config provider yields an empty static listing, not a dead row.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  codex-gateway:\n    kind: cli-config\n    cli: codex\n"
        "    model_provider: Databricks\n    default: true\n",
    )
    listing = list_models_for_worker(_worker_spec("codex-native"), "codex-native")
    assert listing.source == "static"
    assert listing.verified is False
    assert listing.models == ()
    # The note must keep this a working worker, not a credentials preflight
    # failure — the CLI enumerates and authenticates from its own config.
    assert "the CLI's own config" in listing.note
    assert "cannot run here" not in listing.note


_CLI_LOGIN_CLAUDE_IDS = ["claude-sonnet-5-5", "claude-opus-5-5"]
_CLI_LOGIN_CODEX_IDS = ["gpt-6.1-sol", "gpt-6-astra"]
_CODEX_SUBSCRIPTION_CONFIG = (
    "providers:\n  codex:\n    kind: subscription\n    cli: codex\n    default: openai\n"
)
_CLI_SUBSCRIPTION_CONFIG = (
    "providers:\n  claude:\n    kind: subscription\n    cli: claude\n    default: anthropic\n"
    + _CODEX_SUBSCRIPTION_CONFIG.removeprefix("providers:\n")
)
_OPENAI_PIN = 'model_provider="openai"'


def _isolate_native_probe_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point native launch fingerprints and the probe store at hermetic inputs.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("OMNIGENT_INFERENCE_CONFIG", raising=False)
    for name in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "OMNIGENT_CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_AUTH_TOKEN",
        "OMNIGENT_ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "HARNESS_CODEX_MODEL_PROVIDER",
        "HARNESS_CODEX_GATEWAY",
        "HARNESS_CODEX_GATEWAY_BASE_URL",
        "HARNESS_CODEX_GATEWAY_HOST",
        "HARNESS_CODEX_DATABRICKS_PROFILE",
        "HARNESS_CODEX_GATEWAY_AUTH_COMMAND",
        "HARNESS_CODEX_SIGNER_PROVIDER",
        "OMNIGENT_CLAUDE_PATH",
        "OMNIGENT_CLAUDE_LAUNCHER",
        "OMNIGENT_CODEX_PATH",
        "HARNESS_CODEX_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    cli_bin = _fake_cli_dir(tmp_path / "bin", "probed")
    monkeypatch.setenv("PATH", f"{cli_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    (tmp_path / "claude-config").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(tmp_path / "missing-databrickscfg"))
    monkeypatch.setattr("omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    monkeypatch.setattr("omnigent.onboarding.ambient.codex_config_detection", lambda: None)
    source = tmp_path / "codex-source"
    source.mkdir()
    monkeypatch.setattr(app_server, "_codex_home_config_source_from_env", lambda: source)
    monkeypatch.setattr(app_server, "_find_codex_cli", lambda: str(cli_bin / "codex"))
    monkeypatch.setattr(app_server, "_codex_login_usable", lambda: True)
    monkeypatch.setattr(model_catalog_store, "_data_dir", lambda: tmp_path / "data")


def _fake_cli_dir(path: Path, build: str) -> Path:
    """Write executable ``claude`` and ``codex`` stand-ins whose identity is *build*.

    :param path: Directory to create, e.g. ``tmp_path / "bin"``.
    :param build: Text that makes these binaries distinct from another set.
    :returns: *path*.
    """
    path.mkdir(parents=True)
    for name in ("claude", "codex"):
        binary = path / name
        binary.write_text(f"#!/bin/sh\n# {name} {build}\n")
        binary.chmod(0o755)
    return path


def _codex_fingerprint(*overrides: str) -> str:
    """Fingerprint a native Codex launch shape with *overrides*.

    :param overrides: ``-c`` config overrides, e.g. ``'model_provider="openai"'``.
    :returns: The catalog fingerprint.
    """
    from omnigent.harnesses.codex_native import app_server

    launch = app_server.NativeCodexLaunch(
        config_overrides=list(overrides), model=None, profile=None
    )
    return app_server.codex_catalog_fingerprint(launch)


def _seed_cli_login_catalogs(*, codex_pinned: bool) -> None:
    """Write Claude and Codex CLI-login probe catalogs, plus a decoy Codex catalog.

    :param codex_pinned: Whether the Codex launch pins the built-in provider.
    """
    from omnigent.harnesses.claude_native.main import (
        claude_catalog_fingerprint,
        resolve_native_claude_config,
    )
    from omnigent.models import model_catalog_store

    claude_config = resolve_native_claude_config(spec=None, refresh_models=False)
    catalogs = {
        ("claude-native", claude_catalog_fingerprint(claude_config)): [
            {"id": "sonnet", "model": "claude-sonnet-5-5", "isDefault": True},
            {"id": "opus", "model": "claude-opus-5-5"},
        ],
        ("codex-native", _codex_fingerprint(*([_OPENAI_PIN] if codex_pinned else []))): [
            {"id": "gpt-6.1-sol", "isDefault": True},
            {"id": "gpt-6-astra"},
        ],
        # The other launch shape's catalog: a read under the wrong pin lists it.
        ("codex-native", _codex_fingerprint(*([] if codex_pinned else [_OPENAI_PIN]))): [
            {"id": "gpt-decoy"},
        ],
    }
    for (harness, fingerprint), rows in catalogs.items():
        model_catalog_store.write_catalog(harness, fingerprint, rows)


def _cli_login_parent() -> AgentSpec:
    """Build a polly-shaped claude-sdk brain with SDK and native workers.

    :returns: The parent :class:`AgentSpec`.
    """
    return AgentSpec(
        spec_version=1,
        name="orchestrator",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=[
            AgentSpec(
                spec_version=1,
                name="claude_code",
                executor=ExecutorSpec(type="omnigent", config={"harness": "claude-native"}),
            ),
            AgentSpec(
                spec_version=1,
                name="codex",
                executor=ExecutorSpec(type="omnigent", config={"harness": "codex"}),
            ),
            AgentSpec(
                spec_version=1,
                name="codex_native",
                executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
            ),
        ],
    )


@pytest.mark.parametrize(
    ("provider_config", "provider_kind", "codex_pinned"),
    [
        pytest.param(_CLI_SUBSCRIPTION_CONFIG, "subscription", True, id="configured-subscription"),
        pytest.param("{}", "none", False, id="env-only-login"),
        pytest.param(
            "dismissed_detections:\n  - codex-custom\n",
            "none",
            True,
            id="dismissed-config-provider",
        ),
    ],
)
def test_cli_login_rows_replay_native_probe_catalogs(
    provider_config: str,
    provider_kind: str,
    codex_pinned: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Subscription and unconfigured CLI-login workers list the probed models.

    A subscription, or a dismissed config.toml provider, pins the built-in Codex
    provider, so the Codex row reads the pinned catalog and never the decoy.
    """
    from omnigent.harnesses.claude_native import main as claude_native
    from omnigent.harnesses.codex_native import app_server
    from omnigent.runtime.workflow import _build_codex_spawn_env

    _isolate_config(monkeypatch, tmp_path, provider_config)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    subscribed = provider_kind == "subscription"
    if not subscribed:
        # A brokered sandbox: the Claude login arrives as a token env credential.
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    if "dismissed_detections" in provider_config:
        detection = DetectedProvider(
            name="codex-custom", kind="cli-config", family="openai", source="config.toml"
        )
        monkeypatch.setattr(
            "omnigent.onboarding.ambient.codex_config_detection", lambda: detection
        )
    spawn_pin = _build_codex_spawn_env(_worker_spec("codex")).get("HARNESS_CODEX_MODEL_PROVIDER")
    assert spawn_pin == ("openai" if codex_pinned else None)
    _seed_cli_login_catalogs(codex_pinned=codex_pinned)
    if subscribed:
        from omnigent.models import model_catalog_store

        model_catalog_store.write_catalog(
            "claude-native",
            claude_native.claude_catalog_fingerprint(None),
            [{"id": "claude-opus-api-key-only"}],
        )

    def _no_launch_resolution(**_kwargs: object) -> None:
        raise AssertionError("listing must not resolve (or discover) native launches")

    monkeypatch.setattr(claude_native, "resolve_native_claude_config", _no_launch_resolution)
    monkeypatch.setattr(app_server, "resolve_native_codex_launch", _no_launch_resolution)

    catalog = catalog_for_spec(_cli_login_parent())

    expected = {"self": _CLI_LOGIN_CLAUDE_IDS, "codex": _CLI_LOGIN_CODEX_IDS}
    for name, model_ids in expected.items():
        row = catalog[name]
        assert row["source"] == "cli"
        assert row["verified"] is True
        assert [model["id"] for model in row["models"]] == model_ids
        assert "cannot run here" not in str(row["note"])
    # Native launches add routes (brokers, adopted config providers) this readout cannot see.
    for name in ("claude_code", "codex_native"):
        assert catalog[name]["source"] == ("static" if subscribed else "none")
        assert catalog[name]["models"] == []
    # The listing reads the catalog; provider resolution (and dispatch) is unchanged.
    for harness in ("claude-sdk", "codex"):
        assert resolve_model_provider(_worker_spec(harness), harness).kind == provider_kind


def test_cli_login_store_miss_keeps_existing_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without a cached probe, unconfigured workers stay unrunnable and logins stay empty."""
    _isolate_config(monkeypatch, tmp_path, "{}")
    _isolate_native_probe_store(monkeypatch, tmp_path)

    # A token login gets the unconfigured Claude row as far as the store read.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    unconfigured = catalog_for_spec(_cli_login_parent())
    for name in ("self", "claude_code", "codex"):
        assert unconfigured[name]["source"] == "none"
        assert unconfigured[name]["models"] == []
        assert "no model provider configured" in str(unconfigured[name]["note"])

    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    _isolate_config(monkeypatch, tmp_path, _CLI_SUBSCRIPTION_CONFIG)
    subscribed = catalog_for_spec(_cli_login_parent())
    for name in ("self", "claude_code", "codex"):
        assert (subscribed[name]["source"], subscribed[name]["models"]) == ("static", [])
        assert "probing the harness" in str(subscribed[name]["note"])


@pytest.mark.parametrize("harness", ["openai-agents-sdk", "antigravity"])
def test_codex_login_catalog_is_not_replayed_for_other_harnesses(
    harness: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only workers that launch the Codex CLI may list its login's models."""
    _isolate_config(monkeypatch, tmp_path, _CODEX_SUBSCRIPTION_CONFIG)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    _seed_cli_login_catalogs(codex_pinned=True)

    row = catalog_for_spec(_worker_spec(harness))["self"]

    assert row["source"] != "cli"
    assert row["models"] == []


_GATEWAY_PROVIDER_CONFIG = (
    "  gw:\n    kind: gateway\n    openai:\n"
    "      base_url: https://gw.example/v1\n"
    "      api_key_ref: env:OMNIGENT_TEST_GW_KEY\n"
    "      wire_api: responses\n"
    "      models:\n        default: gpt-gw\n"
)


_ENV_KEY_CODEX_TOML = (
    'model_provider = "custom"\n\n[model_providers.custom]\n'
    'base_url = "https://custom.example/v1"\nenv_key = "CUSTOM_CODEX_TOKEN"\n'
)


@pytest.mark.parametrize(
    ("provider_config", "config_toml", "passthrough", "listed"),
    [
        pytest.param(_CODEX_SUBSCRIPTION_CONFIG, None, False, False, id="logged-out-sub"),
        pytest.param("{}", None, False, False, id="logged-out-env-only"),
        pytest.param("{}", 'model_provider = "ollama"\n', False, True, id="self-auth-toml"),
        pytest.param("{}", _ENV_KEY_CODEX_TOML, False, False, id="env-key-filtered"),
        pytest.param("{}", _ENV_KEY_CODEX_TOML, True, True, id="env-key-passed-through"),
    ],
)
def test_codex_login_catalog_requires_a_usable_child_launch(
    provider_config: str,
    config_toml: str | None,
    passthrough: bool,
    listed: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Codex lists models while logged out, so only an authenticated child lists them.

    Auth is judged in the child env: a host-only env_key credential is stripped
    unless passed through.
    """
    from omnigent.harnesses.codex_native import app_server
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.models import model_catalog_store

    _isolate_config(monkeypatch, tmp_path, provider_config)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    monkeypatch.setattr(app_server, "_codex_login_usable", lambda: False)
    monkeypatch.setenv("CUSTOM_CODEX_TOKEN", "token")
    if config_toml is None:
        _seed_cli_login_catalogs(codex_pinned=provider_config != "{}")
    else:
        (tmp_path / "codex-source" / "config.toml").write_text(config_toml)
        # Seed where the native probe writes for this config.toml launch.
        launch = app_server.resolve_native_codex_launch(model=None)
        model_catalog_store.write_catalog(
            "codex-native",
            app_server.codex_catalog_fingerprint(launch),
            [{"id": model_id} for model_id in _CLI_LOGIN_CODEX_IDS],
        )
    spec = AgentSpec(
        spec_version=1,
        name="worker",
        executor=ExecutorSpec(type="omnigent", config={"harness": "codex"}),
        os_env=OSEnvSpec(
            sandbox=OSEnvSandboxSpec(
                type="none", env_passthrough=["CUSTOM_CODEX_TOKEN"] if passthrough else []
            )
        ),
    )

    row = catalog_for_spec(spec)["self"]

    assert [model["id"] for model in row["models"]] == (_CLI_LOGIN_CODEX_IDS if listed else [])


@pytest.mark.parametrize(
    ("provider_config", "inherited", "listed"),
    [
        pytest.param(
            _CODEX_SUBSCRIPTION_CONFIG,
            {"HARNESS_CODEX_MODEL_PROVIDER": "custom"},
            True,
            id="subscription-replaces-inherited-provider",
        ),
        pytest.param(
            "{}", {"HARNESS_CODEX_MODEL_PROVIDER": "custom"}, False, id="inherited-provider"
        ),
        pytest.param("{}", {"HARNESS_CODEX_GATEWAY": "0"}, True, id="gateway-off"),
        pytest.param("{}", {"HARNESS_CODEX_GATEWAY": "1"}, False, id="gateway-on"),
        # Gateway settings apply only in gateway mode, so alone they leave the route alone.
        pytest.param(
            "{}",
            {"HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "print-token"},
            True,
            id="auth-command-off",
        ),
        pytest.param(
            _CODEX_SUBSCRIPTION_CONFIG,
            {"HARNESS_CODEX_GATEWAY_AUTH_COMMAND": "print-token"},
            True,
            id="subscription-auth-command-off",
        ),
        pytest.param("{}", {"HARNESS_CODEX_SIGNER_PROVIDER": "ucode"}, False, id="signer"),
    ],
)
def test_codex_login_catalog_follows_the_child_launch_env(
    provider_config: str,
    inherited: dict[str, str],
    listed: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The child's spawn env over the runner env decides its route, as the codex wrap reads it."""
    _isolate_config(monkeypatch, tmp_path, provider_config)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    _seed_cli_login_catalogs(codex_pinned=provider_config != "{}")

    row = catalog_for_spec(_worker_spec("codex"))["self"]

    assert [model["id"] for model in row["models"]] == (_CLI_LOGIN_CODEX_IDS if listed else [])


@pytest.mark.parametrize(
    ("harness", "harness_config", "env", "listed"),
    [
        pytest.param("claude-sdk", {}, {}, True, id="claude-same-cli"),
        pytest.param(
            "claude-sdk",
            {"claude-native": {"args": ["--settings", "gw.json"]}},
            {},
            False,
            id="claude-probe-args",
        ),
        pytest.param(
            "claude-sdk",
            {"claude-native": {"command": "OTHER/claude"}},
            {},
            False,
            id="claude-probe-command",
        ),
        pytest.param(
            "claude-sdk", {}, {"OMNIGENT_CLAUDE_LAUNCHER": "wrapper"}, False, id="claude-launcher"
        ),
        pytest.param(
            "codex", {"codex": {"command": "OTHER/codex"}}, {}, False, id="codex-sdk-command"
        ),
        pytest.param(
            "codex",
            {"codex-native": {"command": "OTHER/codex"}},
            {},
            True,
            id="codex-native-command",
        ),
        pytest.param(
            "codex", {}, {"HARNESS_CODEX_PATH": "OTHER/codex"}, False, id="codex-legacy-path"
        ),
    ],
)
def test_sdk_workers_read_only_the_catalog_of_the_cli_they_launch(
    harness: str,
    harness_config: dict[str, dict[str, object]],
    env: dict[str, str],
    listed: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The host probes one CLI; a child that launches another must not list its catalog."""
    other = _fake_cli_dir(tmp_path / "other-bin", "unprobed")
    config = json.dumps(harness_config).replace("OTHER", str(other))
    _isolate_config(monkeypatch, tmp_path, f"{_CLI_SUBSCRIPTION_CONFIG}harness: {config}\n")
    _isolate_native_probe_store(monkeypatch, tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value.replace("OTHER", str(other)))
    _seed_cli_login_catalogs(codex_pinned=True)

    row = catalog_for_spec(_worker_spec(harness))["self"]

    expected = _CLI_LOGIN_CLAUDE_IDS if harness == "claude-sdk" else _CLI_LOGIN_CODEX_IDS
    assert [model["id"] for model in row["models"]] == (expected if listed else [])


_CODEX_GATEWAY_CONFIG = (
    "providers:\n  gateway:\n    kind: cli-config\n    cli: codex\n"
    "    model_provider: Gateway\n    default: true\n"
)


@pytest.mark.parametrize("cached", [True, False], ids=["cached", "unprobed"])
@pytest.mark.parametrize("wrapped", [False, True], ids=["direct", "wrapped"])
@pytest.mark.parametrize(
    ("harness", "provider_config", "pin"),
    [
        pytest.param("codex", _CODEX_SUBSCRIPTION_CONFIG, _OPENAI_PIN, id="sdk-login"),
        pytest.param(
            "codex", _CODEX_GATEWAY_CONFIG, 'model_provider="Gateway"', id="sdk-cli-config"
        ),
        pytest.param(
            "codex-native",
            _CODEX_GATEWAY_CONFIG,
            'model_provider="Gateway"',
            id="native-cli-config",
        ),
        pytest.param(
            "native-codex",
            _CODEX_GATEWAY_CONFIG,
            'model_provider="Gateway"',
            id="native-alias-cli-config",
        ),
    ],
)
def test_wrapped_codex_catalog_is_verified_only_for_native_workers(
    harness: str,
    provider_config: str,
    pin: str,
    wrapped: bool,
    cached: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    _no_configured_codex_app_server_command: Callable[[], tuple[str, ...]],
) -> None:
    """The host probes Codex through its wrapper, which only native sessions start.

    Other workers launch Codex directly, so they keep the ids unverified; an
    unprobed catalog keeps its own note.
    """
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    # The wrapper comes from the user config, as on a real host.
    monkeypatch.setattr(
        app_server, "_configured_app_server_command", _no_configured_codex_app_server_command
    )
    wrapper = _CODEX_WRAPPER_CONFIG if wrapped else ""
    _isolate_config(monkeypatch, tmp_path, provider_config + wrapper)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    if cached:
        model_catalog_store.write_catalog(
            "codex-native",
            _codex_fingerprint(pin),
            [{"id": "gpt-6.1-sol", "isDefault": True}, {"id": "gpt-6-astra"}],
        )

    row = catalog_for_spec(_worker_spec(harness))["self"]

    verified = cached and (not wrapped or harness in {"codex-native", "native-codex"})
    assert [model["id"] for model in row["models"]] == (_CLI_LOGIN_CODEX_IDS if cached else [])
    assert row["verified"] is verified
    assert ("app-server command" in str(row["note"])) is (cached and not verified)


def test_unconfigured_claude_sdk_without_a_token_login_lists_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A stored login would resolve as a subscription, so none here means no login.

    The token check comes first, so the listing never pays for launch resolution.
    """
    from omnigent.runtime import workflow

    _isolate_config(monkeypatch, tmp_path, "{}")
    _isolate_native_probe_store(monkeypatch, tmp_path)
    _seed_cli_login_catalogs(codex_pinned=False)
    launch_resolutions: list[object] = []
    resolve = workflow._resolve_provider_for_build

    def _counting_resolve(*args: object, **kwargs: object) -> object:
        if kwargs.get("for_launch"):
            launch_resolutions.append(args)
        return resolve(*args, **kwargs)

    monkeypatch.setattr(workflow, "_resolve_provider_for_build", _counting_resolve)

    row = catalog_for_spec(_worker_spec("claude-sdk"))["self"]

    assert (row["source"], row["models"]) == ("none", [])
    assert launch_resolutions == []


@pytest.mark.parametrize(
    ("settings", "managed", "env"),
    [
        ({"env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}}, {}, {}),
        ({"apiKeyHelper": "echo test-token"}, {}, {}),
        ({"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}, {}, {}),
        ({}, {"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}, {}),
        ({}, {}, {"CLAUDE_CODE_USE_VERTEX": "1"}),
        ({}, {}, {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"}),
        (
            {},
            {
                "env": {"ANTHROPIC_BASE_URL": "https://gateway.example/anthropic"},
                "apiKeyHelper": "echo test-token",
            },
            {},
        ),
    ],
    ids=[
        "user-gateway",
        "api-key-helper",
        "user-bedrock",
        "managed-bedrock",
        "env-vertex",
        "env-gateway",
        "managed-gateway",
    ],
)
def test_claude_transport_overrides_skip_login_catalog(
    settings: dict[str, object],
    managed: dict[str, object],
    env: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A catalog probed under a transport override is never replayed for the login.

    The override's model ids are not the login's, and the catalog key records the
    override, so removing it later misses instead of replaying that catalog.
    """
    _isolate_config(monkeypatch, tmp_path, _CLI_SUBSCRIPTION_CONFIG)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    user_settings = tmp_path / "claude-config" / "settings.json"
    managed_settings = tmp_path / "managed-settings.json"
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    user_settings.write_text(json.dumps(settings))
    managed_settings.write_text(json.dumps(managed))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    _seed_cli_login_catalogs(codex_pinned=True)

    assert resolve_model_provider(_worker_spec("claude-sdk"), "claude-sdk").kind == "subscription"
    assert catalog_for_spec(_worker_spec("claude-sdk"))["self"]["models"] == []

    user_settings.write_text("{}")
    managed_settings.write_text("{}")
    for name in env:
        monkeypatch.delenv(name)

    assert catalog_for_spec(_worker_spec("claude-sdk"))["self"]["models"] == []
    _seed_cli_login_catalogs(codex_pinned=True)
    assert catalog_for_spec(_worker_spec("claude-sdk"))["self"]["models"]


def test_managed_api_key_helper_alone_keeps_the_login_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A managed helper with no base URL targets Anthropic for the probe and the child alike."""
    _isolate_config(monkeypatch, tmp_path, _CLI_SUBSCRIPTION_CONFIG)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    managed_settings = tmp_path / "managed-settings.json"
    managed_settings.write_text(json.dumps({"apiKeyHelper": "echo test-token"}))
    monkeypatch.setattr(
        "omnigent.onboarding.ambient.CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_settings,)
    )
    _seed_cli_login_catalogs(codex_pinned=True)

    row = catalog_for_spec(_worker_spec("claude-sdk"))["self"]

    assert [model["id"] for model in row["models"]] == _CLI_LOGIN_CLAUDE_IDS


def test_native_only_binding_does_not_feed_the_sdk_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A gateway bound only to native Codex never supplies the SDK worker's catalog."""
    from omnigent.harnesses.codex_native import app_server
    from omnigent.models import model_catalog_store

    monkeypatch.setenv("OMNIGENT_TEST_GW_KEY", "sk-test")
    _isolate_config(
        monkeypatch,
        tmp_path,
        _CODEX_SUBSCRIPTION_CONFIG
        + _GATEWAY_PROVIDER_CONFIG
        + "inference:\n  harnesses:\n    codex-native:\n      provider: gw\n",
    )
    _isolate_native_probe_store(monkeypatch, tmp_path)
    bound = app_server.resolve_native_codex_launch(model=None, spec=_worker_spec("codex-native"))
    model_catalog_store.write_catalog(
        "codex-native", app_server.codex_catalog_fingerprint(bound), [{"id": "gpt-wrong-route"}]
    )
    _seed_cli_login_catalogs(codex_pinned=True)

    sdk = _worker_spec("codex")
    assert resolve_model_provider(sdk, "codex").kind == "subscription"
    row = catalog_for_spec(sdk)["self"]
    assert [model["id"] for model in row["models"]] == _CLI_LOGIN_CODEX_IDS


def test_unconfigured_rows_require_a_cli_login_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A "none" readout that launches another provider, or fails, keeps its row.

    The listing stops before building that provider's launch env, which can
    adjust the spec's sandbox and resolve a live model.
    """
    from omnigent.runtime import workflow

    monkeypatch.setenv("OMNIGENT_TEST_GW_KEY", "sk-test")
    # A configured but non-default provider is picked only at launch.
    _isolate_config(monkeypatch, tmp_path, "providers:\n" + _GATEWAY_PROVIDER_CONFIG)
    _isolate_native_probe_store(monkeypatch, tmp_path)
    _seed_cli_login_catalogs(codex_pinned=False)
    launch_envs: list[object] = []
    monkeypatch.setattr(
        workflow,
        "_apply_codex_provider_env",
        lambda env, spec, provider: launch_envs.append(provider),
    )
    codex = _worker_spec("codex")
    assert resolve_model_provider(codex, "codex").kind == "none"
    assert catalog_for_spec(codex)["self"]["models"] == []
    assert launch_envs == []

    _isolate_config(monkeypatch, tmp_path, "{}")
    missing = _worker_spec("codex", auth=ProviderAuth(name="missing"))
    row = catalog_for_spec(missing)["self"]
    assert (row["source"], row["models"]) == ("none", [])
    assert "provider resolution failed" in str(row["note"])


@pytest.mark.parametrize("table_key", sorted(_SMART_ROUTING_FALLBACKS))
def test_static_model_fallbacks_document_ownership(table_key: str) -> None:
    """Every remaining static model table explains who owns it and why.

    The picker fallbacks are gone (live probes replaced them); Smart
    Routing's operational tables are what's left, and each must carry its
    auditable ownership record.
    """
    fallback = _SMART_ROUTING_FALLBACKS[table_key]

    assert fallback.model_ids
    assert fallback.owner
    assert fallback.provenance
    assert fallback.discovery_gap


def test_cursor_listing_uses_live_cli_base_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A cursor worker lists base models discovered from cursor-agent.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    from omnigent.harnesses.cursor_native import main as cursor_native

    _isolate_config(monkeypatch, tmp_path, "")
    monkeypatch.setattr(
        cursor_native,
        "list_cursor_cli_model_options",
        lambda: [
            {
                "id": "provider-latest",
                "displayName": "Provider Latest",
                "isDefault": True,
                "isCurrent": False,
            }
        ],
    )
    listing = list_models_for_worker(_worker_spec("cursor-native"), "cursor-native")
    assert listing.source == "cli"
    assert listing.verified is True
    assert [m.id for m in listing.models] == ["provider-latest"]
    assert "live models advertised" in listing.note


def test_cursor_listing_failure_is_empty_and_retryable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A transient Cursor CLI failure does not cache an empty catalog."""
    from omnigent.harnesses.cursor_native import main as cursor_native

    _isolate_config(monkeypatch, tmp_path, "")
    calls = 0

    def fail() -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        raise OSError("cursor unavailable")

    monkeypatch.setattr(cursor_native, "list_cursor_cli_model_options", fail)

    first = list_models_for_worker(_worker_spec("cursor-native"), "cursor-native")
    second = list_models_for_worker(_worker_spec("cursor-native"), "cursor-native")

    assert first.models == second.models == ()
    assert calls == 2


def test_cursor_listing_failure_degrades_to_usable_static_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed cursor listing probe must not report the dead-worker shape.

    cursor-agent brings its own stored login, so a listing-probe failure
    (CLI missing from the probe env, not logged in for listing, transient
    error) says nothing about dispatchability. The row must degrade to the
    ``source="static"`` shape the sibling subscription CLIs report — never
    ``source="none"``, whose note tells orchestrators the worker cannot
    run here.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    from omnigent.harnesses.cursor_native import main as cursor_native

    _isolate_config(monkeypatch, tmp_path, "")

    def fail() -> list[dict[str, object]]:
        raise OSError("cursor unavailable")

    monkeypatch.setattr(cursor_native, "list_cursor_cli_model_options", fail)

    listing = list_models_for_worker(_worker_spec("cursor-native"), "cursor-native")

    assert listing.source == "static"
    assert listing.verified is False
    assert listing.models == ()
    # The note must say the worker still runs, not the dead-worker signal.
    assert "can still run" in listing.note
    assert "cannot run here" not in listing.note


@pytest.mark.parametrize(
    ("harness", "cli"),
    [
        ("opencode-native", "opencode"),
        ("native-opencode", "opencode"),
        ("opencode", "opencode"),
        ("hermes-native", "hermes"),
        ("native-hermes", "hermes"),
    ],
)
def test_native_cli_catalog_does_not_claim_worker_is_dead(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, harness: str, cli: str
) -> None:
    """CLI-owned routing must not inherit an unrelated SDK provider default."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  unrelated:\n    kind: databricks\n    profile: unused\n    default: true\n",
    )
    provider = resolve_model_provider(_worker_spec(harness), harness)
    assert (provider.kind, provider.cli) == ("cli-config", cli)
    row = catalog_for_spec(_worker_spec(harness))["self"]
    assert (row["source"], row["verified"], row["models"]) == ("static", False, [])
    assert "cannot run here" not in str(row["note"])
    assert "not been verified" in str(row["note"])


@pytest.mark.parametrize("harness", ["kiro-native", "native-kiro"])
@pytest.mark.parametrize("discovery", ["models", "empty", "failure"])
def test_kiro_catalog_uses_cli_discovery_without_claiming_authentication(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, harness: str, discovery: str
) -> None:
    from omnigent.harnesses.kiro_native import main as kiro_native

    _isolate_config(monkeypatch, tmp_path, "{}")
    calls = 0

    def discover() -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        if discovery == "failure":
            raise OSError("CLI unavailable")
        return [{"id": "auto"}] if discovery == "models" else []

    monkeypatch.setattr(kiro_native, "list_kiro_cli_model_options", discover)
    provider = resolve_model_provider(_worker_spec(harness), harness)
    assert (provider.kind, provider.cli) == ("cli-config", "kiro-cli")
    first = list_models_for_worker(_worker_spec(harness), harness)
    second = list_models_for_worker(_worker_spec(harness), harness)
    assert calls == 2
    assert first == second
    assert first.source == ("cli" if discovery == "models" else "static")
    assert first.verified is (discovery == "models")
    assert [model.id for model in first.models] == (["auto"] if discovery == "models" else [])
    assert "cannot run here" not in first.note
    assert "not been verified" in first.note


@pytest.mark.parametrize("harness", ["opencode-native", "native-opencode", "opencode"])
def test_opencode_catalog_preserves_bound_gateway_and_allowlist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, harness: str
) -> None:
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n  bound:\n    kind: local\n    openai:\n"
        "      base_url: http://localhost:11434/v1\n      api_key: unused\n"
        "inference:\n  harnesses:\n    opencode-native:\n"
        "      provider: bound\n      default_model: cloud/glm-5.3\n"
        "      model_allowlist: [cloud/glm-5.3]\n",
    )
    spec = _worker_spec(harness)
    provider = resolve_model_provider(spec, harness)
    assert (provider.kind, provider.family) == ("local", "openai")
    assert provider.base_url == "http://localhost:11434/v1"

    def models(request: httpx.Request) -> httpx.Response:
        assert request.url == "http://localhost:11434/v1/models"
        return httpx.Response(200, json={"data": [{"id": "cloud/glm-5.3"}, {"id": "other"}]})

    listing = list_models_for_worker(spec, harness, transport=httpx.MockTransport(models))
    assert (listing.source, listing.verified) == ("openai-compatible", True)
    assert [model.id for model in listing.models] == ["cloud/glm-5.3"]
    conflicting = _worker_spec(harness, auth=ProviderAuth(name="other"))
    assert resolve_model_provider(conflicting, harness).kind == "none"
    disallowed = _worker_spec(harness, model="other")
    assert resolve_model_provider(disallowed, harness).kind == "none"


@pytest.mark.parametrize("invalid", ["responses", "no-default", "no-openai", "no-models"])
def test_opencode_catalog_does_not_bypass_invalid_binding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, invalid: str
) -> None:
    family = "anthropic" if invalid == "no-openai" else "openai"
    default = "" if invalid == "no-default" else "      default_model: routed-model\n"
    wire = "      wire_api: responses\n" if invalid == "responses" else ""
    allowlist = "      model_allowlist: []\n" if invalid == "no-models" else ""
    if invalid == "no-models":
        default = ""
    _isolate_config(
        monkeypatch,
        tmp_path,
        f"providers:\n  bound:\n    kind: local\n    {family}:\n"
        f"      base_url: http://localhost:11434/v1\n      api_key: unused\n{wire}"
        "inference:\n  harnesses:\n    opencode-native:\n"
        f"      provider: bound\n{default}{allowlist}",
    )
    spec = _worker_spec("opencode-native")
    assert resolve_model_provider(spec, "opencode-native").kind == "none"
    row = catalog_for_spec(spec)["self"]
    assert (row["source"], row["verified"], row["models"]) == ("none", False, [])


def test_none_listing_explains_dead_worker(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unresolvable provider yields an empty list with a preflight note.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, "")
    listing = list_models_for_worker(_worker_spec("claude-native"), "claude-native")
    assert listing.source == "none"
    assert listing.models == ()
    # The note is the dead-worker preflight signal the orchestrator reads.
    assert "cannot run here" in listing.note


# ── TTL cache + failure behavior ───────────────────────────


def test_listing_cached_within_ttl_and_refetched_after_expiry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Repeat enumerations replay from the TTL cache until expiry.

    A fan-out turn calls the tool/gate repeatedly; without the cache
    every call would re-hit the provider API. The fake timer proves both
    workspace listings (model services and serving endpoints) are wired
    THROUGH the cache (count stays 2) and that expiry re-fetches them
    (count becomes 4).

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    now = {"t": 0.0}
    monkeypatch.setattr(
        model_catalog, "_listing_cache", TTLCache(maxsize=64, ttl=300.0, timer=lambda: now["t"])
    )
    requests_seen: list[httpx.Request] = []
    transport = _databricks_transport(requests_seen)

    first = list_models_for_worker(_worker_spec("pi"), "pi", transport=transport)
    second = list_models_for_worker(_worker_spec("pi"), "pi", transport=transport)
    # One fetch per listing served both calls — the second replayed from the cache.
    assert len(requests_seen) == 2
    assert [m.id for m in second.models] == [m.id for m in first.models]

    now["t"] = 301.0
    list_models_for_worker(_worker_spec("pi"), "pi", transport=transport)
    # Past the TTL both cache entries expired and the provider was re-hit.
    assert len(requests_seen) == 4


def test_listing_failure_reported_and_not_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed fetch reports source ``none`` and retries on the next call.

    Caching a failure would pin a transient provider outage for the full
    TTL; the second call here must succeed once the endpoint recovers.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    calls = {"n": 0}

    def _flaky_handler(request: httpx.Request) -> httpx.Response:
        """Fail the first listing call, succeed afterwards."""
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(503, json={"error": "temporarily unavailable"})
        return httpx.Response(
            200,
            json={"model_services": [_uc_service("system.ai.gpt-5-4", ["openai/v1/responses"])]},
        )

    # Use codex-native to test generic UC-listing failure/retry behavior.
    transport = httpx.MockTransport(_flaky_handler)
    failed = list_models_for_worker(
        _worker_spec("codex-native"), "codex-native", transport=transport
    )
    assert failed.source == "none"
    assert failed.models == ()
    # The note names the failure so the orchestrator can report it.
    assert "enumeration failed" in failed.note

    recovered = list_models_for_worker(
        _worker_spec("codex-native"), "codex-native", transport=transport
    )
    # Recovery proves the failure was NOT cached for the TTL window.
    assert recovered.source == "gateway"
    # codex-native filters to the one OpenAI-family UC model.
    assert len(recovered.models) == 1


def test_listing_cache_is_keyed_by_credential_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Same provider coordinates + different credential ⇒ separate entries.

    Two tenants sharing kind + base_url but holding different api keys
    must never replay each other's listing through the runner-wide TTL
    cache (the cross-tenant cache-replay).
    The handler encodes the presented bearer into the model id, so a
    cross-credential replay is directly visible in the listing content.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    monkeypatch.setenv("GW_LISTING_KEY", "sk-tenant-a")
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  shared-gw:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://gw.example.com/v1\n"
        "      api_key: $GW_LISTING_KEY\n"
        "      wire_api: chat\n",
    )
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Serve a listing whose model id names the presented bearer."""
        requests_seen.append(request)
        tenant = request.headers["authorization"].removeprefix("Bearer sk-")
        return httpx.Response(200, json={"data": [{"id": f"model-for-{tenant}"}]})

    transport = httpx.MockTransport(_handler)
    spec = _worker_spec("pi")

    first = list_models_for_worker(spec, "pi", transport=transport)
    assert [m.id for m in first.models] == ["model-for-tenant-a"]

    monkeypatch.setenv("GW_LISTING_KEY", "sk-tenant-b")
    second = list_models_for_worker(spec, "pi", transport=transport)
    # Tenant B got a fresh fetch with ITS credential. Replaying tenant
    # A's cached listing here (count 1 / model-for-tenant-a) is exactly
    # the cross-tenant leak: the cache key ignored credential identity.
    assert [m.id for m in second.models] == ["model-for-tenant-b"]
    assert len(requests_seen) == 2

    monkeypatch.setenv("GW_LISTING_KEY", "sk-tenant-a")
    third = list_models_for_worker(spec, "pi", transport=transport)
    # Both per-credential entries coexist: tenant A replays from its own
    # still-fresh entry without a third fetch. A count of 3 would mean
    # the keys collide and each switch evicts the other tenant.
    assert [m.id for m in third.models] == ["model-for-tenant-a"]
    assert len(requests_seen) == 2


def test_failed_auth_command_note_never_leaks_the_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An ``auth_command`` failure surfaces a category, never the command.

    ``subprocess.CalledProcessError`` stringifies the full ``/bin/sh``
    argv — including the ``auth_command`` and any secret embedded in
    it — and failure notes flow into the LLM-visible,
    transcript-persisted ``sys_list_models`` payload. A leak here writes
    the secret into the conversation store.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    secret = "sk-embedded-secret-do-not-leak"
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  leaky:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://gw.example.com/v1\n"
        f"      auth_command: printf %s {secret} && exit 1\n"
        "      wire_api: chat\n",
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        """Fail the test if the listing is fetched despite the dead mint."""
        raise AssertionError("the listing must never be fetched when auth minting fails")

    parent = AgentSpec(
        spec_version=1,
        name="orchestrator",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi"}),
        sub_agents=[_worker_spec("pi")],
    )
    catalog = catalog_for_spec(parent, transport=httpx.MockTransport(_handler))

    # The note names the redacted category so the orchestrator can react…
    assert catalog["worker"]["source"] == "none"
    assert "provider auth command failed" in catalog["worker"]["note"]
    # …and the secret embedded in the failing command never reaches ANY
    # part of the serialized tool payload. If this fails, raw exception
    # text (str(CalledProcessError) quotes the argv) leaked into a note.
    assert secret not in json.dumps(catalog)


# ── catalog_for_spec (the tool payload) ────────────────────


def test_catalog_isolates_per_worker_failures(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One worker's broken provider never hides the other workers' rows.

    The claude worker resolves a subscription (static, no HTTP) while
    the codex worker's gateway listing 503s — the codex row must degrade
    to ``none`` with the failure note while claude and self stay intact.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  claude:\n"
        "    kind: subscription\n"
        "    cli: claude\n"
        "    default: anthropic\n"
        "  workspace:\n"
        "    kind: databricks\n"
        "    profile: prof-a\n"
        "    default: openai\n",
    )
    _stub_workspace_creds(monkeypatch)
    parent = AgentSpec(
        spec_version=1,
        name="orchestrator",
        executor=ExecutorSpec(type="omnigent", config={"harness": "claude-sdk"}),
        sub_agents=[
            _worker_spec("claude-native"),
            AgentSpec(
                spec_version=1,
                name="codex",
                executor=ExecutorSpec(type="omnigent", config={"harness": "codex-native"}),
            ),
        ],
    )

    def _broken_handler(request: httpx.Request) -> httpx.Response:
        """Fail every gateway listing call."""
        return httpx.Response(503, json={"error": "down"})

    catalog = catalog_for_spec(parent, transport=httpx.MockTransport(_broken_handler))

    assert set(catalog) == {"worker", "codex", "self"}
    # The subscription rows (claude worker + the claude-sdk brain) are
    # unaffected by the gateway outage.
    assert catalog["worker"]["source"] == "static"
    assert catalog["worker"]["models"] == []
    assert "probing the harness" in catalog["worker"]["note"]
    assert catalog["self"]["source"] == "static"
    # The broken worker degrades informatively instead of crashing the tool.
    assert catalog["codex"]["source"] == "none"
    assert catalog["codex"]["models"] == []
    assert "enumeration failed" in catalog["codex"]["note"]


def test_catalog_payload_is_json_serializable_and_omits_unknown_context(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The payload round-trips through JSON; ``context_window`` only when known.

    The serving-endpoints API reports no context windows, so gateway
    entries must omit the key rather than carry a fabricated value.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(monkeypatch, tmp_path, _DATABRICKS_DEFAULT_CONFIG)
    _stub_workspace_creds(monkeypatch)
    requests_seen: list[httpx.Request] = []
    parent = AgentSpec(
        spec_version=1,
        name="orchestrator",
        executor=ExecutorSpec(type="omnigent", config={"harness": "pi"}),
        sub_agents=[_worker_spec("pi")],
    )

    catalog = catalog_for_spec(parent, transport=_databricks_transport(requests_seen))
    payload = json.loads(json.dumps(catalog))
    assert payload["worker"]["source"] == "gateway"
    assert all("context_window" not in m for m in payload["worker"]["models"])


def test_catalog_payload_serializes_normalized_model_metadata() -> None:
    """Known metadata is exposed without inventing values for unknown fields."""
    listing = ModelListing(
        source="catalog",
        verified=True,
        models=(
            ModelEntry(
                id="provider/model-a",
                family="provider-family",
                metadata=ModelMetadata(
                    supported_capabilities=frozenset({ModelCapability.TOOL_USE}),
                    unsupported_capabilities=frozenset({ModelCapability.VISION}),
                    context_window=200_000,
                    max_output_tokens=16_000,
                    cost_tier=ModelCostTier.STANDARD,
                    wire_apis=frozenset({ModelWireAPI.OPENAI_RESPONSES}),
                    reasoning=ModelReasoningMetadata(
                        modes=frozenset({ModelReasoningMode.ADAPTIVE}),
                        efforts=frozenset({"low", "high"}),
                    ),
                ),
            ),
        ),
        note="test catalog",
    )

    payload = model_catalog._listing_payload(listing)

    assert payload["models"] == [
        {
            "id": "provider/model-a",
            "family": "provider-family",
            "context_window": 200_000,
            "max_output_tokens": 16_000,
            "capabilities": {"tool-use": True, "vision": False},
            "cost_tier": "standard",
            "wire_apis": ["openai-responses"],
            "reasoning": {"modes": ["adaptive"], "efforts": ["high", "low"]},
        }
    ]


def test_bundled_catalog_entries_normalize_capabilities_context_and_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MLflow model facts become provider-neutral resolver metadata."""
    models = [
        ModelInfo(
            name="provider/model-premium",
            provider="provider",
            mode="chat",
            supports_function_calling=True,
            supports_reasoning=True,
            supports_vision=False,
            supports_structured_output=True,
            max_input_tokens=100_000,
            max_output_tokens=20_000,
            input_price=10.0,
            output_price=30.0,
        ),
        ModelInfo(
            name="provider/model-economy",
            provider="provider",
            mode="chat",
            input_price=0.1,
            output_price=0.2,
        ),
        ModelInfo(
            name="provider/model-standard",
            provider="provider",
            mode="chat",
            input_price=2.0,
            output_price=6.0,
        ),
    ]
    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda _provider: models)

    entries = catalog_model_entries("provider")

    premium = entries[0]
    assert premium.metadata.context_window == 100_000
    assert premium.metadata.max_output_tokens == 20_000
    assert premium.metadata.cost_tier == ModelCostTier.PREMIUM
    assert premium.metadata.supports(ModelCapability.TOOL_USE) is True
    assert premium.metadata.supports(ModelCapability.REASONING) is True
    assert premium.metadata.supports(ModelCapability.VISION) is False
    assert premium.metadata.supports(ModelCapability.STRUCTURED_OUTPUT) is True
    assert entries[1].metadata.cost_tier == ModelCostTier.ECONOMY
    assert entries[2].metadata.cost_tier == ModelCostTier.STANDARD


def test_resolve_catalog_model_uses_intent_and_configured_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models = [
        ModelInfo(
            name="model-economy",
            provider="provider",
            mode="chat",
            input_price=0.1,
            output_price=0.2,
        ),
        ModelInfo(
            name="model-premium",
            provider="provider",
            mode="chat",
            input_price=10.0,
            output_price=30.0,
        ),
    ]
    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda _provider: models)

    powerful = resolve_catalog_model("provider", intent=ModelIntent.POWERFUL)
    configured = resolve_catalog_model(
        "provider",
        intent=ModelIntent.POWERFUL,
        configured_default="model-configured",
        family="other",
    )

    assert powerful.model_id == "model-premium"
    assert powerful.source == ModelResolutionSource.LIVE_CATALOG
    assert configured.model_id == "model-configured"
    assert configured.source == ModelResolutionSource.CONFIGURED_DEFAULT


def test_resolve_catalog_default_preserves_provider_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default resolution skips specialty models after family filtering."""
    models = [
        ModelInfo(name="gpt-audio-new", provider="gateway", mode="chat"),
        ModelInfo(name="gpt-general", provider="gateway", mode="chat"),
        ModelInfo(name="claude-general", provider="gateway", mode="chat"),
    ]
    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda provider: models)

    resolution = resolve_catalog_model("gateway", family="openai")

    assert resolution.model_id == "gpt-general"
    assert resolution.source == ModelResolutionSource.CONFIGURED_DEFAULT


def test_resolve_catalog_default_preserves_provider_tier_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default resolution retains broadly accessible provider tiers."""
    monkeypatch.setattr(
        "omnigent.onboarding.providers.get_chat_models",
        lambda _provider: [
            ModelInfo(name="claude-opus-new", provider="anthropic", mode="chat"),
            ModelInfo(name="claude-sonnet-stable", provider="anthropic", mode="chat"),
        ],
    )

    resolution = resolve_catalog_model("anthropic", family="claude")

    assert resolution.model_id == "claude-sonnet-stable"
    assert resolution.source == ModelResolutionSource.CONFIGURED_DEFAULT


@pytest.mark.parametrize(
    ("family", "expected_model"),
    [
        ("claude", "databricks-claude-general"),
        ("openai", "databricks-gpt-general"),
    ],
)
def test_resolve_databricks_default_requires_gateway_routable_id(
    monkeypatch: pytest.MonkeyPatch,
    family: str,
    expected_model: str,
) -> None:
    """Databricks defaults exclude bare vendor ids the gateway rejects."""
    models = [
        ModelInfo(name="claude-newer", provider="databricks", mode="chat"),
        ModelInfo(name="gpt-newer", provider="databricks", mode="chat"),
        ModelInfo(name="databricks-claude-general", provider="databricks", mode="chat"),
        ModelInfo(name="databricks-gpt-general", provider="databricks", mode="chat"),
    ]
    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda _provider: models)

    resolution = resolve_catalog_model("databricks", family=family)

    assert resolution.model_id == expected_model
    assert resolution.model_id.startswith("databricks-")
    assert resolution.family == family


def test_resolve_catalog_model_fails_when_discovery_is_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("omnigent.onboarding.providers.get_chat_models", lambda provider: [])

    with pytest.raises(
        ModelResolutionError,
        match="configure an explicit model or retry when catalog discovery is available",
    ):
        resolve_catalog_model("provider")


def test_spec_harness_derivation() -> None:
    """Harness derives from ``config["harness"]`` then ``executor.type``.

    Mirrors the runner's ``_resolve_harness_config`` rule — a drift here
    would route a worker's provider resolution to the wrong harness.
    """
    assert spec_harness(_worker_spec("codex-native")) == "codex-native"
    assert (
        spec_harness(AgentSpec(spec_version=1, executor=ExecutorSpec(type="claude_sdk")))
        == "claude_sdk"
    )
    assert spec_harness(SimpleNamespace()) is None


@pytest.mark.parametrize(
    ("provider_base", "expected"),
    [
        ("https://api.openai.com/v1", "https://api.openai.com/v1/models"),
        ("https://api.openai.com/v1/", "https://api.openai.com/v1/models"),
        ("https://api.anthropic.com", "https://api.anthropic.com/v1/models"),
        ("https://api.z.ai/api/coding/paas/v4", "https://api.z.ai/api/coding/paas/v4/models"),
        ("https://api.z.ai/api/coding/paas/v4/", "https://api.z.ai/api/coding/paas/v4/models"),
        ("https://gw.example.com/v6", "https://gw.example.com/v6/models"),
        ("https://gw.example.com/v10", "https://gw.example.com/v10/models"),
        ("https://gw.example.com/v1beta", "https://gw.example.com/v1beta/v1/models"),
        ("https://gw.example.com/v4/proxy", "https://gw.example.com/v4/proxy/v1/models"),
        ("https://gw.example.com/v٤", "https://gw.example.com/v٤/v1/models"),
        ("https://v4", "https://v4/v1/models"),
    ],
)
def test_models_url_appends_models_to_any_versioned_base(
    provider_base: str, expected: str
) -> None:
    """A base already ending in ``/v<n>`` lists at ``<base>/models``, not ``/v1/models``."""
    assert model_catalog._models_url(provider_base) == expected


def test_openai_compatible_listing_hits_the_versioned_base() -> None:
    """Live discovery for a ``/v4`` base GETs ``<base>/models`` and parses the page."""
    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        if request.url.path != "/api/coding/paas/v4/models":
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(
            200,
            json={"data": [{"id": "glm-4.6", "context_length": 200000}, {"id": "glm-4.5-air"}]},
        )

    provider = ResolvedModelProvider(
        kind="key",
        family="openai",
        base_url="https://api.z.ai/api/coding/paas/v4",
        api_key="test-key",
    )

    listing = model_catalog._fetch_openai_compatible_listing(
        provider, transport=httpx.MockTransport(_handler)
    )

    assert [str(request.url) for request in requests_seen] == [
        "https://api.z.ai/api/coding/paas/v4/models"
    ]
    assert [(m.id, m.context_window) for m in listing.models] == [
        ("glm-4.6", 200000),
        ("glm-4.5-air", None),
    ]


def test_openai_compatible_listing_mints_bearer_via_auth_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A family with only ``auth_command`` mints its bearer via the shell.

    Dynamic-credential providers carry no static key at all — the
    enumerator must run the command and send its stdout as the bearer,
    or every such deployment silently degrades to ``none``.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  mygw:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://gw.example.com/v1\n"
        "      auth_command: printf tok-from-cmd\n"
        "      wire_api: chat\n",
    )
    seen_auth: list[str | None] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        """Capture the Authorization header and serve one model."""
        seen_auth.append(request.headers.get("authorization"))
        return httpx.Response(
            200, json={"data": [{"id": "qwen/qwen3.7-plus", "context_length": 131072}]}
        )

    # pi has no family filter, so the qwen id must survive into the row.
    listing = list_models_for_worker(
        _worker_spec("pi"), "pi", transport=httpx.MockTransport(_handler)
    )

    # The minted token (the command's stdout, stripped) is the bearer.
    assert seen_auth == ["Bearer tok-from-cmd"]
    assert listing.source == "openai-compatible"
    assert [m.id for m in listing.models] == ["qwen/qwen3.7-plus"]


def test_keychain_credential_ref_degrades_not_crashes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ``keychain:`` secret ref (deferred, unsupported) degrades cleanly.

    ``resolve_secret`` raises for keychain refs; the enumerator must
    surface that as a non-crashing degraded row whose note explains the
    credential problem instead of propagating the exception to the tool.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp dir.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  locked:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://gw.example.com/v1\n"
        "      api_key_ref: keychain:my-secret\n"
        "      wire_api: chat\n",
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        """Fail the test if any network call happens without a credential."""
        raise AssertionError("no HTTP call should be made when the secret is unresolvable")

    listing = list_models_for_worker(
        _worker_spec("codex-native"), "codex-native", transport=httpx.MockTransport(_handler)
    )

    assert listing.source == "none"
    assert not listing.models
    assert listing.note, "degraded keychain row must carry an explanatory note"


def test_model_services_advertise_gemini_native() -> None:
    """Keep native API capabilities for dual-wire and native-only services."""
    payload = {
        "model_services": [
            {"name": "system.ai.gemini-native", "supported_api_types": ["gemini/v1beta"]},
            {
                "name": "system.ai.gemini-dual",
                "supported_api_types": ["gemini", "mlflow/v1/chat/completions"],
            },
            {
                "name": "system.ai.gemini-chat",
                "supported_api_types": ["mlflow/v1/chat/completions"],
            },
            {"name": "system.ai.other", "supported_api_types": ["gemini/v1beta"]},
        ]
    }
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=payload))
    entries = model_catalog.fetch_databricks_model_service_entries(
        "https://example.test", "token", transport=transport, include_gemini_native=True
    )
    by_id = {entry.id: entry.metadata.wire_apis for entry in entries}
    assert by_id["system.ai.gemini-native"] == {ModelWireAPI.GEMINI_GENERATE_CONTENT}
    assert by_id["system.ai.gemini-dual"] == {
        ModelWireAPI.GEMINI_GENERATE_CONTENT,
        ModelWireAPI.OPENAI_CHAT,
    }
    assert by_id["system.ai.gemini-chat"] == {ModelWireAPI.OPENAI_CHAT}
    assert "system.ai.other" not in by_id
    old_entries = model_catalog.fetch_databricks_model_service_entries(
        "https://example.test", "token", transport=transport
    )
    assert {entry.id for entry in old_entries} == {
        "system.ai.gemini-dual",
        "system.ai.gemini-chat",
    }
    assert all(entry.metadata.wire_apis == {ModelWireAPI.OPENAI_CHAT} for entry in old_entries)


def test_model_services_listing_is_scoped_and_paginated() -> None:
    """The UC model-services listing is scoped to ``system.ai`` and follows pages.

    Unscoped and unpaged, the endpoint walks the whole metastore and returns one
    page of whatever schemas sort first, so a workspace serving many models
    reported a handful of unrelated user schemas with a ``next_page_token`` this
    call never followed. Scope to ``schemas/system.ai`` and page through.
    """
    from omnigent.models import model_catalog

    requests_seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        assert request.headers["authorization"] == "Bearer token"
        page_token = request.url.params.get("page_token")
        if page_token is None:
            return httpx.Response(
                200,
                json={
                    "model_services": [
                        {
                            "name": "model-services/system.ai.gpt-5-6-sol",
                            "supported_api_types": ["openai/v1/responses"],
                        }
                    ],
                    "next_page_token": "p2",
                },
                request=request,
            )
        assert page_token == "p2"
        return httpx.Response(
            200,
            json={
                "model_services": [
                    {
                        "name": "model-services/system.ai.claude-opus-5",
                        "supported_api_types": ["anthropic/v1/messages"],
                    }
                ]
            },
            request=request,
        )

    entries = model_catalog.fetch_databricks_model_service_entries(
        "https://workspace.example.com/",
        "token",
        transport=httpx.MockTransport(_handler),
    )

    assert [entry.id for entry in entries] == ["system.ai.gpt-5-6-sol", "system.ai.claude-opus-5"]
    assert len(requests_seen) == 2
    assert requests_seen[0].url.params["parent"] == "schemas/system.ai"
    assert requests_seen[0].url.params["max_results"]


def test_model_services_listing_stops_on_repeated_page_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A looping endpoint returns the pages collected so far instead of raising.

    Every caller treats an exception as "no listing" and falls back to the
    bundled catalog's retired ``databricks-`` ids, so failing loud would
    reintroduce the 501 this scoping fix removes; a partial list still launches.
    """
    from omnigent.models import model_catalog

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model_services": [
                    {
                        "name": "model-services/system.ai.gpt-5-6-sol",
                        "supported_api_types": ["openai/v1/responses"],
                    }
                ],
                "next_page_token": "same",  # never advances
            },
            request=request,
        )

    with caplog.at_level("WARNING", logger="omnigent.models.model_catalog"):
        entries = model_catalog.fetch_databricks_model_service_entries(
            "https://workspace.example.com",
            "token",
            transport=httpx.MockTransport(_handler),
        )

    assert [entry.id for entry in entries]  # partial list kept, not an exception
    assert any("repeated a page token" in record.message for record in caplog.records)


# ── Generic ACP curation (acp_curated_models) ───────────────────────────────


_GATEWAY_WITH_MODELS = (
    "providers:\n"
    "  bifrost:\n"
    "    kind: gateway\n"
    "    default: true\n"
    "    anthropic:\n"
    "      base_url: https://gw.example.com/anthropic\n"
    "      api_key: sk-anthropic\n"
    "      models:\n"
    "        default: claude-fable-5\n"
    "        opus: claude-opus-x\n"
    "    openai:\n"
    "      base_url: https://gw.example.com/openai\n"
    "      api_key: sk-openai\n"
    "      wire_api: chat\n"
    "      models:\n"
    "        default: gpt-5.4\n"
    "        reasoner: claude-fable-5\n"
)


@pytest.mark.parametrize("harness", ["acp", "acp:custom"])
@pytest.mark.parametrize("has_credentials", [False, True])
def test_acp_listing_uses_only_curated_ids_without_remote_discovery(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    harness: str,
    has_credentials: bool,
) -> None:
    """ACP discovery matches the configured policy regardless of gateway credentials."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  gateway:\n"
        "    kind: gateway\n"
        "    openai:\n"
        "      base_url: https://gateway.example.com/v1\n"
        "      api_key: $ACP_TEST_CATALOG_API_KEY\n"
        "      models:\n"
        "        alternate: vendor/custom-b\n"
        "        primary: databricks-gpt-5-4\n"
        "        default: primary\n",
    )
    if has_credentials:
        monkeypatch.setenv("ACP_TEST_CATALOG_API_KEY", "fake-key")
    else:
        monkeypatch.delenv("ACP_TEST_CATALOG_API_KEY", raising=False)
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "databricks-gpt-5-4"},
                    {"id": "vendor/custom-b"},
                    {"id": "outside-configured-list"},
                ]
            },
        )

    listing = list_models_for_worker(
        _worker_spec(harness, auth=ProviderAuth(name="gateway")),
        harness,
        transport=httpx.MockTransport(handler),
    )

    assert [entry.id for entry in listing.models] == [
        "databricks-gpt-5-4",
        "vendor/custom-b",
    ]
    assert listing.source == "static"
    assert listing.verified is False
    assert requests_seen == []


@pytest.mark.parametrize(
    "models_yaml",
    [
        "",
        "      models:\n        default: gpt-5\n",
        "      models:\n        default: primary\n        primary: gpt-5\n        fast: gpt-5\n",
    ],
)
def test_acp_listing_without_curation_keeps_live_discovery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, models_yaml: str
) -> None:
    """Default-only and uncurated providers retain their unrestricted remote catalog."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  gateway:\n"
        "    kind: gateway\n"
        "    openai:\n"
        "      base_url: https://gateway.example.com/v1\n"
        "      api_key: fake-key\n" + models_yaml,
    )
    requests_seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(request)
        return httpx.Response(
            200,
            json={"data": [{"id": "gpt-5"}, {"id": "vendor/other-model"}]},
        )

    listing = list_models_for_worker(
        _worker_spec("acp:custom", auth=ProviderAuth(name="gateway")),
        "acp:custom",
        transport=httpx.MockTransport(handler),
    )

    assert {entry.id for entry in listing.models} == {"gpt-5", "vendor/other-model"}
    assert listing.source == "openai-compatible"
    assert listing.verified is True
    assert len(requests_seen) == 1


@pytest.mark.parametrize("model", [None, "gpt-5.4", "outside-configured-list"])
def test_acp_curated_models_independent_of_session_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str | None
) -> None:
    """A session override cannot expand or reorder the configured shortlist."""
    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    spec = _worker_spec("acp:custom", model=model, auth=ProviderAuth(name="bifrost"))
    assert model_catalog.acp_curated_models(spec) == (
        "claude-fable-5",
        "claude-opus-x",
        "gpt-5.4",
    )


def test_acp_curated_models_without_models_map_is_unrestricted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Selecting a provider without model curation leaves overrides unrestricted."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  bifrost:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    anthropic:\n"
        "      base_url: https://gw.example.com/anthropic\n"
        "      api_key: sk-anthropic\n",
    )
    spec = _worker_spec("acp:custom", model="claude-x", auth=ProviderAuth(name="bifrost"))
    assert model_catalog.acp_curated_models(spec) == ()
    model_catalog.validate_acp_model(spec, "another-model")


def test_acp_curated_models_provider_default_leads_when_unpinned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The provider's ``models["default"]`` tier leads an unpinned shortlist.

    Gateway deployments curate the default tier as the launch model. When
    neither the spec nor the configured ACP agent pins a model, the picker
    must present that tier first (it becomes the default row) instead of
    falling back to raw config order.
    """
    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="bifrost"))
    assert model_catalog.acp_curated_models(spec) == (
        "claude-fable-5",
        "claude-opus-x",
        "gpt-5.4",
    )


def test_acp_curated_models_default_alias_resolves_to_concrete_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``default:`` naming another tier resolves to the concrete model id.

    Gateway deployments alias tier names (``deepseek-pro``) to model ids
    (``deepseek-v4-pro``) and reference an alias from ``default:``. Launch
    and picker rows must be concrete ids: the alias itself never appears as
    launch or a list row, and the aliased tier's id stays deduplicated.
    """
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  bifrost:\n"
        "    kind: gateway\n"
        "    default: true\n"
        "    openai:\n"
        "      base_url: https://gw.example.com/v1\n"
        "      api_key: sk-openai\n"
        "      wire_api: chat\n"
        "      models:\n"
        "        gemma: gemma-4-31B-it\n"
        "        deepseek-pro: deepseek-v4-pro\n"
        "        default: deepseek-pro\n",
    )
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="bifrost"))
    assert model_catalog.acp_curated_models(spec) == (
        "deepseek-v4-pro",
        "gemma-4-31B-it",
    )
    assert model_catalog._acp_launch_model(spec) == "deepseek-v4-pro"


def test_acp_curated_models_empty_without_provider_or_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No provider config and no model: empty shortlist, no picker."""
    _isolate_config(monkeypatch, tmp_path, "")
    assert model_catalog.acp_curated_models(_worker_spec("acp")) == ()


def test_resolve_provider_acp_slug_canonicalizes_and_prefers_anthropic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``acp:<slug>`` resolves like ``acp``: family-agnostic, anthropic first."""
    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    provider = resolve_model_provider(
        _worker_spec("acp:whatever", model="claude-fable-5", auth=ProviderAuth(name="bifrost")),
        "acp:whatever",
    )
    assert provider.kind == "gateway"
    assert provider.family == "anthropic"


def test_resolve_provider_acp_reports_none_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A bare acp session with no provider resolves to kind=none, not an error."""
    _isolate_config(monkeypatch, tmp_path, "")
    provider = resolve_model_provider(_worker_spec("acp"), "acp")
    assert provider.kind == "none"


@pytest.mark.parametrize("model", [None, "gemini-2.5-pro"])
def test_acp_ignores_unrelated_global_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str | None
) -> None:
    """A default provider for other harnesses cannot configure a vendor-owned ACP agent."""
    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    spec = _worker_spec("acp:gemini", model=model)
    assert model_catalog._acp_launch_model(spec) == model
    assert model_catalog.acp_curated_models(spec) == ()
    assert resolve_model_provider(spec, "acp:gemini").kind == "none"
    model_catalog.validate_acp_model(spec, "another-gemini-model")


@pytest.mark.parametrize(
    "models_yaml",
    [
        "        default: gpt-5\n",
        "        default: primary\n        primary: gpt-5\n        fast: gpt-5\n",
    ],
)
def test_acp_default_only_provider_does_not_restrict_model_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, models_yaml: str
) -> None:
    """One distinct configured model is a default, even when multiple aliases name it."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        "providers:\n"
        "  gateway:\n"
        "    kind: gateway\n"
        "    openai:\n"
        "      base_url: https://gateway.example.com/v1\n"
        "      api_key: fake-key\n"
        "      models:\n" + models_yaml,
    )
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="gateway"))
    assert model_catalog._acp_launch_model(spec) == "gpt-5"
    assert model_catalog.acp_curated_models(spec) == ()
    spec.executor.model = "another-model"
    assert model_catalog.acp_curated_models(spec) == ()
    model_catalog.validate_acp_model(spec, "another-model")


def test_embedded_acp_agent_uses_explicit_provider_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An embedded agent without a model uses its selected provider's default."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        _GATEWAY_WITH_MODELS + "acp:\n"
        "  agents:\n"
        "    - name: Other agent\n"
        "      command: other-agent\n"
        "      model: unrelated-model\n",
    )
    spec = _worker_spec("acp:embedded", auth=ProviderAuth(name="bifrost"))
    spec.executor.config["acp_agent"] = {"name": "Embedded", "command": "custom-acp"}
    assert model_catalog._acp_launch_model(spec) == "claude-fable-5"


@pytest.mark.parametrize("embedded", [False, True])
@pytest.mark.parametrize("model", ["databricks-custom", "databricks/custom"])
def test_explicit_acp_agent_databricks_model_is_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, embedded: bool, model: str
) -> None:
    """An agent's explicit model is a vendor-local id, regardless of its prefix."""
    config = (
        f"acp:\n  agents:\n    - name: Custom\n      command: custom-acp\n      model: {model}\n"
    )
    _isolate_config(monkeypatch, tmp_path, config)
    spec = _worker_spec("acp:custom", model="databricks-inherited")
    if embedded:
        spec.executor.config["acp_agent"] = {
            "name": "Embedded",
            "command": "embedded-acp",
            "model": model,
        }
    assert model_catalog._acp_launch_model(spec) == model


def test_acp_curated_databricks_spec_model_is_preserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Curated provider ids retain their Databricks prefix through launch selection."""
    _isolate_config(
        monkeypatch,
        tmp_path,
        _GATEWAY_WITH_MODELS.replace("claude-opus-x", "databricks-custom"),
    )
    spec = _worker_spec("acp:custom", model="databricks-custom", auth=ProviderAuth(name="bifrost"))
    assert model_catalog._acp_launch_model(spec) == "databricks-custom"
    model_catalog.validate_acp_model(spec, "databricks-custom")


def test_acp_curated_models_do_not_include_agent_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An agent default outside the provider set cannot silently expand its policy."""
    from omnigent.errors import ErrorCode, OmnigentError

    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="bifrost"))
    spec.executor.config["acp_agent"] = {
        "name": "Custom",
        "command": "custom-acp",
        "model": "outside-configured-list",
    }
    launch = model_catalog._acp_launch_model(spec)
    assert launch == "outside-configured-list"
    assert launch not in model_catalog.acp_curated_models(spec)
    with pytest.raises(OmnigentError, match="configured model list") as error:
        model_catalog.validate_acp_model(spec, launch)
    assert error.value.code == ErrorCode.INVALID_INPUT
    model_catalog.validate_acp_model(spec, "gpt-5.4")
    model_catalog.validate_acp_model(spec, None)


@pytest.mark.parametrize("model", [None, "another-model"])
def test_acp_missing_explicit_provider_is_not_unrestricted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, model: str | None
) -> None:
    """A stale provider reference rejects both ordinary selections and resets."""
    from omnigent.errors import ErrorCode, OmnigentError

    _isolate_config(monkeypatch, tmp_path, "")
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="removed-provider"))
    with pytest.raises(OmnigentError, match="no such provider") as error:
        model_catalog.validate_acp_model(spec, model)
    assert error.value.code == ErrorCode.INVALID_INPUT
    with pytest.raises(OmnigentError, match="no such provider"):
        model_catalog._acp_launch_model(spec)


def test_acp_provider_resolution_failure_does_not_become_empty_catalog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed provider read preserves its cause and never advertises unrestricted models."""
    from omnigent.errors import ErrorCode, OmnigentError

    _isolate_config(monkeypatch, tmp_path, _GATEWAY_WITH_MODELS)
    failure = RuntimeError("provider configuration unavailable")

    def fail_resolution(*_args: object, **_kwargs: object) -> None:
        raise failure

    monkeypatch.setattr("omnigent.runtime.workflow._resolve_provider_for_build", fail_resolution)
    spec = _worker_spec("acp:custom", auth=ProviderAuth(name="bifrost"))
    with pytest.raises(OmnigentError, match="Cannot resolve ACP provider 'bifrost'") as error:
        model_catalog.acp_curated_models(spec)
    assert error.value.code == ErrorCode.INTERNAL_ERROR
    assert error.value.__cause__ is failure
    with pytest.raises(OmnigentError, match="Cannot resolve ACP provider"):
        model_catalog._acp_launch_model(spec)

    unbound = _worker_spec("acp:custom")
    assert model_catalog.acp_curated_models(unbound) == ()
    model_catalog.validate_acp_model(unbound, "another-model")


_OLLAMA_PROVIDER = ResolvedModelProvider(
    kind="local", family="openai", base_url="http://ollama.example.test:11434/v1", api_key="local"
)


@pytest.fixture
def ollama_probe(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[float]]:
    """Enable the Ollama probe with fresh caches and a controllable clock."""
    monkeypatch.delenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", raising=False)
    clock = [1_000.0]
    monkeypatch.setattr(model_catalog, "_ollama_now", lambda: clock[0])
    model_catalog._ollama_metadata_cache.clear()
    model_catalog._ollama_probe_failed_at.clear()
    yield clock
    model_catalog._ollama_metadata_cache.clear()
    model_catalog._ollama_probe_failed_at.clear()


def _ollama_transport(
    handler: Callable[[httpx.Request], httpx.Response], requests: list[httpx.Request]
) -> httpx.MockTransport:
    def _record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return httpx.MockTransport(_record)


def _show_response(request: httpx.Request) -> httpx.Response:
    model = json.loads(request.content)["model"]
    if model == "missing:1b":
        return httpx.Response(404, json={"error": f"model '{model}' not found"})
    return httpx.Response(
        200,
        json={
            "capabilities": ["completion", "thinking"],
            "thinking": {"values": [False, "low", "medium"], "default": "medium"},
        },
    )


def test_ollama_probe_describes_each_model_from_api_show(ollama_probe: list[float]) -> None:
    requests: list[httpx.Request] = []

    found = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER,
        ["thinker:8b", "missing:1b", "thinker:8b"],
        transport=_ollama_transport(_show_response, requests),
    )

    assert set(found) == {"thinker:8b"}
    assert found["thinker:8b"].supports(ModelCapability.REASONING) is True
    assert [str(request.url) for request in requests] == [
        "http://ollama.example.test:11434/api/show",
        "http://ollama.example.test:11434/api/show",
    ]
    assert requests[0].method == "POST"
    assert requests[0].headers["Authorization"] == "Bearer local"
    # A missing model is not a reason to stop asking this endpoint.
    assert model_catalog._ollama_probe_failed_at == {}


def test_ollama_probe_reuses_cached_answers(ollama_probe: list[float]) -> None:
    requests: list[httpx.Request] = []
    transport = _ollama_transport(_show_response, requests)

    model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["thinker:8b"], transport=transport
    )
    again = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["thinker:8b"], transport=transport
    )

    assert "thinker:8b" in again
    assert len(requests) == 1


def _refuse_connection(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


def _time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("no response", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        pytest.param(
            lambda _request: httpx.Response(404, text="404 page not found"), id="no-route"
        ),
        pytest.param(lambda _request: httpx.Response(405, text="Method Not Allowed"), id="method"),
        pytest.param(lambda _request: httpx.Response(200, text="<html>hi</html>"), id="html-200"),
        pytest.param(
            lambda _request: httpx.Response(200, json={"object": "list"}), id="not-ollama"
        ),
        pytest.param(_refuse_connection, id="unreachable"),
        pytest.param(_time_out, id="timeout"),
    ],
)
def test_non_ollama_or_unreachable_endpoint_backs_off_and_returns_nothing(
    ollama_probe: list[float], handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    requests: list[httpx.Request] = []
    transport = _ollama_transport(handler, requests)

    first = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["a:1b", "b:1b"], transport=transport
    )
    during_backoff = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["a:1b"], transport=transport
    )
    ollama_probe[0] += model_catalog._OLLAMA_PROBE_BACKOFF_S
    model_catalog.fetch_ollama_model_metadata(_OLLAMA_PROVIDER, ["a:1b"], transport=transport)

    assert first == {} and during_backoff == {}
    # One request before backing off, none during it, one after it expires.
    assert len(requests) == 2


def test_ollama_probe_gives_each_request_only_the_remaining_budget(
    ollama_probe: list[float],
) -> None:
    requests: list[httpx.Request] = []

    def _slow_show(request: httpx.Request) -> httpx.Response:
        ollama_probe[0] += 1.0
        return _show_response(request)

    found = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER,
        ["a:1b", "b:1b", "c:1b"],
        transport=_ollama_transport(_slow_show, requests),
    )

    assert set(found) == {"a:1b", "b:1b"}
    read_timeouts = [request.extensions["timeout"]["read"] for request in requests]
    assert read_timeouts == pytest.approx([model_catalog._OLLAMA_SHOW_BUDGET_S, 0.5])


def test_malformed_base_url_never_breaks_the_caller(ollama_probe: list[float]) -> None:
    provider = ResolvedModelProvider(kind="local", family="openai", base_url="http://[::1/v1")

    found = model_catalog.fetch_ollama_model_metadata(
        provider, ["a:1b"], transport=_ollama_transport(_show_response, [])
    )

    assert found == {}


def test_ollama_probe_respects_the_lookup_kill_switch(
    ollama_probe: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", "1")
    requests: list[httpx.Request] = []

    found = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["a:1b"], transport=_ollama_transport(_show_response, requests)
    )

    assert found == {} and requests == []


def test_cached_answers_survive_another_models_failed_probe(ollama_probe: list[float]) -> None:
    def _first_ok_then_timeout(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == "cached:8b":
            return _show_response(request)
        return _time_out(request)

    requests: list[httpx.Request] = []
    transport = _ollama_transport(_first_ok_then_timeout, requests)
    model_catalog.fetch_ollama_model_metadata(_OLLAMA_PROVIDER, ["cached:8b"], transport=transport)
    model_catalog.fetch_ollama_model_metadata(_OLLAMA_PROVIDER, ["slow:8b"], transport=transport)

    during_backoff = model_catalog.fetch_ollama_model_metadata(
        _OLLAMA_PROVIDER, ["cached:8b", "slow:8b"], transport=transport
    )

    assert set(during_backoff) == {"cached:8b"}
    # The backed-off endpoint is not asked again.
    assert len(requests) == 2


def test_each_credential_gets_its_own_cached_answer(ollama_probe: list[float]) -> None:
    requests: list[httpx.Request] = []
    transport = _ollama_transport(_show_response, requests)
    other_key = ResolvedModelProvider(
        kind="local", family="openai", base_url=_OLLAMA_PROVIDER.base_url, api_key="other"
    )

    model_catalog.fetch_ollama_model_metadata(_OLLAMA_PROVIDER, ["a:1b"], transport=transport)
    model_catalog.fetch_ollama_model_metadata(other_key, ["a:1b"], transport=transport)

    assert [request.headers["Authorization"] for request in requests] == [
        "Bearer local",
        "Bearer other",
    ]


def test_auth_command_is_never_run_for_the_probe(ollama_probe: list[float]) -> None:
    requests: list[httpx.Request] = []
    provider = ResolvedModelProvider(
        kind="local",
        family="openai",
        base_url=_OLLAMA_PROVIDER.base_url,
        auth_command="exit 1",
    )

    found = model_catalog.fetch_ollama_model_metadata(
        provider, ["a:1b"], transport=_ollama_transport(_show_response, requests)
    )

    assert "a:1b" in found
    assert "Authorization" not in requests[0].headers


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://localhost:11434/v1", "http://localhost:11434"),
        ("http://localhost:11434/v1/", "http://localhost:11434"),
        ("http://localhost:11434", "http://localhost:11434"),
        ("http://gpu-box.example.test/ollama/v1", "http://gpu-box.example.test/ollama"),
    ],
)
def test_ollama_api_root_strips_only_the_openai_suffix(base_url: str, expected: str) -> None:
    assert model_catalog._ollama_api_root(base_url) == expected
