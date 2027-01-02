"""Tests for omnigent.onboarding.providers — catalog loading and queries."""

from __future__ import annotations

import json
import logging
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from omnigent.onboarding import providers as _providers_mod
from omnigent.onboarding.providers import (
    ModelInfo,
    ProviderConfig,
    default_chat_model,
    find_catalog_models,
    get_all_providers,
    get_chat_models,
    get_models,
    get_provider_config,
)

# Minimal catalog fixture that mirrors the real MLflow JSON schema.
# Keyed by provider name; each value is what _fetch_provider_catalog returns
# (the full parsed dict with a "models" key).
_FAKE_CATALOG: dict[str, dict] = {
    "anthropic": {
        "schema_version": "1.0",
        "models": {
            "claude-opus-4-8": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 200000, "max_output": 32000},
                "pricing": {
                    "input_per_million_tokens": 15.0,
                    "output_per_million_tokens": 75.0,
                    "cache_read_per_million_tokens": 1.5,
                    "cache_write_per_million_tokens": 18.75,
                },
            },
            "claude-sonnet-4-6": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 200000, "max_output": 8192},
            },
            "claude-haiku-4-5": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 200000, "max_output": 8192},
            },
            "claude-3-embedding": {
                "mode": "embedding",
                "capabilities": {},
            },
        },
    },
    "openai": {
        "schema_version": "1.0",
        "models": {
            "gpt-5.5-audio-preview-2026-06-01": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 128000, "max_output": 16384},
            },
            "gpt-5.5": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 128000, "max_output": 16384},
            },
            "gpt-4.1": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 128000, "max_output": 16384},
            },
            "gpt-3.5-turbo": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 16385, "max_output": 4096},
            },
        },
    },
    "openrouter": {
        "schema_version": "1.0",
        "models": {
            "openai/gpt-6": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 128000, "max_output": 16384},
            },
            "moonshotai/kimi-k2.6": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 128000, "max_output": 16384},
            },
            "qwen/qwen3-coder": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 262100, "max_output": 262100},
            },
            "qwen/qwen3-coder-plus": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 997952, "max_output": 65536},
            },
        },
    },
    "gemini": {
        "schema_version": "1.0",
        "models": {
            "gemini/gemini-2.5-flash": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 1000000, "max_output": 8192},
            },
        },
    },
    "moonshot": {
        "schema_version": "1.0",
        "models": {
            "kimi-k3": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 262144, "max_output": 32768},
                "pricing": {
                    "input_per_million_tokens": 3.0,
                    "output_per_million_tokens": 15.0,
                    "cache_read_per_million_tokens": 0.3,
                },
            },
            "kimi-k2.7-code": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 262144, "max_output": 32768},
                "pricing": {
                    "input_per_million_tokens": 0.95,
                    "output_per_million_tokens": 4.0,
                    "cache_read_per_million_tokens": 0.19,
                },
            },
        },
    },
    "databricks": {
        "schema_version": "1.0",
        "models": {
            "databricks-kimi-k3": {
                "mode": "chat",
                "capabilities": {"function_calling": True},
                "context_window": {"max_input": 1000000, "max_output": 1048576},
                "pricing": {
                    "input_per_million_tokens": 2.99999,
                    "output_per_million_tokens": 15.00002,
                    "cache_read_per_million_tokens": 0.30002,
                    "cache_write_per_million_tokens": 2.99999,
                },
            },
        },
    },
}

_FAKE_CATALOG["fireworks_ai"] = {
    "schema_version": "1.0",
    "models": {
        "accounts/fireworks/models/deepseek-v4p1-flash": {
            "mode": "chat",
            "capabilities": {"function_calling": True},
            "context_window": {"max_input": 1000000, "max_output": 384000},
            "pricing": {
                "input_per_million_tokens": 0.3,
                "output_per_million_tokens": 1.2,
                "cache_read_per_million_tokens": 0.006,
            },
        },
    },
}

_REAL_FETCH_PROVIDER_CATALOG = _providers_mod._fetch_provider_catalog


