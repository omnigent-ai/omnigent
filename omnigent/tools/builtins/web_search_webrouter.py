"""Built-in tool: WebRouter web search.

Uses the `WebRouter <https://github.com/Nimbleway/webrouter>`_ library to run
one search through a chain of search backends, falling back to the next one
when a backend fails or is rate-limited. Good for non-OpenAI models that cannot
use OpenAI's native ``web_search_preview``.

Opt-in only: install the optional extra (``pip install 'omnigent[webrouter]'``)
and set ``search_provider: webrouter``. Keyless by default: with no credentials
in the spec, only WebRouter's keyless backends are used. The router never reads
backend keys from the environment, so the spec stays self-contained.

Configured in the agent spec::

    tools:
      builtins:
        - name: web_search
          search_provider: webrouter
          # max_results: 5            # 1-20 (default 5)
          # Optional: put one keyed backend first in the chain, with its key:
          # webrouter_backend: tavily
          # api_key: ${TAVILY_API_KEY}

See https://docs.webrouter.net
"""

from __future__ import annotations

import logging

# Any: WebRouter's provider_config maps backend names to keyword arguments.
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from web_router import SearchResponse, WebRouter

_logger = logging.getLogger(__name__)

# Default number of results when the spec does not set ``max_results``.
_DEFAULT_MAX_RESULTS: int = 5

#: Characters of snippet text kept per result.
_SNIPPET_MAX_CHARS = 500

_MISSING_EXTRA = (
    "WebRouter web search requires the optional webrouter extra: "
    "pip install 'omnigent[webrouter]'."
)


def _resolve_max_results(config: dict[str, str]) -> int:
    """
    Read ``max_results`` from spec config, clamped to a 1-20 range.

    :param config: Spec-level config; ``max_results`` may be a str or int.
    :returns: A valid result count, or the default on missing/invalid input.
    """
    raw = config.get("max_results")
    if raw is None:
        return _DEFAULT_MAX_RESULTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RESULTS
    return max(1, min(value, 20))


def _provider_config(config: dict[str, str]) -> tuple[dict[str, dict[str, Any]], str | None]:
    """
    Build WebRouter's ``provider_config`` from the spec's credentials only.

    :param config: Spec-level config; reads ``webrouter_backend`` and ``api_key``.
    :returns: ``(provider_config, error)``; ``provider_config`` is empty when the
        spec configures no backend, which leaves the router keyless.
    """
    backend = str(config.get("webrouter_backend") or "").strip().lower()
    api_key = str(config.get("api_key") or "").strip()
    if not backend and not api_key:
        return {}, None
    if not backend:
        return {}, "WebRouter web search needs webrouter_backend to name api_key's backend."
    if not api_key:
        return {}, f"WebRouter web search needs api_key for webrouter_backend {backend!r}."
    return {backend: {"api_key": api_key}}, None


def _build_router(provider_config: dict[str, dict[str, Any]]) -> WebRouter:
    """
    Build a router that takes credentials from the spec only.

    ``use_environment=False`` keeps keys in the process environment out of the
    chain, so a search never uses or bills a key the spec did not configure.

    :param provider_config: Backend credentials from the spec.
    :returns: A new :class:`web_router.WebRouter`.
    """
    from web_router import WebRouter

    return WebRouter(provider_config=provider_config, use_environment=False)


def _search_webrouter(query: str, config: dict[str, str]) -> str:
    """
    Run a WebRouter search and format the results.

    :param query: The search query string.
    :param config: Spec-level config; checks ``webrouter_backend``, ``api_key``
        and ``max_results`` (all optional).
    :returns: Formatted results or an error message.
    """
    provider_config, error = _provider_config(config)
    if error is not None:
        return error
    try:
        from web_router import WebRouterError, available_providers
    except ImportError:
        return _MISSING_EXTRA

    for backend in provider_config:
        if backend == "auto" or backend not in available_providers():
            return f"WebRouter web search error: unknown webrouter_backend {backend!r}."

    max_results = _resolve_max_results(config)
    try:
        with _build_router(provider_config) as router:
            response = router.search(query, max_results=max_results, data_apis=False)
    except WebRouterError as exc:
        _logger.debug("WebRouter search failed", exc_info=True)
        return f"WebRouter search error: {exc}"

    return _format_results(response, max_results)


def _format_results(response: SearchResponse, max_results: int) -> str:
    """
    Format a WebRouter ``SearchResponse`` into numbered title/URL/snippet entries.

    :param response: The normalized search response.
    :param max_results: Maximum number of results to render.
    :returns: Numbered results, or a "no results" message.
    """
    formatted: list[str] = []
    for i, result in enumerate(response.results[:max_results]):
        snippet = " ".join(result.description.split())[:_SNIPPET_MAX_CHARS].strip()
        formatted.append(f"{i + 1}. {result.title}\n   {result.url}\n   {snippet}")
    return "\n\n".join(formatted) if formatted else "No results found."
