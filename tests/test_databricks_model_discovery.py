"""Tests for live Databricks Claude model discovery."""

from __future__ import annotations

import httpx
import pytest

from omnigent.models.databricks_model_discovery import discover_databricks_claude_catalog

# One-shot stubs for the two discovery endpoints: ``(status, json_payload)``,
# with a ``None`` payload meaning "no body" (a bare error response).
_Stub = tuple[int, object | None]

_UC_EMPTY: _Stub = (200, {"model_services": []})
_UC_DOWN: _Stub = (503, None)
_GATEWAY_EMPTY: _Stub = (200, {"data": []})
_GATEWAY_GONE: _Stub = (404, None)


def _discover(uc: _Stub, gateway: _Stub) -> object:
    """Run discovery against canned UC / legacy-gateway responses."""

    def _handler(request: httpx.Request) -> httpx.Response:
        status, payload = uc if request.url.path.endswith("/model-services") else gateway
        if payload is None:
            return httpx.Response(status, request=request)
        return httpx.Response(status, json=payload, request=request)

    return discover_databricks_claude_catalog(
        "https://workspace.example.com",
        "token",
        transport=httpx.MockTransport(_handler),
    )


def test_model_services_are_paginated_filtered_and_version_sorted() -> None:
    """The UC listing keeps system Claude services and chooses newest versions."""
    requests: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == "Bearer token"
        page_token = request.url.params.get("page_token")
        if page_token is None:
            return httpx.Response(
                200,
                json={
                    "model_services": [
                        {"name": "model-services/system.ai.claude-opus-4-9"},
                        {"name": "model-services/main.ai.claude-opus-99"},
                        {"name": "model-services/system.ai.gpt-5-5"},
                    ],
                    "next_page_token": "next",
                },
            )
        assert page_token == "next"
        return httpx.Response(
            200,
            json={
                "model_services": [
                    {"name": "model-services/system.ai.claude-opus-4-10"},
                    {"name": "model-services/system.ai.claude-sonnet-4-6"},
                    {"name": "model-services/system.ai.claude-sonnet-5"},
                    {"name": "system.ai.claude-haiku-4-5"},
                ]
            },
        )

    families = discover_databricks_claude_catalog(
        "https://workspace.example.com/",
        "token",
        transport=httpx.MockTransport(_handler),
    ).families

    assert families == {
        "opus": "system.ai.claude-opus-4-10",
        "sonnet": "system.ai.claude-sonnet-5",
        "haiku": "system.ai.claude-haiku-4-5",
    }
    # Both UC pages, then the legacy gateway (always consulted so the spelling
    # preference is deterministic).
    assert len(requests) == 3
    assert requests[0].url.params["max_results"] == "1000"
    assert requests[0].url.params["parent"] == "schemas/system.ai"


def test_anthropic_gateway_is_the_legacy_fallback() -> None:
    """A workspace without UC Claude services falls back to ``/v1/models``."""
    paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/model-services"):
            return httpx.Response(
                200,
                json={"model_services": [{"name": "model-services/system.ai.gpt-5-5"}]},
            )
        return httpx.Response(
            200,
            json={
                "data": [
                    {"id": "databricks-claude-opus-4-8"},
                    {"id": "databricks-claude-3-7-sonnet"},
                    {"id": "databricks-claude-3-5-haiku"},
                    {"id": "databricks-claude-sonnet-4-6-anthropic"},
                ]
            },
        )

    families = discover_databricks_claude_catalog(
        "https://workspace.example.com",
        "token",
        transport=httpx.MockTransport(_handler),
    ).families

    assert families == {
        "opus": "system.ai.claude-opus-4-8",
        "sonnet": "system.ai.claude-3-7-sonnet",
        "haiku": "system.ai.claude-3-5-haiku",
    }
    assert paths == [
        "/api/2.1/unity-catalog/model-services",
        "/ai-gateway/anthropic/v1/models",
    ]


