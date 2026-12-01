"""Native Gemini routing for the Pi Databricks gateway."""

from __future__ import annotations

import json

from omnigent.harnesses.pi_native import credentials
from omnigent.models import model_catalog
from omnigent.models.model_metadata import ModelWireAPI
from omnigent.models.pi_model_compatibility import (
    DatabricksPiSurface,
    databricks_pi_surface_for_model,
)


def test_pi_catalog_routes_only_advertised_gemini_natively(monkeypatch) -> None:
    """Mix native and chat models under one provider without changing other families."""
    from omnigent.models.model_catalog import ModelEntry
    from omnigent.models.model_metadata import ModelMetadata

    def entry(name: str, *apis: ModelWireAPI) -> ModelEntry:
        return ModelEntry(
            id=name, family="other", metadata=ModelMetadata(wire_apis=frozenset(apis))
        )

    models = [
        entry(
            "system.ai.gemini-native",
            ModelWireAPI.GEMINI_GENERATE_CONTENT,
            ModelWireAPI.OPENAI_CHAT,
        ),
        entry("system.ai.gemini-chat", ModelWireAPI.OPENAI_CHAT),
        entry("system.ai.llama-test", ModelWireAPI.OPENAI_CHAT),
    ]
    monkeypatch.setattr(
        model_catalog, "fetch_databricks_model_service_entries", lambda *_, **__: models
    )
    monkeypatch.setattr(credentials, "enrich_databricks_model_catalog", lambda entries, _: entries)
    monkeypatch.setattr(credentials, "_clamp_entries_to_output_caps", lambda *_: None)
    _, _, _, mlflow = credentials._fetch_pi_model_lists("https://example.test", "token")
    by_id = {entry["id"]: entry for entry in mlflow}
    assert by_id["system.ai.gemini-native"]["api"] == "google-generative-ai"
    assert (
        by_id["system.ai.gemini-native"]["baseUrl"]
        == "https://example.test/ai-gateway/gemini/v1beta"
    )
    assert "api" not in by_id["system.ai.gemini-chat"]
    assert "api" not in by_id["system.ai.llama-test"]


def test_gateway_builder_pairs_native_with_mlflow(monkeypatch) -> None:
    """A resolved workspace provides both surfaces; without one it provides neither."""
    for workspace_url in ("https://example.test", None):
        monkeypatch.setattr(
            credentials, "_databricks_workspace_url_for_gateway", lambda _, url=workspace_url: url
        )
        provider = credentials._databricks_gateway_pi_provider(
            gateway_base_url="https://example.test/ai-gateway/codex/v1",
            model="system.ai.gemini-test",
        )
        surfaces = provider.databricks_surfaces
        assert (DatabricksPiSurface.GEMINI in surfaces) == (workspace_url is not None)
        assert (DatabricksPiSurface.MLFLOW in surfaces) == (workspace_url is not None)


def test_uncataloged_gemini_defaults_to_native_gateway() -> None:
    """Fallback routing registers Gemini at the native endpoint, not chat."""
    assert databricks_pi_surface_for_model("system.ai.gemini-test") is DatabricksPiSurface.GEMINI
    assert databricks_pi_surface_for_model("system.ai.llama-test") is DatabricksPiSurface.MLFLOW
    assert (
        databricks_pi_surface_for_model("databricks-gemini-test")
        is DatabricksPiSurface.COMPLETIONS
    )
    config = credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://example.test/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.gemini-test",
        api_key="test-token",
        auth_header=True,
        databricks_surfaces={
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta",
            DatabricksPiSurface.MLFLOW: "https://example.test/ai-gateway/mlflow/v1",
        },
    )
    providers = config.to_models_config()["providers"]
    native = providers["omnigent-mlflow"]
    assert native["api"] == "openai-completions"
    assert native["baseUrl"] == "https://example.test/ai-gateway/mlflow/v1"
    assert native["models"][0]["api"] == "google-generative-ai"
    assert native["models"][0]["baseUrl"] == "https://example.test/ai-gateway/gemini/v1beta"
    assert native["authHeader"] is True
    assert json.dumps(native).count("system.ai.gemini-test") == 1


def test_uncataloged_gemini_joins_existing_mlflow_provider() -> None:
    """A native model and a chat-only model can share the same provider credential."""
    chat = {"id": "system.ai.llama-test"}
    provider = credentials._databricks_openai_provider(
        "test-token",
        "https://example.test/ai-gateway/mlflow/v1",
        [chat],
        api_type="openai-completions",
    )
    config = credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://example.test/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.gemini-test",
        api_key="test-token",
        auth_header=True,
        additional_providers={"omnigent-mlflow": provider},
        databricks_surfaces={
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta",
            DatabricksPiSurface.MLFLOW: "https://example.test/ai-gateway/mlflow/v1",
        },
    )
    result = config.to_models_config()["providers"]["omnigent-mlflow"]
    assert result["api"] == "openai-completions"
    assert result["models"][0] == chat
    assert result["models"][1]["api"] == "google-generative-ai"
    assert result["models"][1]["baseUrl"] == "https://example.test/ai-gateway/gemini/v1beta"
    assert provider["models"] == [chat]


def test_gemini_fallback_keeps_mlflow_provider_default() -> None:
    """A later chat model must not inherit Gemini's native API."""
    config = credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://example.test/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.gemini-test",
        api_key="test-token",
        auth_header=True,
        databricks_surfaces={
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta",
            DatabricksPiSurface.MLFLOW: "https://example.test/ai-gateway/mlflow/v1",
        },
    )
    additional = {}
    config._register_on_surface(additional, DatabricksPiSurface.GEMINI)
    config._register_on_surface(
        additional, DatabricksPiSurface.MLFLOW, {"id": "system.ai.llama-test"}
    )
    provider = additional["omnigent-mlflow"]
    assert provider["api"] == "openai-completions"
    assert provider["baseUrl"] == "https://example.test/ai-gateway/mlflow/v1"
    assert provider["models"][0]["api"] == "google-generative-ai"
    assert provider["models"][1]["id"] == "system.ai.llama-test"


def test_unlisted_gemini_falls_back_to_available_mlflow() -> None:
    """Retain the prior chat fallback when the native endpoint is unavailable."""
    config = credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://example.test/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.gemini-test",
        api_key="test-token",
        auth_header=True,
        databricks_surfaces={
            DatabricksPiSurface.MLFLOW: "https://example.test/ai-gateway/mlflow/v1"
        },
    )
    assert config._fallback_surface() is DatabricksPiSurface.MLFLOW
    provider = config.to_models_config()["providers"]["omnigent-mlflow"]
    assert provider["api"] == "openai-completions"
    assert provider["baseUrl"] == "https://example.test/ai-gateway/mlflow/v1"
    assert provider["models"][0]["id"] == "system.ai.gemini-test"
