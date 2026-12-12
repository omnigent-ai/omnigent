"""``get_models`` reuses its built list only while the provider catalog is unchanged.

Catalog lookups run on server worker threads alongside each other and alongside
catalog refreshes, so these tests pin what callers can rely on: results equal a fresh
build of the catalog the call itself fetched, a refresh or replacement is seen by the
next lookup, concurrent lookups never mix two catalogs, changing a returned list
doesn't reach a later caller, and no production reader changes the shared entries.
"""

from __future__ import annotations

import copy
import dataclasses
import sys
import threading
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any

import cachetools
import pytest

import omnigent.onboarding.providers as _providers_mod
from omnigent.onboarding.providers import (
    ModelInfo,
    default_chat_model,
    find_catalog_models,
    get_chat_models,
    get_models,
)

_REAL_FETCH_PROVIDER_CATALOG = _providers_mod._fetch_provider_catalog


def _entry(window: int, *, price: float | None = None, mode: str = "chat") -> dict[str, Any]:
    entry: dict[str, Any] = {
        "mode": mode,
        "capabilities": {"function_calling": True, "reasoning": window > 200_000},
        "context_window": {"max_input": window, "max_output": window // 8},
    }
    if price is not None:
        entry["pricing"] = {
            "input_per_million_tokens": price,
            "output_per_million_tokens": price * 5,
            "cache_read_per_million_tokens": price / 10,
        }
    return entry


def _catalogs() -> dict[str, dict[str, Any]]:
    return {
        "anthropic": {
            "schema_version": "1.0",
            "models": {
                "claude-opus-4-8": _entry(200_000, price=15.0),
                "claude-sonnet-4-6": _entry(200_000, price=3.0),
                "claude-sonnet-4-6-20260101": _entry(200_000, price=3.0),
                "ft:claude-sonnet-4-6:org": _entry(100_000),
                "claude-3-embedding": _entry(8_000, mode="embedding"),
            },
        },
        "openai": {
            "schema_version": "1.0",
            "models": {
                "gpt-5.5": _entry(400_000, price=1.25),
                "openai/gpt-5.5": _entry(400_000, price=1.25),
                "gpt-4.1": _entry(128_000, price=2.0),
                "gpt-realtime-2026-01-01": _entry(32_000, price=4.0),
            },
        },
        "openrouter": {
            "schema_version": "1.0",
            "models": {
                "qwen/qwen3-coder": _entry(262_100, price=0.4),
                "qwen/qwen3-coder-plus": _entry(997_952, price=1.0),
                "moonshotai/kimi-k2.6": _entry(128_000, price=0.6),
                "acme/coder-pro-7": _entry(654_321, price=3.0),
            },
        },
        "databricks": {
            "schema_version": "1.0",
            "models": {
                "databricks-claude-opus-4-8": _entry(200_000, price=15.0),
                "databricks-gpt-5-5": _entry(400_000, price=1.25),
            },
        },
    }


# Exact, family, provider-qualified, vendor-namespaced, uncataloged and not-found ids.
_LOOKUP_IDS = (
    "claude-opus-4-8",
    "claude-sonnet-4-6-20270101",
    "claude-opus-4-8[1m]",
    "openai/gpt-5.5",
    "gpt-5.5",
    "qwen/qwen3-coder-new",
    "acme/coder-pro-7",
    "databricks-gpt-5-5",
    "databricks-unknown-endpoint",
    "mock-model",
    "anthropic/claude-nope-9",
)
_PROVIDERS = ("anthropic", "openai", "openrouter", "databricks", "nonexistent_provider_xyz")


@pytest.fixture(autouse=True)
def catalogs(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """Serve fixture catalogs through the real loader's seam, with an empty memo."""
    served = _catalogs()
    monkeypatch.setattr(
        _providers_mod, "_fetch_provider_catalog", lambda provider: served.get(provider, {})
    )
    monkeypatch.setattr(_providers_mod, "_built_models", {}, raising=False)
    return served


def _uncached(call: Callable[[], Any]) -> Any:
    """Run *call* the way ``get_models`` runs with nothing reused: a fresh build."""
    getattr(_providers_mod, "_built_models", {}).clear()
    return call()


def _fields(models: list[ModelInfo]) -> list[dict[str, Any]]:
    return [dataclasses.asdict(model) for model in models]


def test_repeated_lookups_match_a_fresh_build() -> None:
    """Cold, repeated and uncached calls agree for every kind of id and provider."""
    for provider in _PROVIDERS:
        expected = _fields(_uncached(partial(get_models, provider)))
        expected_chat = _fields(_uncached(partial(get_chat_models, provider)))
        expected_default = _uncached(partial(default_chat_model, provider))
        for _ in range(3):
            models = get_models(provider)
            assert type(models) is list
            assert _fields(models) == expected, provider
            assert _fields(get_chat_models(provider)) == expected_chat, provider
            assert default_chat_model(provider) == expected_default, provider
    assert get_models("nonexistent_provider_xyz") == []
    for model_id in _LOOKUP_IDS:
        expected = _fields(_uncached(partial(find_catalog_models, model_id)))
        for _ in range(3):
            matches = find_catalog_models(model_id)
            assert type(matches) is list
            assert _fields(matches) == expected, model_id
    assert find_catalog_models("mock-model") == []


def test_repeated_lookups_reuse_the_built_models() -> None:
    """While the catalog object is unchanged, lookups share one build in new lists."""
    first = get_models("openrouter")
    second = get_models("openrouter")
    assert second is not first
    assert all(a is b for a, b in zip(first, second, strict=True))


def test_a_replaced_catalog_is_seen_by_the_next_lookup(
    catalogs: dict[str, dict[str, Any]],
) -> None:
    """Swapping in a new catalog object, even with the same models, rebuilds."""
    before = get_models("openrouter")
    replaced = copy.deepcopy(catalogs["openrouter"])
    replaced["models"]["acme/coder-pro-7"]["context_window"]["max_input"] = 777_777
    catalogs["openrouter"] = replaced
    after = get_models("openrouter")
    assert _fields(after) == _fields(_uncached(lambda: get_models("openrouter")))
    assert find_catalog_models("acme/coder-pro-7")[0].max_input_tokens == 777_777
    assert not any(a is b for a, b in zip(before, after, strict=True))
    catalogs["openrouter"] = copy.deepcopy(replaced)
    assert not any(a is b for a, b in zip(after, get_models("openrouter"), strict=True))


@pytest.fixture
def disk_loader(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[list[float], list[dict[str, Any] | None]]]:
    """The real memory/disk/download loader on a fake clock, with downloads stubbed."""
    clock = [10_000_000.0]
    upstream: list[dict[str, Any] | None] = [None]
    monkeypatch.setattr(_providers_mod, "_fetch_provider_catalog", _REAL_FETCH_PROVIDER_CATALOG)
    monkeypatch.setattr(_providers_mod, "_catalog_cache_root", lambda: tmp_path)
    monkeypatch.setattr(_providers_mod, "_catalog_now", lambda: clock[0])
    monkeypatch.setattr(
        _providers_mod,
        "_catalog_cache",
        cachetools.TTLCache(
            maxsize=64, ttl=_providers_mod._CATALOG_TTL_SECONDS, timer=lambda: clock[0]
        ),
    )
    monkeypatch.setattr(_providers_mod, "_catalog_download_failed_at", None)
    monkeypatch.setattr(
        _providers_mod, "_download_provider_catalog", lambda _provider: copy.deepcopy(upstream[0])
    )
    monkeypatch.delenv("OMNIGENT_DISABLE_CATALOG_LOOKUP", raising=False)
    yield clock, upstream


def _windows(models: list[ModelInfo]) -> dict[str, int | None]:
    return {model.name: model.max_input_tokens for model in models}


def test_catalog_refreshes_are_seen_by_the_next_lookup(
    disk_loader: tuple[list[float], list[dict[str, Any] | None]],
) -> None:
    """Downloads after TTL expiry, a re-read disk entry and the offline fallback all show up."""
    clock, upstream = disk_loader
    first = _catalogs()["openrouter"]
    upstream[0] = first
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 654_321
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 654_321

    # The memory entry expires; the disk copy is now stale, so the loader downloads.
    second = copy.deepcopy(first)
    second["models"]["acme/coder-pro-7"]["context_window"]["max_input"] = 700_000
    upstream[0] = second
    clock[0] += _providers_mod._CATALOG_TTL_SECONDS + 1
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 700_000

    # Another process refreshed the disk cache, and this one's memory entry is dropped.
    third = copy.deepcopy(second)
    third["models"]["acme/coder-pro-7"]["context_window"]["max_input"] = 800_000
    upstream[0] = None
    _providers_mod._write_disk_catalog(
        _providers_mod._DiskCatalogEntry(
            catalog=third,
            source_url=_providers_mod._catalog_source_url("openrouter"),
            fetched_at=clock[0],
        ),
        "openrouter",
    )
    _providers_mod._catalog_cache.clear()
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 800_000

    # Offline after expiry: the stale disk entry is reused, and a later download wins.
    clock[0] += _providers_mod._CATALOG_TTL_SECONDS + 1
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 800_000
    fourth = copy.deepcopy(third)
    fourth["models"]["acme/coder-pro-7"]["context_window"]["max_input"] = 900_000
    upstream[0] = fourth
    clock[0] += _providers_mod._CATALOG_TTL_SECONDS + 1
    assert _windows(get_models("openrouter"))["acme/coder-pro-7"] == 900_000
    assert _fields(get_models("openrouter")) == _fields(
        _uncached(lambda: get_models("openrouter"))
    )


def test_concurrent_lookups_during_refreshes_return_the_catalog_each_call_fetched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Threads racing a refresher each get exactly a build of the catalog they fetched."""
    generations: dict[str, dict[str, Any]] = {}
    for generation in ("a", "b"):
        generations[generation] = {
            "schema_version": "1.0",
            "models": {
                f"{generation}-vendor/model-{index}": _entry(1_000 * (index + 1))
                for index in range(60)
            },
        }
        generations[generation]["generation"] = generation
    current = [copy.deepcopy(generations["a"])]
    fetched = threading.local()

    def fetch(provider: str) -> dict[str, Any]:
        catalog = current[0] if provider == "openrouter" else {}
        if provider == "openrouter":
            fetched.generation = catalog["generation"]
        return catalog

    monkeypatch.setattr(_providers_mod, "_fetch_provider_catalog", fetch)
    expected = {}
    for generation, catalog in generations.items():
        current[0] = catalog
        expected[generation] = _fields(_uncached(lambda: get_models("openrouter")))
    current[0] = copy.deepcopy(generations["a"])
    stop = threading.Event()
    mismatches: list[str] = []
    errors: list[BaseException] = []
    completed: list[int] = []
    seen: set[str] = set()

    def refresh() -> None:
        flip = 0
        while not stop.is_set():
            flip += 1
            current[0] = copy.deepcopy(generations["ab"[flip % 2]])

    def look_up() -> None:
        try:
            for _ in range(300):
                models = get_models("openrouter")
                generation = fetched.generation
                seen.add(generation)
                names = [model.name for model in models]
                if names != [row["name"] for row in expected[generation]]:
                    mismatches.append(f"{generation}: {names[:3]}")
                elif _fields(models) != expected[generation]:
                    mismatches.append(f"{generation}: fields differ")
                completed.append(1)
        except BaseException as exc:
            errors.append(exc)

    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        refresher = threading.Thread(target=refresh)
        workers = [threading.Thread(target=look_up) for _ in range(8)]
        refresher.start()
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
    finally:
        stop.set()
        refresher.join()
        sys.setswitchinterval(interval)
    assert errors == []
    assert mismatches == []
    assert len(completed) == 8 * 300
    assert seen == {"a", "b"}


def test_changing_a_returned_list_does_not_reach_later_lookups() -> None:
    """Appending to, sorting or clearing a returned list leaves the next lookup intact."""
    expected = _fields(_uncached(lambda: get_models("anthropic")))
    models = get_models("anthropic")
    models.append(ModelInfo(name="injected", provider="anthropic"))
    models.sort(key=lambda model: model.name, reverse=True)
    del models[0]
    assert _fields(get_models("anthropic")) == expected
    get_models("anthropic").clear()
    assert _fields(get_models("anthropic")) == expected
    matches = find_catalog_models("claude-opus-4-8")
    matches.clear()
    assert _fields(find_catalog_models("claude-opus-4-8")) == _fields(
        _uncached(lambda: find_catalog_models("claude-opus-4-8"))
    )


def test_catalog_lookup_callers_leave_the_shared_models_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every production reader of catalog models leaves the shared objects as it found them."""
    from omnigent.llms import context_window
    from omnigent.models import model_catalog, pi_model_compatibility
    from omnigent.repl import _repl

    monkeypatch.delenv("AP_CONTEXT_WINDOW_OVERRIDE", raising=False)
    shared = {provider: get_models(provider) for provider in _PROVIDERS}
    snapshot = {provider: copy.deepcopy(_fields(models)) for provider, models in shared.items()}
    callers: list[tuple[str, Callable[[str], object]]] = [
        ("find_catalog_models", find_catalog_models),
        ("find_model_context_window", context_window.find_model_context_window),
        ("get_model_context_window", context_window.get_model_context_window),
        ("fetch_model_pricing", context_window.fetch_model_pricing),
        ("_pi_catalog_metadata", pi_model_compatibility._pi_catalog_metadata),
    ]
    provider_callers: list[tuple[str, Callable[[str], object]]] = [
        ("get_chat_models", get_chat_models),
        ("default_chat_model", default_chat_model),
        ("catalog_model_entries", model_catalog.catalog_model_entries),
    ]
    for name, caller in callers:
        for model_id in _LOOKUP_IDS:
            caller(model_id)
        assert {p: _fields(m) for p, m in shared.items()} == snapshot, name
    for name, caller in provider_callers:
        for provider in _PROVIDERS:
            caller(provider)
        assert {p: _fields(m) for p, m in shared.items()} == snapshot, name
    for model in ("anthropic/claude-opus-4-8", "openai/ghost", "qwen/qwen3.7-plus"):
        _repl._model_validation_warning(model)
    assert {p: _fields(m) for p, m in shared.items()} == snapshot, "_model_validation_warning"
    # The callers read the same objects later lookups return.
    assert all(
        a is b
        for provider in _PROVIDERS
        for a, b in zip(shared[provider], get_models(provider), strict=True)
    )
