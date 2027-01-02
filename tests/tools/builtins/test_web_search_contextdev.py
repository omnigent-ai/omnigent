"""Tests for the Context.dev ``web_search`` backend."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import httpx

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins.web_search import WebSearchTool
from omnigent.tools.builtins.web_search_contextdev import (
    _MAX_QUERY_CHARS,
    _SNIPPET_MAX_CHARS,
    _resolve_max_results,
)


def test_contextdev_keyless_omits_auth_and_formats_results(tool_ctx: ToolContext) -> None:
    """Keyless mode omits ``Authorization`` and renders numbered results."""
    fake_response = MagicMock()
    fake_response.json.return_value = {
        "results": [
            {
                "title": "Context.dev Docs",
                "url": "https://docs.context.dev/keyless",
                "description": "Search the web without an API key.",
                "published_at": "2026-12-01T00:00:00Z",
            },
            {
                "title": "Fallback Title",
                "url": "https://example.com/page",
                "highlights": ["First passage", "Second passage"],
            },
        ],
    }

    tool = WebSearchTool(config={"search_provider": "contextdev"}, llm_provider="anthropic")
    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.return_value = fake_response
        result = tool.invoke(json.dumps({"query": "  context.dev keyless  "}), tool_ctx)

    call_kwargs = mock_post.call_args.kwargs
    assert mock_post.call_args.args[0] == "https://api.context.dev/v1/search"
    assert "Authorization" not in call_kwargs["headers"]
    assert call_kwargs["json"] == {"query": "context.dev keyless", "limit": 5}
    assert "1. Context.dev Docs" in result
    assert "https://docs.context.dev/keyless" in result
    assert "Search the web without an API key." in result
    assert "2. Fallback Title" in result
    assert "First passage Second passage" in result


def test_contextdev_keyed_sends_bearer_and_allows_higher_limit(tool_ctx: ToolContext) -> None:
    """With ``api_key``, sends ``Authorization: Bearer ...`` and allows up to 100 results."""
    fake_response = MagicMock()
    fake_response.json.return_value = {
        "results": [
            {"title": f"R{i}", "url": f"https://example.com/{i}", "description": "desc"}
            for i in range(25)
        ],
    }

    tool = WebSearchTool(
        config={"search_provider": "contextdev", "api_key": "ctx_secret_123", "max_results": "20"},
        llm_provider="anthropic",
    )
    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.return_value = fake_response
        result = tool.invoke(json.dumps({"query": "rust async"}), tool_ctx)

    call_kwargs = mock_post.call_args.kwargs
    assert call_kwargs["headers"]["Authorization"] == "Bearer ctx_secret_123"
    assert call_kwargs["json"]["limit"] == 20
    assert "20. R19" in result
    assert "21. R20" not in result


def test_contextdev_truncates_long_queries_and_snippets(tool_ctx: ToolContext) -> None:
    """Queries are capped at 500 chars and snippets at ``_SNIPPET_MAX_CHARS``."""
    fake_response = MagicMock()
    fake_response.json.return_value = {
        "results": [
            {
                "title": "Long",
                "url": "https://example.com/long",
                "description": "x" * (_SNIPPET_MAX_CHARS + 200),
            }
        ],
    }

    tool = WebSearchTool(config={"search_provider": "contextdev"}, llm_provider="anthropic")
    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.return_value = fake_response
        result = tool.invoke(json.dumps({"query": "q" * (_MAX_QUERY_CHARS + 150)}), tool_ctx)

    sent_query = mock_post.call_args.kwargs["json"]["query"]
    assert len(sent_query) == _MAX_QUERY_CHARS
    snippet_line = result.splitlines()[-1].strip()
    assert len(snippet_line) == _SNIPPET_MAX_CHARS


def test_contextdev_keyless_429_returns_actionable_error(tool_ctx: ToolContext) -> None:
    """A 429 in keyless mode suggests adding ``api_key`` or retrying later."""
    req = httpx.Request("POST", "https://api.context.dev/v1/search")
    resp = httpx.Response(429, request=req)

    tool = WebSearchTool(config={"search_provider": "contextdev"}, llm_provider="anthropic")
    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.return_value.raise_for_status.side_effect = httpx.HTTPStatusError(
            "Too Many Requests",
            request=req,
            response=resp,
        )
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert "HTTP 429" in result
    assert "api_key" in result


def test_contextdev_handles_network_and_json_errors(tool_ctx: ToolContext) -> None:
    """Network timeouts and invalid JSON return readable tool errors."""
    tool = WebSearchTool(config={"search_provider": "contextdev"}, llm_provider="anthropic")

    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.side_effect = httpx.TimeoutException("timed out")
        timeout_result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)
    assert "Context.dev search error" in timeout_result

    bad_json_resp = MagicMock()
    bad_json_resp.json.side_effect = ValueError("bad json")
    with patch("omnigent.tools.builtins.web_search_contextdev.httpx.post") as mock_post:
        mock_post.return_value = bad_json_resp
        json_result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)
    assert "invalid JSON" in json_result


def test_contextdev_max_results_clamped() -> None:
    """``max_results`` clamps to 1-10 keyless and 1-100 keyed."""
    assert _resolve_max_results({}, has_key=False) == 5
    assert _resolve_max_results({"max_results": "0"}, has_key=False) == 1
    assert _resolve_max_results({"max_results": "50"}, has_key=False) == 10
    assert _resolve_max_results({"max_results": "50"}, has_key=True) == 50
    assert _resolve_max_results({"max_results": "500"}, has_key=True) == 100
    assert _resolve_max_results({"max_results": "abc"}, has_key=True) == 5
