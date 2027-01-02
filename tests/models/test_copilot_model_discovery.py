"""Tests for Copilot SDK ``list_models()`` discovery and model catalog wiring."""

from __future__ import annotations

import sys
import types
from typing import Any

import pytest

from omnigent.models import copilot_model_discovery as cmd
from omnigent.models.model_catalog import (
    ResolvedModelProvider,
    listing_for_provider,
    resolve_model_provider,
)
from omnigent.models.model_metadata import ModelCapability


@pytest.fixture(autouse=True)
def _reset_cache() -> None:
    cmd.clear_copilot_model_cache()


def _install_fake_list_models_sdk(
    monkeypatch: pytest.MonkeyPatch,
    models: list[Any],
    *,
    start_exc: Exception | None = None,
    list_exc: Exception | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {"created": 0, "started": 0, "stopped": 0, "listed": 0, "kwargs": []}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            state["created"] += 1
            state["kwargs"].append(kwargs)

        async def start(self) -> None:
            state["started"] += 1
            if start_exc is not None:
                raise start_exc

        async def list_models(self) -> list[Any]:
            state["listed"] += 1
            if list_exc is not None:
                raise list_exc
            return list(models)

        async def stop(self) -> None:
            state["stopped"] += 1

    class _RuntimeConnection:
        @staticmethod
        def for_spawned_stdio(**kwargs: Any) -> dict[str, Any]:
            return {"transport": "spawned_stdio", **kwargs}

    mod = types.ModuleType("copilot")
    mod.CopilotClient = _FakeClient  # type: ignore[attr-defined]
    mod.RuntimeConnection = _RuntimeConnection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", mod)
    return state


def test_normalize_copilot_model_from_real_sdk_model() -> None:
    copilot = pytest.importorskip("copilot")
    sdk_model = copilot.Model(
        id="gpt-5-mini",
        name="GPT-5 Mini",
        capabilities=copilot.ModelCapabilities(
            limits=copilot.ModelCapabilitiesLimits(
                max_context_window_tokens=200_000,
                max_output_tokens=16_384,
                max_prompt_tokens=180_000,
            ),
            supports=copilot.ModelCapabilitiesSupports(
                vision=True,
                reasoning_effort=True,
                tool_calls=True,
            ),
        ),
        supported_reasoning_efforts=["low", "medium", "high"],
        default_reasoning_effort="medium",
        vendor="openai",
    )

    normalized = cmd.normalize_copilot_model(sdk_model)
    assert normalized is not None
    assert normalized.id == "gpt-5-mini"
    assert normalized.name == "GPT-5 Mini"
    assert normalized.vendor == "openai"
    assert normalized.supported_reasoning_efforts == ("low", "medium", "high")
    assert normalized.default_reasoning_effort == "medium"
    assert normalized.supports_vision is True
    assert normalized.max_context_window_tokens == 200_000
    assert normalized.max_output_tokens == 16_384
    assert normalized.max_prompt_tokens == 180_000

    as_dict = normalized.to_dict()
    assert as_dict["supports_vision"] is True
    assert as_dict["supported_reasoning_efforts"] == ["low", "medium", "high"]
    assert as_dict["limits"] == {
        "max_context_window_tokens": 200_000,
        "max_output_tokens": 16_384,
        "max_prompt_tokens": 180_000,
    }

    meta = normalized.to_model_metadata()
    assert meta.supports(ModelCapability.VISION) is True
    assert meta.supports(ModelCapability.REASONING) is True
    assert meta.supports(ModelCapability.TOOL_USE) is True
    assert meta.context_window == 200_000
    assert meta.max_output_tokens == 16_384
    assert meta.reasoning is not None
    assert meta.reasoning.efforts == frozenset({"low", "medium", "high"})


@pytest.mark.asyncio
async def test_discover_copilot_models_caches_and_stops_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = [
        {
            "id": "claude-sonnet-4.5",
            "name": "Claude Sonnet 4.5",
            "supportedReasoningEfforts": ["low", "high"],
            "capabilities": {
                "supports": {"vision": True, "reasoningEffort": True},
                "limits": {"maxContextWindowTokens": 200_000, "maxOutputTokens": 64_000},
            },
        }
    ]
    state = _install_fake_list_models_sdk(monkeypatch, sample)

    first = await cmd.discover_copilot_models(github_token="gho_test")
    second = await cmd.discover_copilot_models(github_token="gho_test")
    assert len(first) == 1
    assert first == second
    assert first[0].id == "claude-sonnet-4.5"
    assert first[0].supports_vision is True
    assert state["created"] == 1
    assert state["stopped"] == 1

    # Bypassing cache re-queries and still stops client.
    third = await cmd.discover_copilot_models(github_token="gho_test", use_cache=False)
    assert third == first
    assert state["created"] == 2
    assert state["stopped"] == 2


@pytest.mark.asyncio
async def test_discover_copilot_models_graceful_fallback_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = _install_fake_list_models_sdk(
        monkeypatch, [], list_exc=RuntimeError("network unreachable")
    )
    models = await cmd.discover_copilot_models(github_token="gho_test")
    assert models == ()
    assert state["stopped"] == 1


@pytest.mark.asyncio
async def test_discover_copilot_models_sync_works_inside_running_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_list_models_sdk(
        monkeypatch,
        [{"id": "gpt-5-mini", "name": "GPT-5 Mini"}],
    )
    models = cmd.discover_copilot_models_sync(github_token="gho_test")
    assert [m.id for m in models] == ["gpt-5-mini"]


def test_model_catalog_wires_copilot_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = resolve_model_provider(object(), "copilot")
    assert provider.kind == "subscription"
    assert provider.cli == "copilot"

    monkeypatch.setattr(
        cmd,
        "discover_copilot_models_sync",
        lambda **_: (
            cmd.CopilotDiscoveredModel(
                id="claude-sonnet-4.5",
                name="Claude Sonnet 4.5",
                supports_vision=True,
                supported_reasoning_efforts=("low", "high"),
                max_context_window_tokens=200_000,
            ),
        ),
    )
    listing = listing_for_provider(
        ResolvedModelProvider(
            kind="subscription", cli="copilot", detail="GitHub Copilot SDK login"
        )
    )
    assert listing.source == "cli"
    assert listing.verified is True
    assert len(listing.models) == 1
    assert listing.models[0].id == "claude-sonnet-4.5"
    assert listing.models[0].metadata.supports(ModelCapability.VISION) is True
    assert listing.models[0].context_window == 200_000


@pytest.mark.asyncio
async def test_discover_copilot_models_enforces_single_deadline_and_cleans_up_late_ctor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading

    ctor_entered = threading.Event()
    ctor_release = threading.Event()
    stopped = asyncio.Event()
    state: dict[str, int] = {"stopped": 0}

    class _SlowClient:
        def __init__(self, **kwargs: Any) -> None:
            ctor_entered.set()
            ctor_release.wait(timeout=5.0)

        async def start(self) -> None:
            return None

        async def list_models(self) -> list[Any]:
            return [{"id": "late-model", "name": "Late"}]

        async def stop(self) -> None:
            state["stopped"] += 1
            stopped.set()

    class _RuntimeConnection:
        @staticmethod
        def for_spawned_stdio(**kwargs: Any) -> dict[str, Any]:
            return {"transport": "spawned_stdio", **kwargs}

    mod = types.ModuleType("copilot")
    mod.CopilotClient = _SlowClient  # type: ignore[attr-defined]
    mod.RuntimeConnection = _RuntimeConnection  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", mod)

    models = await cmd.discover_copilot_models(
        github_token="gho_test", timeout_s=0.05, use_cache=False
    )
    assert models == ()
    assert ctor_entered.is_set()
    ctor_release.set()
    await asyncio.wait_for(stopped.wait(), timeout=2.0)
    assert state["stopped"] == 1


@pytest.mark.asyncio
async def test_discover_copilot_models_sync_returns_empty_on_timeout_without_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading
    import time

    release = threading.Event()

    async def _slow_discover(**kwargs: Any) -> tuple[cmd.CopilotDiscoveredModel, ...]:
        await asyncio.to_thread(release.wait, 5.0)
        return ()

    monkeypatch.setattr(cmd, "discover_copilot_models", _slow_discover)

    start = time.monotonic()
    result = cmd.discover_copilot_models_sync(github_token="gho_test", timeout_s=-4.95)
    elapsed = time.monotonic() - start
    release.set()
    assert result == ()
    assert elapsed < 1.0


def test_model_catalog_passes_resolved_token_and_skips_github_on_databricks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.models import model_catalog as mc
    from omnigent.onboarding import copilot_auth
    from omnigent.onboarding.provider_config import DATABRICKS_KIND, ProviderEntry
    from omnigent.runtime import workflow

    # 1. Token resolution passes stored config token when env is empty.
    for var in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(copilot_auth, "resolve_copilot_github_token", lambda: "gho_stored_tok")
    monkeypatch.setattr(copilot_auth, "gh_cli_github_token", lambda host=None: None)
    monkeypatch.setattr(copilot_auth, "copilot_github_host", lambda: "acme.ghe.com")

    captured: list[dict[str, Any]] = []

    def _fake_sync(**kwargs: Any) -> tuple[cmd.CopilotDiscoveredModel, ...]:
        captured.append(kwargs)
        return (cmd.CopilotDiscoveredModel(id="gpt-5-mini", name="GPT-5 Mini"),)

    monkeypatch.setattr(cmd, "discover_copilot_models_sync", _fake_sync)
    mc._listing_cache.clear()
    listing = listing_for_provider(
        ResolvedModelProvider(
            kind="subscription", cli="copilot", detail="GitHub Copilot SDK login"
        )
    )
    assert listing.source == "cli"
    assert captured == [{"github_token": "gho_stored_tok", "github_host": "acme.ghe.com"}]

    # 2. Databricks gateway backend routes to Databricks instead of GitHub Copilot SDK.
    fake_spec = types.SimpleNamespace(executor=types.SimpleNamespace())
    monkeypatch.setattr(
        workflow,
        "_copilot_provider",
        lambda _spec: ProviderEntry(name="dbx-gw", kind=DATABRICKS_KIND, profile="corp"),
    )
    dbx_provider = resolve_model_provider(fake_spec, "copilot")
    assert dbx_provider.kind == DATABRICKS_KIND
    assert dbx_provider.profile == "corp"