@pytest.fixture(autouse=True)
def mock_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch _fetch_provider_catalog to return fixture data without network calls."""
    monkeypatch.setattr(
        _providers_mod,
        "_fetch_provider_catalog",
        lambda provider: _FAKE_CATALOG.get(provider, {}),
    )


@pytest.fixture
def real_catalog_loader(
    mock_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Path:
    """Restore the real loader with an isolated persistent cache root."""
    del mock_catalog
    monkeypatch.setattr(_providers_mod, "_fetch_provider_catalog", _REAL_FETCH_PROVIDER_CATALOG)
    monkeypatch.setattr(_providers_mod, "_catalog_cache_root", lambda: tmp_path)
    monkeypatch.delenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", raising=False)
    monkeypatch.setattr(_providers_mod, "_catalog_download_failed_at", None)
    _providers_mod._catalog_cache.clear()
    return tmp_path


# ── get_all_providers ──────────────────────────────────────


def test_get_all_providers_returns_nonempty_list() -> None:
    """Catalog must contain at least the major providers."""
    providers = get_all_providers()
    # 68 JSON files in the catalog; after normalization and exclusion
    # there should still be many providers.
    assert len(providers) > 40, (
        f"Expected at least 40 providers from the catalog, "
        f"got {len(providers)}. Catalog files may be missing."
    )


def test_get_all_providers_contains_major_providers() -> None:
    """Major providers must appear in the catalog."""
    providers = get_all_providers()
    for expected in ["anthropic", "openai", "gemini", "groq", "deepseek"]:
        assert expected in providers, (
            f"Expected {expected!r} in providers list. "
            f"Catalog file {expected}.json may be missing."
        )


def test_get_all_providers_popular_first() -> None:
    """Popular providers must appear before the rest."""
    from omnigent.onboarding.providers import COMMON_PROVIDERS

    providers = get_all_providers()
    # The first entries should be the popular providers (in order).
    popular_in_list = [p for p in providers if p in COMMON_PROVIDERS]
    expected_popular = [p for p in COMMON_PROVIDERS if p in set(providers)]
    assert popular_in_list[: len(expected_popular)] == expected_popular, (
        f"Popular providers should appear first in COMMON_PROVIDERS order. "
        f"Got: {popular_in_list[: len(expected_popular)]}, "
        f"expected: {expected_popular}"
    )
    # The rest (after popular) should be alphabetically sorted.
    rest = providers[len(expected_popular) :]
    assert rest == sorted(rest), (
        f"Non-popular providers should be alphabetically sorted, but got: {rest[:10]}..."
    )


def test_get_all_providers_excludes_bedrock_converse() -> None:
    """bedrock_converse is a variant that should be excluded."""
    providers = get_all_providers()
    assert "bedrock_converse" not in providers, (
        "bedrock_converse should be excluded (it's a variant of bedrock)."
    )


def test_get_all_providers_consolidates_vertex_ai() -> None:
    """vertex_ai-* variants should be consolidated into vertex_ai."""
    providers = get_all_providers()
    assert "vertex_ai" in providers, (
        "vertex_ai should appear after consolidating vertex_ai-* variants."
    )
    vertex_variants = [p for p in providers if p.startswith("vertex_ai-")]
    assert vertex_variants == [], (
        f"vertex_ai-* variants should be consolidated, but found: {vertex_variants}"
    )


# ── get_models / get_chat_models ─────────────────────────


def test_get_models_anthropic_returns_models() -> None:
    """Anthropic catalog must contain known models."""
    models = get_models("anthropic")
    assert len(models) > 0, "Expected at least one model from the anthropic catalog."
    # Every model should have the provider field set.
    for m in models:
        assert m.provider == "anthropic", (
            f"Model {m.name!r} has provider={m.provider!r}, expected 'anthropic'."
        )


def test_get_models_preserves_context_and_cache_pricing_metadata() -> None:
    """Shared model metadata includes fields needed by sizing and cost callers."""
    model = next(model for model in get_models("anthropic") if model.name == "claude-opus-4-8")

    assert model.max_input_tokens == 200000
    assert model.max_output_tokens == 32000
    assert model.input_price == 15.0
    assert model.output_price == 75.0
    assert model.cache_read_price == 1.5
    assert model.cache_write_price == 18.75


@pytest.mark.parametrize(
    ("model_id", "provider", "name"),
    [
        ("anthropic/claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("qwen/qwen3-coder", "openrouter", "qwen/qwen3-coder"),
        ("qwen3-coder", "openrouter", "qwen/qwen3-coder"),
        ("databricks-claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("databricks/databricks-claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("anthropic.claude-opus-4-8-v1:0", "anthropic", "claude-opus-4-8"),
        ("us.anthropic.claude-opus-4-8-v1:0", "anthropic", "claude-opus-4-8"),
        ("anthropic.claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("kimi-k3", "moonshot", "kimi-k3"),
        ("kimi-k2.7-code", "moonshot", "kimi-k2.7-code"),
        ("moonshot/kimi-k3", "moonshot", "kimi-k3"),
        ("system.ai.kimi-k3", "databricks", "databricks-kimi-k3"),
        ("SYSTEM.AI.KIMI-K3", "databricks", "databricks-kimi-k3"),
        ("system.ai.kimi-k2.7-code", "moonshot", "kimi-k2.7-code"),
        ("my_catalog.my_schema.kimi-k3", "databricks", "databricks-kimi-k3"),
        ("My_Catalog.Default.KIMI-K3", "databricks", "databricks-kimi-k3"),
        ("my_catalog.my_schema.kimi-k2.7-code", "moonshot", "kimi-k2.7-code"),
        ("my_catalog.my_schema.claude-opus-4-8", "anthropic", "claude-opus-4-8"),
        ("system.ai.kimi-k3:0", "databricks", "databricks-kimi-k3"),
        ("system.ai.claude-opus-4-8:0[1m]", "anthropic", "claude-opus-4-8"),
        ("kimi-k3-databricks", "moonshot", "kimi-k3"),
        ("claude-opus-4-8[1m]", "anthropic", "claude-opus-4-8"),
        ("anthropic/claude-opus-4-8[1m]", "anthropic", "claude-opus-4-8"),
        ("databricks-claude-opus-4-8[1m]", "anthropic", "claude-opus-4-8"),
        ("us.anthropic.claude-opus-4-8-v1:0[1m]", "anthropic", "claude-opus-4-8"),
        ("us.anthropic.claude-opus-4-8-v1[1m]:0", "anthropic", "claude-opus-4-8"),
        ("claude-opus-4-8[1m]:0", "anthropic", "claude-opus-4-8"),
        ("claude-opus-4-8-20990101", "anthropic", "claude-opus-4-8"),
    ],
)
def test_find_catalog_models_resolves_provider_and_vendor_namespaces(
    model_id: str,
    provider: str,
    name: str,
) -> None:
    """Catalog lookup uses provider metadata without exact release mappings."""
    matches = find_catalog_models(model_id)

    assert [(match.provider, match.name) for match in matches] == [(provider, name)]


@pytest.mark.parametrize(
    "namespace",
    ["system.ai", "my_catalog.my_schema"],
)
def test_kimi_native_forwarder_ids_price_and_size_from_the_catalog(namespace: str) -> None:
    """The ids the kimi-native forwarder reports resolve through the catalog.

    A Unity Catalog name such as ``system.ai.kimi-k3`` prices at its
    ``databricks-kimi-k3`` serving row; a kimi CLI alias such as
    ``kimi-k3-databricks`` resolves to the Moonshot family row.
    """
    from omnigent.llms.context_window import fetch_model_pricing, find_model_context_window

    databricks = fetch_model_pricing(f"{namespace}.kimi-k3")
    assert databricks is not None
    assert databricks.input_per_token == pytest.approx(2.99999e-6)
    assert databricks.output_per_token == pytest.approx(15.00002e-6)
    assert databricks.cache_read_per_token == pytest.approx(0.30002e-6)
    assert databricks.cache_write_per_token == pytest.approx(2.99999e-6)
    assert find_model_context_window(f"{namespace}.kimi-k3") == 1_000_000

    moonshot = fetch_model_pricing("kimi-k3-databricks")
    assert moonshot is not None
    assert moonshot.input_per_token == pytest.approx(3.0e-6)
    assert moonshot.output_per_token == pytest.approx(15.0e-6)
    assert moonshot.cache_read_per_token == pytest.approx(0.3e-6)
    assert moonshot.cache_write_per_token is None
    assert find_model_context_window("kimi-k3-databricks") == 262_144

    assert fetch_model_pricing(f"{namespace}.no-such-model") is None


@pytest.mark.parametrize("namespace", ["system.ai", "my_catalog.my_schema"])
def test_unity_catalog_id_prefers_its_exact_system_ai_catalog_row(
    namespace: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Unity Catalog id prices at its ``system.ai.`` row, not at the alias row."""
    from omnigent.llms.context_window import fetch_model_pricing

    def _priced(input_price: float) -> dict[str, Any]:
        return {
            "mode": "chat",
            "pricing": {"input_per_million_tokens": input_price, "output_per_million_tokens": 1.0},
        }

    monkeypatch.setitem(
        _FAKE_CATALOG,
        "databricks",
        {
            "schema_version": "1.0",
            "models": {
                "system.ai.gpt-6-2-astra": _priced(8.0),
                "databricks-gpt-6-2-astra": _priced(2.0),
                "system.ai.gpt-6-3-astra": _priced(5.0),
            },
        },
    )

    # Listed only under its ``system.ai.`` key.
    pricing = fetch_model_pricing(f"{namespace}.gpt-6-3-astra")
    assert pricing is not None
    assert pricing.input_per_token == pytest.approx(5.0e-6)

    assert [(m.provider, m.name) for m in find_catalog_models(f"{namespace}.gpt-6-2-astra")] == [
        ("databricks", "system.ai.gpt-6-2-astra")
    ]
    pricing = fetch_model_pricing(f"{namespace}.gpt-6-2-astra")
    assert pricing is not None
    assert pricing.input_per_token == pytest.approx(8.0e-6)