@pytest.mark.parametrize(
    ("uc", "gateway", "expected_families", "expected_model_ids"),
    [
        # Two successful empty listings return empty instead of inventing models.
        (_UC_EMPTY, _GATEWAY_EMPTY, {}, ()),
        # A transient model-services failure canonicalizes the legacy catalog.
        (
            _UC_DOWN,
            (200, {"data": [{"id": "databricks-claude-haiku-4-5"}]}),
            {"haiku": "system.ai.claude-haiku-4-5"},
            ("system.ai.claude-haiku-4-5",),
        ),
        # Removed UC services do not revive stale models when legacy 404s.
        (_UC_EMPTY, _GATEWAY_GONE, {}, ()),
        # The family picks drop older generations; the catalog keeps them.
        (
            (
                200,
                {
                    "model_services": [
                        {"name": "model-services/system.ai.claude-opus-5"},
                        {"name": "model-services/system.ai.claude-opus-4-8"},
                        {"name": "model-services/system.ai.claude-sonnet-5"},
                        {"name": "model-services/system.ai.gpt-5-5"},
                    ]
                },
            ),
            _GATEWAY_EMPTY,
            {"opus": "system.ai.claude-opus-5", "sonnet": "system.ai.claude-sonnet-5"},
            (
                "system.ai.claude-sonnet-5",
                "system.ai.claude-opus-5",
                "system.ai.claude-opus-4-8",
            ),
        ),
        # The gateway fallback reports its whole Claude list too.
        (
            _UC_EMPTY,
            (
                200,
                {
                    "data": [
                        {"id": "databricks-claude-opus-5"},
                        {"id": "databricks-claude-opus-4-8"},
                        {"id": "databricks-gpt-5-5"},
                    ]
                },
            ),
            {"opus": "system.ai.claude-opus-5"},
            ("system.ai.claude-opus-5", "system.ai.claude-opus-4-8"),
        ),
        # An authoritative listing with no Claude at all yields an empty
        # catalog, not an error.
        (_UC_EMPTY, (200, {"data": [{"id": "databricks-gpt-5-5"}]}), {}, ()),
    ],
)
def test_discovered_catalog_from_the_two_endpoints(
    uc: _Stub,
    gateway: _Stub,
    expected_families: dict[str, str],
    expected_model_ids: tuple[str, ...],
) -> None:
    catalog = _discover(uc, gateway)
    assert catalog.families == expected_families  # type: ignore[attr-defined]
    assert catalog.model_ids == expected_model_ids  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("uc", "gateway", "exc", "match"),
    [
        # A transient UC outage plus a Claude-less gateway is NOT authoritative.
        # Returning ``{}`` here would make callers treat the workspace as having
        # no Claude models and hard-fail the launch; the primary failure must
        # surface so they fall back to cached models instead.
        (_UC_DOWN, _GATEWAY_EMPTY, httpx.HTTPStatusError, None),
        # Same contract when the gateway answers with only non-Claude routes.
        (_UC_DOWN, (200, {"data": [{"id": "databricks-gpt-5-5"}]}), httpx.HTTPStatusError, None),
        # A total discovery outage is distinct from an authoritative empty list.
        (_UC_DOWN, (503, None), httpx.HTTPStatusError, None),
        # Malformed success payloads cannot be mistaken for removed models.
        (
            (200, ["not", "an", "object"]),
            (200, ["not", "an", "object"]),
            ValueError,
            "must be an object",
        ),
    ],
)
def test_discovery_failures_raise_instead_of_reporting_empty(
    uc: _Stub,
    gateway: _Stub,
    exc: type[Exception],
    match: str | None,
) -> None:
    with pytest.raises(exc, match=match):
        _discover(uc, gateway)


