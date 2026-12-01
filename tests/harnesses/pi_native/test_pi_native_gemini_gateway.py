"""Native Gemini routing for the Pi Databricks gateway."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from omnigent.harnesses.pi_native import credentials
from omnigent.models import model_catalog
from omnigent.models.model_metadata import ModelWireAPI
from omnigent.models.pi_model_compatibility import (
    DatabricksPiSurface,
    databricks_pi_surface_for_model,
)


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
    real_client = httpx.Client
    with patch("httpx.Client", lambda **kwargs: real_client(transport=transport)):
        entries = model_catalog.fetch_databricks_model_service_entries(
            "https://example.test", "token", include_gemini_native=True
        )
    by_id = {entry.id: entry.metadata.wire_apis for entry in entries}
    assert by_id["system.ai.gemini-native"] == {ModelWireAPI.GEMINI_GENERATE_CONTENT}
    assert by_id["system.ai.gemini-dual"] == {
        ModelWireAPI.GEMINI_GENERATE_CONTENT,
        ModelWireAPI.OPENAI_CHAT,
    }
    assert by_id["system.ai.gemini-chat"] == {ModelWireAPI.OPENAI_CHAT}
    assert "system.ai.other" not in by_id
    with patch("httpx.Client", lambda **kwargs: real_client(transport=transport)):
        old_entries = model_catalog.fetch_databricks_model_service_entries(
            "https://example.test", "token"
        )
    assert {entry.id for entry in old_entries} == {
        "system.ai.gemini-dual",
        "system.ai.gemini-chat",
    }
    assert all(entry.metadata.wire_apis == {ModelWireAPI.OPENAI_CHAT} for entry in old_entries)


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
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta"
        },
    )
    providers = config.to_models_config()["providers"]
    native = providers["omnigent-mlflow"]
    assert native["api"] == "google-generative-ai"
    assert native["baseUrl"] == "https://example.test/ai-gateway/gemini/v1beta"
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
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta"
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


def test_gemini_only_provider_rejects_unavailable_mlflow() -> None:
    """A provider with only a Gemini surface cannot register a chat model there."""
    config = credentials.PiProviderConfig(
        provider_id="omnigent",
        base_url="https://example.test/ai-gateway/anthropic",
        api="anthropic-messages",
        model="system.ai.gemini-test",
        api_key="test-token",
        auth_header=True,
        databricks_surfaces={
            DatabricksPiSurface.GEMINI: "https://example.test/ai-gateway/gemini/v1beta"
        },
    )
    additional = {}
    config._register_on_surface(additional, DatabricksPiSurface.GEMINI)
    with pytest.raises(ValueError, match=r"surface.*unavailable"):
        config._register_on_surface(
            additional, DatabricksPiSurface.MLFLOW, {"id": "system.ai.llama-test"}
        )
    config.databricks_surfaces[DatabricksPiSurface.MLFLOW] = (
        "https://example.test/ai-gateway/mlflow/v1"
    )
    config._register_on_surface(
        additional, DatabricksPiSurface.MLFLOW, {"id": "system.ai.llama-test"}
    )
    chat = additional["omnigent-mlflow"]["models"][1]
    assert chat["api"] == "openai-completions"
    assert chat["baseUrl"] == "https://example.test/ai-gateway/mlflow/v1"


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