@pytest.mark.parametrize(
    "model_id",
    [
        "claude-opus-4-9",
        "claude-opus-4-20990101",
        "claude-opus-4-9[1m]",
    ],
)
def test_find_catalog_models_family_fallback_does_not_cross_versions(model_id: str) -> None:
    """An unlisted version never borrows a different version's catalog row."""
    assert find_catalog_models(model_id) == []


@pytest.mark.parametrize(
    ("model_id", "expected_names"),
    [
        ("gpt-4o-2024-08-07", ["gpt-4o-2024-08-06"]),
        ("gemini-2.5-pro-preview-05-07", ["gemini-2.5-pro-preview-05-06"]),
        ("claude-sonnet-4-20990101", []),
        ("anthropic/claude-sonnet-4-20990101", []),
        ("gpt-4-20990101", []),
    ],
)
def test_find_catalog_models_family_fallback_handles_dates_and_dotted_versions(
    monkeypatch: pytest.MonkeyPatch,
    model_id: str,
    expected_names: list[str],
) -> None:
    """Hyphenated dates keep the fallback; dotted or concatenated siblings never match."""

    def _catalog(*names: str) -> dict[str, Any]:
        return {"schema_version": "1.0", "models": {name: {"mode": "chat"} for name in names}}

    monkeypatch.setitem(_FAKE_CATALOG, "openai", _catalog("gpt-4o", "gpt-4o-2024-08-06"))
    monkeypatch.setitem(_FAKE_CATALOG, "gemini", _catalog("gemini-2.5-pro-preview-05-06"))
    monkeypatch.setitem(_FAKE_CATALOG, "anthropic", _catalog("claude-sonnet-4.5"))
    monkeypatch.setitem(
        _FAKE_CATALOG, "openrouter", _catalog("anthropic/claude-sonnet-4.5", "openai/gpt-4o")
    )

    assert [match.name for match in find_catalog_models(model_id)] == expected_names