def test_truncated_pagination_warns(caplog: pytest.LogCaptureFixture) -> None:
    """Exhausting the page budget with more pages pending logs a warning."""

    def _handler(request: httpx.Request) -> httpx.Response:
        token = request.url.params.get("page_token", "0")
        return httpx.Response(
            200,
            json={
                "model_services": [{"name": f"model-services/system.ai.claude-opus-{token}"}],
                "next_page_token": str(int(token) + 1),
            },
        )

    with caplog.at_level("WARNING", logger="omnigent.models.databricks_model_discovery"):
        families = discover_databricks_claude_catalog(
            "https://workspace.example.com",
            "token",
            transport=httpx.MockTransport(_handler),
        ).families

    assert families == {"opus": "system.ai.claude-opus-99"}
    assert any("truncated" in record.message for record in caplog.records)


def test_duplicate_spellings_collapse_onto_the_databricks_id() -> None:
    """A workspace serving both spellings names each model one way, every time."""
    catalog = _discover(
        (
            200,
            {
                "model_services": [
                    {"name": "model-services/system.ai.claude-opus-5"},
                    {"name": "model-services/system.ai.claude-opus-4-8"},
                    {"name": "model-services/system.ai.claude-sonnet-5"},
                ]
            },
        ),
        (
            200,
            {
                "data": [
                    {"id": "databricks-claude-opus-5"},
                    {"id": "databricks-claude-opus-4-8"},
                    {"id": "databricks-claude-sonnet-5"},
                ]
            },
        ),
    )
    assert catalog.families == {  # type: ignore[attr-defined]
        "opus": "system.ai.claude-opus-5",
        "sonnet": "system.ai.claude-sonnet-5",
    }
    assert catalog.model_ids == (  # type: ignore[attr-defined]
        "system.ai.claude-sonnet-5",
        "system.ai.claude-opus-5",
        "system.ai.claude-opus-4-8",
    )


def test_a_model_only_unity_catalog_serves_keeps_its_own_spelling() -> None:
    catalog = _discover(
        (200, {"model_services": [{"name": "model-services/system.ai.claude-haiku-4-5"}]}),
        (200, {"data": [{"id": "databricks-claude-opus-5"}]}),
    )
    assert catalog.families == {  # type: ignore[attr-defined]
        "opus": "system.ai.claude-opus-5",
        "haiku": "system.ai.claude-haiku-4-5",
    }


def test_family_shim_warns_and_delegates_to_the_catalog() -> None:
    from omnigent.models.databricks_model_discovery import discover_databricks_claude_models

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = (
            {"model_services": [{"name": "model-services/system.ai.claude-opus-5"}]}
            if request.url.path.endswith("/model-services")
            else {"data": []}
        )
        return httpx.Response(200, json=payload, request=request)

    with pytest.warns(DeprecationWarning, match="v0.10.0"):
        families = discover_databricks_claude_models(
            "https://workspace.example.com",
            "token",
            transport=httpx.MockTransport(_handler),
        )
    assert families == {"opus": "system.ai.claude-opus-5"}


def _uc_models_transport(model_services: list[dict[str, object]]) -> httpx.MockTransport:
    """Return a mock transport serving a single ``schemas/system.ai`` page."""

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["parent"] == "schemas/system.ai"
        return httpx.Response(200, json={"model_services": model_services}, request=request)

    return httpx.MockTransport(_handler)


def _discover_codex(model_services: list[dict[str, object]]) -> tuple[str, ...]:
    """Run codex discovery against a canned ``system.ai`` model-services page."""
    from omnigent.models.databricks_model_discovery import discover_databricks_codex_models

    return discover_databricks_codex_models(
        "https://workspace.example.com",
        "token",
        transport=_uc_models_transport(model_services),
    )


