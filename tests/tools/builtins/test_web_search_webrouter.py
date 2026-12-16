"""Tests for the opt-in WebRouter ``web_search`` backend (needs the ``webrouter`` extra)."""

from __future__ import annotations

import json
import sys
from unittest.mock import patch

import pytest

pytest.importorskip("web_router")

from web_router import ConfigurationError, SearchResponse, SearchResult, WebRouter

from omnigent.tools.base import ToolContext
from omnigent.tools.builtins import web_search_webrouter
from omnigent.tools.builtins.web_search import WebSearchTool
from omnigent.tools.builtins.web_search_webrouter import (
    _resolve_max_results as _resolve_max_results_webrouter,
)


def _webrouter_response(count: int) -> SearchResponse:
    """A WebRouter ``SearchResponse`` holding ``count`` numbered results."""
    return SearchResponse(
        provider="keenable",
        query="test",
        results=[
            SearchResult(
                url=f"https://example.com/{i}", title=f"R{i}", description=f"Snippet  {i}\n"
            )
            for i in range(count)
        ],
    )


def test_webrouter_backend_via_spec_config(tool_ctx: ToolContext) -> None:
    """
    With search_provider=webrouter, the tool runs one WebRouter search and
    renders numbered title/URL/snippet entries, capped at ``max_results``.
    """
    tool = WebSearchTool(
        config={"search_provider": "webrouter", "max_results": "2"},
        llm_provider="anthropic",
    )
    with patch.object(WebRouter, "search", return_value=_webrouter_response(4)) as mock_search:
        result = tool.invoke(json.dumps({"query": "webrouter"}), tool_ctx)

    assert result == (
        "1. R0\n   https://example.com/0\n   Snippet 0\n\n"
        "2. R1\n   https://example.com/1\n   Snippet 1"
    )
    assert mock_search.call_args.args == ("webrouter",)
    assert mock_search.call_args.kwargs == {"max_results": 2, "data_apis": False}


def test_webrouter_keyless_by_default(tool_ctx: ToolContext) -> None:
    """Without credentials the router gets no backend keys and no environment access."""
    tool = WebSearchTool(config={"search_provider": "webrouter"}, llm_provider="anthropic")
    with (
        patch(
            "omnigent.tools.builtins.web_search_webrouter._build_router",
            wraps=web_search_webrouter._build_router,
        ) as mock_build,
        patch.object(WebRouter, "search", return_value=_webrouter_response(1)),
    ):
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    mock_build.assert_called_once_with({})
    assert result.startswith("1. R0")


def test_webrouter_forwards_only_spec_credentials(tool_ctx: ToolContext) -> None:
    """``webrouter_backend`` + ``api_key`` reach WebRouter as that backend's key."""
    tool = WebSearchTool(
        config={
            "search_provider": "webrouter",
            "webrouter_backend": "Tavily",
            "api_key": "spec-tavily",
        },
        llm_provider="anthropic",
    )
    with (
        patch(
            "omnigent.tools.builtins.web_search_webrouter._build_router",
            wraps=web_search_webrouter._build_router,
        ) as mock_build,
        patch.object(WebRouter, "search", return_value=_webrouter_response(1)),
    ):
        tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    mock_build.assert_called_once_with({"tavily": {"api_key": "spec-tavily"}})


def test_webrouter_router_ignores_environment_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The router never reads backend keys from the environment: a backend keyed
    only there is refused before any request is sent.
    """
    monkeypatch.setenv("TAVILY_API_KEY", "env-only-key")
    with web_search_webrouter._build_router({}) as router:
        assert router.use_environment is False
        with pytest.raises(ConfigurationError):
            router.search("test", provider="tavily")


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        ({"api_key": "k"}, "needs webrouter_backend"),
        ({"webrouter_backend": "tavily"}, "needs api_key"),
    ],
)
def test_webrouter_incomplete_credentials_return_error(
    tool_ctx: ToolContext, config: dict[str, str], expected: str
) -> None:
    """A key without its backend, or a backend without its key, is refused up front."""
    tool = WebSearchTool(
        config={"search_provider": "webrouter", **config}, llm_provider="anthropic"
    )
    with patch.object(WebRouter, "search") as mock_search:
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert expected in result
    mock_search.assert_not_called()


def test_webrouter_error_returns_error_string(tool_ctx: ToolContext) -> None:
    """A WebRouter error is returned as a readable string, not raised."""
    tool = WebSearchTool(config={"search_provider": "webrouter"}, llm_provider="anthropic")
    with patch.object(WebRouter, "search", side_effect=ConfigurationError("every backend failed")):
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert result == "WebRouter search error: every backend failed"


def test_webrouter_unknown_backend_returns_error_string(tool_ctx: ToolContext) -> None:
    """An unknown ``webrouter_backend`` name is refused before any search runs."""
    tool = WebSearchTool(
        config={"search_provider": "webrouter", "webrouter_backend": "nope", "api_key": "k"},
        llm_provider="anthropic",
    )
    with patch.object(WebRouter, "search") as mock_search:
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert result == "WebRouter web search error: unknown webrouter_backend 'nope'."
    mock_search.assert_not_called()


def test_webrouter_empty_results_returns_no_results(tool_ctx: ToolContext) -> None:
    """An empty result list yields the 'No results found.' message."""
    tool = WebSearchTool(config={"search_provider": "webrouter"}, llm_provider="anthropic")
    with patch.object(WebRouter, "search", return_value=_webrouter_response(0)):
        result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert result == "No results found."


def test_webrouter_missing_extra_returns_install_hint(
    tool_ctx: ToolContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the optional extra installed, the tool names the extra to install."""
    monkeypatch.setitem(sys.modules, "web_router", None)
    tool = WebSearchTool(config={"search_provider": "webrouter"}, llm_provider="anthropic")
    result = tool.invoke(json.dumps({"query": "test"}), tool_ctx)

    assert "omnigent[webrouter]" in result


def test_webrouter_max_results_clamped() -> None:
    """``max_results`` is coerced + clamped to a 1-20 range; junk → default."""
    assert _resolve_max_results_webrouter({}) == 5
    assert _resolve_max_results_webrouter({"max_results": "0"}) == 1
    assert _resolve_max_results_webrouter({"max_results": "500"}) == 20
    assert _resolve_max_results_webrouter({"max_results": "abc"}) == 5