def test_fetch_model_pricing_prices_1m_marker_as_base_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Claude ``[1m]`` id prices like its base model, not a sibling version."""
    from omnigent.llms.context_window import fetch_model_pricing

    def _priced(input_price: float, output_price: float) -> dict[str, Any]:
        return {
            "mode": "chat",
            "pricing": {
                "input_per_million_tokens": input_price,
                "output_per_million_tokens": output_price,
            },
        }

    monkeypatch.setitem(
        _FAKE_CATALOG,
        "anthropic",
        {
            "schema_version": "1.0",
            "models": {
                "claude-sonnet-4-5": _priced(3.0, 15.0),
                "claude-sonnet-4-6": _priced(4.0, 20.0),
            },
        },
    )

    base = fetch_model_pricing("claude-sonnet-4-5")
    assert base is not None
    assert base.input_per_token == pytest.approx(3e-6)
    assert fetch_model_pricing("claude-sonnet-4-5[1m]") == base
    assert fetch_model_pricing("anthropic/claude-sonnet-4-5[1M]") == base
    assert fetch_model_pricing("us.anthropic.claude-sonnet-4-5-v1:0[1m]") == base
    assert fetch_model_pricing("us.anthropic.claude-sonnet-4-5-v1[1m]:0") == base


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("claude-sonnet-4-5[1m]", ("claude-sonnet-4-5", True)),
        (" Claude-Sonnet-4-5[1M] ", ("Claude-Sonnet-4-5", True)),
        ("us.anthropic.claude-sonnet-4-5-v1:0[1m]", ("us.anthropic.claude-sonnet-4-5-v1:0", True)),
        ("us.anthropic.claude-sonnet-4-5-v1[1m]:0", ("us.anthropic.claude-sonnet-4-5-v1:0", True)),
        ("claude-sonnet-4-5[1M]:0", ("claude-sonnet-4-5:0", True)),
        ("claude-sonnet-4-5", ("claude-sonnet-4-5", False)),
        ("gpt-5.4[1m]", ("gpt-5.4[1m]", False)),
        ("gpt-5.4[1m]:0", ("gpt-5.4[1m]:0", False)),
        ("claude-gateway/my-model[1m]", ("claude-gateway/my-model[1m]", False)),
        ("claude-gateway/my-model[1m]:0", ("claude-gateway/my-model[1m]:0", False)),
    ],
)
def test_split_anthropic_1m_context_marker(model_id: str, expected: tuple[str, bool]) -> None:
    """Only a marker on a Claude model name is stripped, preserving its revision."""
    assert _providers_mod.split_anthropic_1m_context_marker(model_id) == expected


def test_find_catalog_models_matches_vendor_namespaced_families() -> None:
    """OpenRouter family fallback preserves the vendor namespace."""
    matches = find_catalog_models("qwen/qwen3-coder-new")

    assert [(match.provider, match.name) for match in matches] == [
        ("openrouter", "qwen/qwen3-coder"),
        ("openrouter", "qwen/qwen3-coder-plus"),
    ]


def test_shared_provider_catalog_caches_success_and_failure(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared TTL cache absorbs repeated lookups, including failures."""
    del real_catalog_loader
    calls: list[str] = []

    def _download(provider: str) -> dict | None:
        calls.append(provider)
        if provider == "anthropic":
            return _FAKE_CATALOG[provider]
        return None

    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", _download)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    assert _REAL_FETCH_PROVIDER_CATALOG("xai") == {}
    assert _REAL_FETCH_PROVIDER_CATALOG("xai") == {}
    assert calls == ["anthropic", "xai"]


def test_provider_catalog_persists_validated_live_result(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A successful live fetch writes source and schema metadata atomically."""
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: 1_000.0)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]

    value = json.loads((real_catalog_loader / "anthropic.json").read_text())
    assert value["cache_schema_version"] == 1
    assert value["catalog_schema_version"] == "1.0"
    assert value["source_url"].endswith("/anthropic.json")
    assert value["fetched_at"] == 1_000.0
    assert value["catalog"] == _FAKE_CATALOG["anthropic"]


def test_provider_catalog_reuses_fresh_disk_without_network(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh validated disk entry wins after the process cache is cleared."""
    now = 2_000.0
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: now)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    _providers_mod._catalog_cache.clear()

    def _unexpected_download(_provider: str) -> None:
        raise AssertionError("fresh disk cache must avoid network discovery")

    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", _unexpected_download)
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: now + 60)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]
    assert (real_catalog_loader / "anthropic.json").is_file()