@pytest.mark.parametrize(
    "api_types",
    [None, ["codex/v1/responses"], ["codex/v1/responses", "openai/v1/responses"]],
    ids=["legacy", "codex-route", "both-routes"],
)
def test_discover_codex_models_filters_non_codex_and_ranks_newest_first(
    api_types: list[str] | None,
) -> None:
    """Codex discovery keeps only codex-servable ids, newest generation first.

    The listing says what a workspace *can* serve, not which to launch on:
    versioned GPT ids lead newest-first, then the rest — and non-codex
    families (Claude) are dropped entirely.
    """
    services: list[dict[str, object]] = [
        {"name": "model-services/system.ai.gpt-5-5"},
        {"name": "model-services/system.ai.gpt-5-6-luna"},
        {"name": "model-services/system.ai.gpt-5-6-sol"},
        {"name": "model-services/system.ai.gpt-6-1"},
        {"name": "model-services/system.ai.kimi-k2"},
        {"name": "model-services/system.ai.glm-9"},
        {"name": "model-services/system.ai.claude-opus-5"},
    ]
    if api_types is not None:
        for service in services:
            service["supported_api_types"] = api_types
    servable = _discover_codex(services)

    assert servable == (
        # A newer generation leads; no release-pinned arm outranks it.
        "system.ai.gpt-6-1",
        "system.ai.gpt-5-6-sol",
        "system.ai.gpt-5-6-luna",
        "system.ai.gpt-5-5",
        # Codex-compatible but unversioned, last.
        "system.ai.kimi-k2",
        "system.ai.glm-9",
    )


def test_discover_codex_models_drops_models_without_the_codex_route() -> None:
    """A GPT-named model serving only chat routes cannot run a codex turn."""
    servable = _discover_codex(
        [
            {
                "name": "model-services/system.ai.gpt-oss-120b",
                "supported_api_types": ["mlflow/v1/chat/completions", "mlflow/v1/responses"],
            },
            {
                "name": "model-services/system.ai.gpt-5-5",
                "supported_api_types": ["mlflow/v1/responses", "Codex/v1/Responses"],
            },
            # An empty list or explicit null reports nothing, like a listing that
            # predates the field.
            {"name": "model-services/system.ai.gpt-5-4", "supported_api_types": []},
            {"name": "model-services/system.ai.gpt-5-4-mini", "supported_api_types": None},
            # Values are compared trimmed.
            {
                "name": "model-services/system.ai.gpt-5-6-luna",
                "supported_api_types": [" codex/v1/responses "],
            },
            # A malformed (non-list) value is not a name-based fallback.
            {
                "name": "model-services/system.ai.gpt-6-1",
                "supported_api_types": "codex/v1/responses",
            },
        ]
    )

    assert servable == (
        "system.ai.gpt-5-6-luna",
        "system.ai.gpt-5-5",
        "system.ai.gpt-5-4",
        "system.ai.gpt-5-4-mini",
    )


@pytest.mark.parametrize(
    ("catalog", "expected"),
    [
        pytest.param(
            [
                {"slug": "gpt-daybreak-latest", "priority": 0, "visibility": "hide"},
                {"slug": "gpt-6-astra", "priority": 2, "visibility": "list"},
                {"slug": "gpt-6.1-terra", "priority": 7, "visibility": "list"},
                {"slug": "gpt-6.1-sol", "priority": 1, "visibility": "list"},
                {"slug": "gpt-5.6-sol", "priority": 5, "visibility": "list"},
            ],
            (
                "system.ai.gpt-6-1-sol",
                "system.ai.gpt-5-6-sol",
                "system.ai.gpt-6-1-terra",
                "system.ai.gpt-daybreak-latest",
                "system.ai.glm-5-2",
            ),
            id="codex-priority",
        ),
        pytest.param(
            [],
            (
                "system.ai.gpt-6-1-terra",
                "system.ai.gpt-6-1-sol",
                "system.ai.gpt-5-6-sol",
                "system.ai.gpt-daybreak-latest",
                "system.ai.glm-5-2",
            ),
            id="unreadable-catalog",
        ),
    ],
)
def test_order_by_codex_catalog_follows_codex_priority(
    catalog: list[dict[str, object]], expected: tuple[str, ...]
) -> None:
    """Servable ids follow Codex's visible catalog priority; the rest keep their order."""
    from omnigent.models.databricks_model_discovery import order_by_codex_catalog

    servable = (
        "system.ai.gpt-6-1-terra",
        "system.ai.gpt-6-1-sol",
        "system.ai.gpt-5-6-sol",
        "system.ai.gpt-daybreak-latest",
        "system.ai.glm-5-2",
    )

    assert order_by_codex_catalog(servable, catalog) == expected