def test_provider_catalog_uses_stale_disk_only_after_live_failure(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A stale-but-bounded entry is used with observable provenance."""
    fetched_at = 3_000.0
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: fetched_at)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    _providers_mod._catalog_cache.clear()
    monkeypatch.setattr(
        _providers_mod,
        "_catalog_now",
        lambda: fetched_at + _providers_mod._CATALOG_TTL_SECONDS + 1,
    )
    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", lambda _provider: None)

    with caplog.at_level(logging.WARNING, logger=_providers_mod.__name__):
        result = _REAL_FETCH_PROVIDER_CATALOG("anthropic")

    assert result == _FAKE_CATALOG["anthropic"]
    assert "Using stale model catalog cache" in caplog.text
    assert "provider=anthropic" in caplog.text
    assert "source=https://github.com/" in caplog.text
    assert (real_catalog_loader / "anthropic.json").is_file()


def test_provider_catalog_skips_network_briefly_after_unreachable_download(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreachable host costs one timeout, and skipped providers recover after it."""
    del real_catalog_loader
    attempts: list[str] = []
    reachable = False

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(_FAKE_CATALOG["anthropic"]).encode()

    def _urlopen(url: str, timeout: float) -> _Response:
        attempts.append(url)
        if "fireworks_ai" in url:
            raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)
        if not reachable:
            raise TimeoutError("timed out")
        return _Response()

    monkeypatch.setattr(_providers_mod.urllib.request, "urlopen", _urlopen)

    # A missing file for one provider does not stop the others.
    assert _REAL_FETCH_PROVIDER_CATALOG("fireworks_ai") == {}
    assert _REAL_FETCH_PROVIDER_CATALOG("openai") == {}
    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}
    assert len(attempts) == 2

    reachable = True
    monkeypatch.setattr(
        _providers_mod,
        "_catalog_download_failed_at",
        _providers_mod._catalog_now() - _providers_mod._CATALOG_DOWNLOAD_BACKOFF_SECONDS - 1,
    )
    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]
    assert len(attempts) == 3


@pytest.mark.parametrize(
    "unreachable",
    [TimeoutError("timed out"), urllib.error.URLError("unreachable")],
    ids=["timeout", "url-error"],
)
def test_provider_catalog_backoff_serves_eligible_stale_disk_until_expiry(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
    unreachable: Exception,
) -> None:
    """During backoff, bounded stale disk data is served without a download."""
    del real_catalog_loader
    stale_window = _providers_mod._CATALOG_STALE_IF_ERROR_SECONDS
    backoff = _providers_mod._CATALOG_DOWNLOAD_BACKOFF_SECONDS
    clock = 0.0
    attempts: list[str] = []
    reachable = True

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(_FAKE_CATALOG["anthropic"]).encode()

    def _urlopen(url: str, timeout: float) -> _Response:
        attempts.append(url)
        if not reachable:
            raise unreachable
        return _Response()

    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: clock)
    monkeypatch.setattr(_providers_mod.urllib.request, "urlopen", _urlopen)
    # gemini's disk copy will be past the stale window; anthropic's still inside it.
    _REAL_FETCH_PROVIDER_CATALOG("gemini")
    clock = stale_window
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    _providers_mod._catalog_cache.clear()

    clock = stale_window + _providers_mod._CATALOG_TTL_SECONDS + 1
    reachable = False
    assert _REAL_FETCH_PROVIDER_CATALOG("openai") == {}
    started_backoff = clock
    clock = started_backoff + backoff - 1
    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]
    assert _REAL_FETCH_PROVIDER_CATALOG("gemini") == {}
    assert len(attempts) == 3

    clock = started_backoff + backoff
    reachable = True
    assert _REAL_FETCH_PROVIDER_CATALOG("gemini") == _FAKE_CATALOG["anthropic"]
    assert len(attempts) == 4


def test_provider_catalog_rejects_over_age_cache(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry beyond the stale-if-error window never becomes a default."""
    fetched_at = 4_000.0
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: fetched_at)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    _providers_mod._catalog_cache.clear()
    monkeypatch.setattr(
        _providers_mod,
        "_catalog_now",
        lambda: fetched_at + _providers_mod._CATALOG_STALE_IF_ERROR_SECONDS + 1,
    )
    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", lambda _provider: None)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}
    assert (real_catalog_loader / "anthropic.json").is_file()


def test_provider_catalog_repairs_corrupt_cache_from_live_fetch(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unreadable JSON is ignored and replaced by the next valid download."""
    cache_path = real_catalog_loader / "anthropic.json"
    cache_path.write_text("{not-json", encoding="utf-8")
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: 5_000.0)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]
    assert json.loads(cache_path.read_text())["catalog"] == _FAKE_CATALOG["anthropic"]


@pytest.mark.parametrize(
    "metadata_override",
    [
        {"cache_schema_version": 999},
        {"catalog_schema_version": "2.0"},
        {"source_url": "https://catalog.invalid/anthropic.json"},
    ],
    ids=("cache-schema", "catalog-schema", "source-url"),
)
def test_provider_catalog_rejects_incompatible_cache_metadata(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
    metadata_override: dict[str, object],
) -> None:
    """Incompatible wrapper provenance is not used after a live failure."""
    source_url = _providers_mod._catalog_source_url("anthropic")
    value = {
        "cache_schema_version": 1,
        "catalog_schema_version": "1.0",
        "source_url": source_url,
        "fetched_at": 6_000.0,
        "catalog": _FAKE_CATALOG["anthropic"],
    }
    value.update(metadata_override)
    (real_catalog_loader / "anthropic.json").write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: 6_001.0)
    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", lambda _provider: None)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}


@pytest.mark.parametrize("schema_version", ["1", "1.0", "1.1", 1])
def test_provider_catalog_accepts_compatible_schema_versions(schema_version: object) -> None:
    """Compatible major versions tolerate upstream minor and representation changes."""
    catalog = {"schema_version": schema_version, "models": {"model": {}}}

    assert _providers_mod._valid_catalog_payload(catalog)


@pytest.mark.parametrize("schema_version", ["2.0", 2, True, "invalid", "².0", None])
def test_provider_catalog_rejects_incompatible_schema_versions(schema_version: object) -> None:
    """Malformed and unsupported major versions cannot enter the cache."""
    catalog = {"schema_version": schema_version, "models": {"model": {}}}

    assert not _providers_mod._valid_catalog_payload(catalog)


def test_provider_catalog_rejects_empty_model_map() -> None:
    """An empty upstream result cannot replace useful last-known-good data."""
    assert not _providers_mod._valid_catalog_payload({"schema_version": "1.0", "models": {}})


def test_provider_catalog_rejects_incompatible_live_schema(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unsupported upstream schema is neither returned nor persisted."""
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: {"schema_version": "2.0", "models": {"model": {}}},
    )

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}
    assert list(real_catalog_loader.iterdir()) == []


def test_empty_live_catalog_preserves_stale_last_known_good(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transient empty response falls back without overwriting the disk cache."""
    fetched_at = 6_500.0
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: fetched_at)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    cache_path = real_catalog_loader / "anthropic.json"
    original_cache = cache_path.read_text()
    _providers_mod._catalog_cache.clear()
    monkeypatch.setattr(
        _providers_mod,
        "_catalog_now",
        lambda: fetched_at + _providers_mod._CATALOG_TTL_SECONDS + 1,
    )
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: {"schema_version": "1.0", "models": {}},
    )

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == _FAKE_CATALOG["anthropic"]
    assert cache_path.read_text() == original_cache


def test_catalog_source_url_quotes_provider_path_characters() -> None:
    """Provider input cannot inject release-path or query delimiters."""
    url = _providers_mod._catalog_source_url("anthropic/../../asset?download=1")

    assert url.endswith("/anthropic%2F..%2F..%2Fasset%3Fdownload%3D1.json")


def test_disabled_catalog_lookup_bypasses_memory_disk_and_network(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The test isolation switch cannot inherit developer cache state."""
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: 7_000.0)
    monkeypatch.setattr(
        _providers_mod,
        "_download_provider_catalog",
        lambda _provider: _FAKE_CATALOG["anthropic"],
    )
    _REAL_FETCH_PROVIDER_CATALOG("anthropic")
    assert (real_catalog_loader / "anthropic.json").is_file()
    monkeypatch.setenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", "1")

    def _unexpected(*_args: object) -> None:
        raise AssertionError("disabled lookup must bypass every catalog cache tier")

    monkeypatch.setattr(_providers_mod, "_read_disk_catalog", _unexpected)
    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", _unexpected)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}


def test_concurrent_catalog_writes_leave_one_complete_entry(
    real_catalog_loader: Path,
) -> None:
    """Concurrent processes can race without exposing partial JSON."""
    source_url = _providers_mod._catalog_source_url("anthropic")

    def _write(index: int) -> None:
        catalog = {
            "schema_version": "1.0",
            "models": {f"model-{index}": {"mode": "chat"}},
        }
        _providers_mod._write_disk_catalog(
            _providers_mod._DiskCatalogEntry(
                catalog=catalog,
                source_url=source_url,
                fetched_at=float(index),
            ),
            "anthropic",
        )

    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(_write, range(32)))

    entry = _providers_mod._read_disk_catalog("anthropic", source_url)
    assert entry is not None
    assert len(entry.catalog["models"]) == 1
    assert list(real_catalog_loader.iterdir()) == [real_catalog_loader / "anthropic.json"]


def test_provider_catalog_without_live_or_cached_data_fails_empty(
    real_catalog_loader: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh install still fails clearly instead of inventing a model."""
    monkeypatch.setattr(_providers_mod, "_download_provider_catalog", lambda _provider: None)

    assert _REAL_FETCH_PROVIDER_CATALOG("anthropic") == {}
    assert list(real_catalog_loader.iterdir()) == []


def test_get_chat_models_filters_to_chat_mode() -> None:
    """get_chat_models must only return mode='chat' models."""
    chat_models = get_chat_models("anthropic")
    assert len(chat_models) > 0, "Expected at least one chat model from anthropic catalog."
    for m in chat_models:
        assert m.mode == "chat", (
            f"get_chat_models returned model {m.name!r} with mode={m.mode!r}, expected 'chat'."
        )


def test_get_chat_models_sorted_newest_first() -> None:
    """Chat models must be sorted with newer versions before older ones."""
    chat_models = get_chat_models("openai")
    # gpt-5.x models should appear before gpt-4.x models, which
    # should appear before gpt-3.5 models. Check that the first
    # model has a higher version than the last.
    from omnigent.onboarding.providers import _extract_model_version

    first_version = _extract_model_version(chat_models[0].name)
    last_version = _extract_model_version(chat_models[-1].name)
    assert first_version >= last_version, (
        f"Models not sorted newest-first: first model "
        f"{chat_models[0].name!r} (v{first_version}) should have "
        f"version >= last model {chat_models[-1].name!r} (v{last_version})."
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("provider-gpt-5-6", 5.6),
        ("provider-claude-opus-4-8", 4.8),
        ("provider/llama-3.1-instruct", 3.1),
        ("o3", 3.0),
        ("provider-gpt-audio-2025-12-15", 0.0),
        ("provider-gpt-oss-120b", 0.0),
        ("provider-qwen35-122b", 0.0),
    ],
)
def test_extract_model_version_ignores_dates_sizes_and_unknown_families(
    name: str, expected: float
) -> None:
    """Only vendor version tokens influence newest-first ordering."""
    from omnigent.onboarding.providers import _extract_model_version

    assert _extract_model_version(name) == expected