def test_discover_codex_models_empty_listing_is_authoritative() -> None:
    """A listing that serves no codex model returns an empty tuple, not an error."""
    assert _discover_codex([{"name": "model-services/system.ai.claude-opus-5"}]) == ()


def test_select_servable_model_matches_legacy_spelling() -> None:
    """A legacy ``databricks-`` or codex-slug request resolves to the served ``system.ai.`` id."""
    from omnigent.models.databricks_model_discovery import select_servable_model

    servable = ("system.ai.gpt-5-6-luna", "system.ai.gpt-5-5")
    assert select_servable_model("databricks-gpt-5-6-luna", servable) == "system.ai.gpt-5-6-luna"
    assert select_servable_model("gpt-5.6-luna", servable) == "system.ai.gpt-5-6-luna"
    # A model the workspace does not serve is left for the caller to pass through.
    assert select_servable_model("databricks-gpt-9-9", servable) is None


def test_select_servable_model_resolves_exact_before_fold_before_leaf() -> None:
    """An explicitly selected service stays itself, whichever fold competes.

    The launch's model argument comes from this selection, so a folded alias
    must never silently replace the id the caller named. An exact
    (case-insensitive) match outranks every folded alias — including an
    earlier id with the SAME folded key, which only the exact tier can tell
    apart — the prefix/dot fold outranks the catalog-leaf fold, and the leaf
    tier never matches two differently-qualified ids against each other.
    """
    from omnigent.models.databricks_model_discovery import select_servable_model

    # An exact match wins over an earlier id with the SAME folded key.
    same_key = ["databricks-glm-5-3", "system.ai.glm-5-3"]
    assert select_servable_model("SYSTEM.AI.GLM-5-3", same_key) == "system.ai.glm-5-3"
    # ... and over an earlier folded alias of the same model listed under a
    # full Unity Catalog name, whichever order the listing carries.
    servable = ["system.ai.glm-5-3", "my_catalog.default.glm-5-3"]
    assert select_servable_model("my_catalog.default.glm-5-3", servable) == (
        "my_catalog.default.glm-5-3"
    )
    assert select_servable_model("my_catalog.default.glm-5-3", list(reversed(servable))) == (
        "my_catalog.default.glm-5-3"
    )
    # Two custom schemas sharing a leaf id stay distinct services.
    schemas = ["alpha.models.glm-5-3", "beta.default.glm-5-3"]
    assert select_servable_model("beta.default.glm-5-3", schemas) == "beta.default.glm-5-3"
    assert select_servable_model("beta.default.glm-5-3", list(reversed(schemas))) == (
        "beta.default.glm-5-3"
    )
    # A request naming an unlisted custom service passes through, unresolved,
    # so the caller sends it untouched and the gateway's own error surfaces
    # instead of a silent substitution.
    assert select_servable_model("beta.default.glm-5-3", ["alpha.models.glm-5-3"]) is None
    # A route-spelled or bare request still folds onto the catalog-qualified
    # id serving that leaf, and a same-service alias outranks a
    # different-catalog leaf.
    custom = ["my_catalog.default.glm-5-3"]
    assert select_servable_model("system.ai.glm-5-3", custom) == "my_catalog.default.glm-5-3"
    assert select_servable_model("glm-5-3", custom) == "my_catalog.default.glm-5-3"
    both = ["beta.default.glm-5-3", "system.ai.glm-5-3"]
    assert select_servable_model("databricks-glm-5-3", both) == "system.ai.glm-5-3"


def test_discover_gemini_models_uses_supported_api_types_with_prefix_fallback() -> None:
    """Gemini discovery honors declared Gemini wire types and falls back on legacy listings."""
    from omnigent.models.databricks_model_discovery import discover_databricks_gemini_models

    model_services: list[dict[str, object]] = [
        # Non-gemini-* Google models advertising native Gemini wire routes.
        {
            "name": "model-services/system.ai.google-model-1",
            "supported_api_types": ["gemini/v1beta/models", "mlflow/v1/chat/completions"],
        },
        {
            "name": "model-services/system.ai.google-model-2",
            "supported_api_types": [" Gemini/v1beta "],
        },
        {
            "name": "model-services/system.ai.google-model-3",
            "supported_api_types": ["gemini"],
        },
        # Gemini-named model serving only OpenAI/MLflow routes must be excluded.
        {
            "name": "model-services/system.ai.gemini-3-1-pro",
            "supported_api_types": ["mlflow/v1/chat/completions", "mlflow/v1/responses"],
        },
        # Legacy entries without supported_api_types fall back to the gemini- prefix.
        {"name": "model-services/system.ai.gemini-2-5-flash"},
        {"name": "model-services/system.ai.gemini-2-5-pro", "supported_api_types": []},
        {"name": "model-services/system.ai.gemini-2-5-lite", "supported_api_types": None},
        {"name": "model-services/system.ai.claude-opus-5"},
        # Malformed non-list supported_api_types is rejected rather than treated as legacy.
        {
            "name": "model-services/system.ai.gemini-9-9",
            "supported_api_types": "gemini/v1beta/models",
        },
    ]

    discovered = discover_databricks_gemini_models(
        "https://workspace.example.com",
        "token",
        transport=_uc_models_transport(model_services),
    )

    assert discovered == (
        "system.ai.gemini-2-5-flash",
        "system.ai.gemini-2-5-lite",
        "system.ai.gemini-2-5-pro",
        "system.ai.google-model-1",
        "system.ai.google-model-2",
        "system.ai.google-model-3",
    )


def test_discovery_sends_workspace_selector_only_when_known() -> None:
    """Listings against a unified host carry the org id; single-workspace ones do not."""
    from omnigent.models.databricks_model_discovery import (
        discover_databricks_claude_catalog,
        discover_databricks_codex_models,
        discover_databricks_gemini_models,
    )

    services = [
        {
            "name": "model-services/system.ai.gemini-3-1-pro",
            "supported_api_types": ["gemini"],
        },
        {
            "name": "model-services/system.ai.gpt-5-6-sol",
            "supported_api_types": ["codex/v1/responses"],
        },
    ]
    headers_seen: list[dict[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        headers_seen.append(dict(request.headers))
        if request.url.path.endswith("/model-services"):
            return httpx.Response(200, json={"model_services": services}, request=request)
        return httpx.Response(200, json={"data": []}, request=request)

    transport = httpx.MockTransport(_handler)
    discovery = (
        discover_databricks_gemini_models,
        discover_databricks_codex_models,
        discover_databricks_claude_catalog,
    )
    expected = (
        ("system.ai.gemini-3-1-pro",),
        ("system.ai.gpt-5-6-sol",),
        None,
    )
    for discover, wanted in zip(discovery, expected, strict=True):
        headers_seen.clear()
        result = discover(
            "https://workspace.example.com",
            "token",
            transport=transport,
            workspace_id="1234567890123456",
        )
        assert headers_seen, "no listing was issued"
        assert all(
            headers.get("x-databricks-org-id") == "1234567890123456" for headers in headers_seen
        )
        if wanted is not None:
            assert result == wanted
        else:
            assert result.families == {} and result.model_ids == ()
        headers_seen.clear()
        discover("https://workspace.example.com", "token", transport=transport)
        assert all(
            "x-databricks-org-id" not in headers and headers.get("authorization") == "Bearer token"
            for headers in headers_seen
        )