# ── default_chat_model ─────────────────────────────────────


def test_default_chat_model_anthropic_prefers_accessible_tier() -> None:
    """Anthropic selects the newest broadly accessible catalog tier."""
    assert default_chat_model("anthropic") == "claude-sonnet-4-6"


def test_default_chat_model_openai_uses_newest_general_model() -> None:
    """OpenAI selects the newest non-specialty catalog model."""
    default = default_chat_model("openai")
    assert default == "gpt-5.5"
    assert default.startswith("gpt-")
    for token in ("audio", "realtime", "search", "transcribe", "tts", "image"):
        assert token not in default.lower()


def test_default_chat_model_openrouter_prefers_kimi_family() -> None:
    """OpenRouter prefers its broadly-served Kimi family over newer entries."""
    assert default_chat_model("openrouter") == "moonshotai/kimi-k2.6"


def test_default_chat_model_openrouter_requires_kimi_family() -> None:
    """OpenRouter does not silently fall back to a proprietary model."""
    assert default_chat_model("openrouter", allowed_models={"openai/gpt-6"}) is None


def test_default_chat_model_minimax_prefers_flash_then_m3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MiniMax ordinary defaults prefer the Flash rollout and retain M3 fallback."""
    models = [
        ModelInfo(name="MiniMax-M3", provider="minimax", mode="chat"),
        ModelInfo(name="MiniMax-M3.1-Flash", provider="minimax", mode="chat"),
    ]
    monkeypatch.setattr(_providers_mod, "get_chat_models", lambda _provider: models)

    assert default_chat_model("minimax") == "MiniMax-M3.1-Flash"
    assert default_chat_model("minimax", allowed_models={"MiniMax-M3"}) == "MiniMax-M3"


def test_default_chat_model_without_catalog_is_none() -> None:
    """Offline onboarding asks for a model instead of using a source pin."""
    assert default_chat_model("xai") is None


def test_default_chat_model_dynamic_skips_specialty_variants() -> None:
    """The catalog rule drops specialty modalities."""
    from omnigent.onboarding.providers import _SPECIALTY_MODEL_TOKENS

    general = [
        m.name
        for m in get_chat_models("openai")
        if not any(tok in m.name.lower() for tok in _SPECIALTY_MODEL_TOKENS)
    ]
    assert general, "openai catalog should have a general-purpose model"
    # The catalog's raw newest-first top entry IS a specialty model, so the
    # dynamic rule's exclusion genuinely changes the result.
    assert general[0] != get_chat_models("openai")[0].name
    assert general[0].startswith("gpt-")


def test_default_chat_model_limits_dynamic_candidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers can constrain dynamic defaults before policy selection."""
    models = [
        ModelInfo(name="gpt-audio-new", provider="vendor", mode="chat"),
        ModelInfo(name="gpt-new", provider="vendor", mode="chat"),
        ModelInfo(name="gpt-compatible", provider="vendor", mode="chat"),
    ]
    monkeypatch.setattr(_providers_mod, "get_chat_models", lambda _provider: models)

    assert (
        default_chat_model(
            "vendor",
            allowed_models={"gpt-audio-new", "gpt-compatible"},
        )
        == "gpt-compatible"
    )


def test_default_chat_model_unknown_provider_is_none() -> None:
    """An unknown provider yields None (the runtime then fails loud)."""
    assert default_chat_model("nonexistent_provider_xyz") is None


def test_get_models_returns_model_info_dataclass() -> None:
    """Models must be ModelInfo instances with required fields."""
    models = get_models("openai")
    model = models[0]
    assert isinstance(model, ModelInfo), (
        f"Expected ModelInfo instance, got {type(model).__name__}."
    )
    assert model.name, "Model name must not be empty."
    assert model.provider == "openai"


def test_get_models_unknown_provider_returns_empty() -> None:
    """Unknown provider should return an empty list, not raise."""
    models = get_models("nonexistent_provider_xyz")
    assert models == [], f"Expected empty list for unknown provider, got {len(models)} models."


def test_get_models_strips_provider_prefix() -> None:
    """Models with provider/ prefix in their name should be stripped."""
    models = get_models("gemini")
    for m in models:
        assert not m.name.startswith("gemini/"), (
            f"Model name {m.name!r} still has provider prefix — should be stripped."
        )


def test_get_models_excludes_finetuned() -> None:
    """Fine-tuned model variants (ft:*) should be excluded."""
    # Check openai which is most likely to have ft: entries.
    models = get_models("openai")
    ft_models = [m for m in models if m.name.startswith("ft:")]
    assert ft_models == [], (
        f"Fine-tuned models should be excluded, but found: {[m.name for m in ft_models]}"
    )


# ── get_provider_config ──────────────────────────────────


def test_simple_provider_returns_api_key_mode() -> None:
    """Simple providers (openai, anthropic) have a single api_key auth mode."""
    config = get_provider_config("anthropic")
    assert isinstance(config, ProviderConfig)
    assert config.default_mode == "api_key"
    assert len(config.auth_modes) == 1
    mode = config.auth_modes[0]
    assert mode.mode_id == "api_key"
    assert mode.is_default is True
    # Must have at least an api_key field.
    field_names = [f.name for f in mode.fields]
    assert "api_key" in field_names, f"Expected 'api_key' field in auth mode, got {field_names}."


def test_bedrock_has_multiple_auth_modes() -> None:
    """Bedrock should have api_key and access_keys auth modes."""
    config = get_provider_config("bedrock")
    mode_ids = [m.mode_id for m in config.auth_modes]
    assert "api_key" in mode_ids, f"Expected 'api_key' mode for bedrock, got {mode_ids}."
    assert "access_keys" in mode_ids, f"Expected 'access_keys' mode for bedrock, got {mode_ids}."
    assert config.default_mode == "api_key"


def test_azure_requires_api_base_and_version() -> None:
    """Azure auth mode must require api_base and api_version fields."""
    config = get_provider_config("azure")
    mode = config.auth_modes[0]
    field_names = [f.name for f in mode.fields]
    assert "api_key" in field_names
    assert "api_base" in field_names, (
        f"Azure auth must require api_base, got fields: {field_names}."
    )
    assert "api_version" in field_names, (
        f"Azure auth must require api_version, got fields: {field_names}."
    )


def test_auth_fields_have_descriptions() -> None:
    """Every auth field must have a non-empty description."""
    for provider_name in ["anthropic", "bedrock", "azure", "databricks"]:
        config = get_provider_config(provider_name)
        for mode in config.auth_modes:
            for field in mode.fields:
                assert field.description, (
                    f"Auth field {field.name!r} in {provider_name}/{mode.mode_id} "
                    f"has empty description."
                )


def test_unknown_provider_gets_default_api_key_mode() -> None:
    """Providers not in _PROVIDER_AUTH_MODES get a default api_key mode."""
    config = get_provider_config("some_unknown_provider")
    assert config.default_mode == "api_key"
    assert len(config.auth_modes) == 1
    assert config.auth_modes[0].fields[0].name == "api_key"


@pytest.mark.parametrize(
    ("model", "target"),
    [
        ("accounts/fireworks/models/demo", ("fireworks_ai", "accounts/fireworks/models/demo")),
        ("accounts/fireworks/routers/demo", ("fireworks_ai", "accounts/fireworks/routers/demo")),
        (
            "fireworks/accounts/fireworks/models/demo",
            ("fireworks_ai", "accounts/fireworks/models/demo"),
        ),
        (
            "vendor/accounts/fireworks/models/demo",
            ("openrouter", "vendor/accounts/fireworks/models/demo"),
        ),
    ],
)
def test_fireworks_catalog_lookup_scope(model: str, target: tuple[str, str]) -> None:
    assert _providers_mod._catalog_lookup_targets(model)[0] == target


@pytest.mark.parametrize(
    ("model", "unity_catalog"),
    [
        ("my_catalog.my_schema.gpt-6-1-sol", True),
        ("my-catalog.my-schema.gpt-6-1-sol", True),
        ("global.openai.gpt-6.1-sol", False),
        ("us.amazon.nova-pro-v1:0", False),
        ("qwen3.5.1-coder", False),
    ],
)
def test_unity_catalog_lookup_scope(model: str, unity_catalog: bool) -> None:
    """Only ``<catalog>.<schema>.<model>`` names look up a Databricks serving row."""
    providers = {provider for provider, _ in _providers_mod._catalog_lookup_targets(model)}
    assert ("databricks" in providers) is unity_catalog


def test_find_catalog_models_prices_fireworks_gateway_id() -> None:
    matches = find_catalog_models("accounts/fireworks/models/deepseek-v4p1-flash")
    assert len(matches) == 1
    assert matches[0].provider == "fireworks_ai"
    assert matches[0].input_price == pytest.approx(0.3)
    assert matches[0].output_price == pytest.approx(1.2)
