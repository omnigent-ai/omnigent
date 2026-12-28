"""Built-in tool: Context.dev web search.

Uses Context.dev's structured search endpoint (``POST /v1/search``) to return
ranked web results (title, URL, description). Good for non-OpenAI models
(Anthropic, Llama, Databricks-hosted, etc.) that cannot use OpenAI's native
``web_search_preview``.

Context.dev works **without an API key**: with no ``api_key`` in the spec it
calls ``POST /v1/search`` anonymously (up to 10 web results, subject to a daily
keyless quota). Supplying an ``api_key`` sends ``Authorization: Bearer <key>``,
lifting rate limits and allowing up to 100 results.

Configured in the agent spec::

    tools:
      builtins:
        - name: web_search
          search_provider: contextdev
          # api_key is optional — omit it to use the keyless free tier:
          # api_key: ${CONTEXT_DEV_API_KEY}
          # max_results: 5            # 1-10 keyless, 1-100 keyed (default 5)

See https://docs.context.dev/api-reference/web-scraping/search
"""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx

_logger = logging.getLogger(__name__)

_DEFAULT_CONTEXTDEV_URL = "https://api.context.dev"
_DEFAULT_MAX_RESULTS: int = 5
_KEYLESS_MAX_RESULTS: int = 10
_KEYED_MAX_RESULTS: int = 100
_MAX_QUERY_CHARS: int = 500
_SNIPPET_MAX_CHARS: int = 500


def _contextdev_base_url() -> str:
    """Resolve the Context.dev base URL; ``OMNIGENT_CONTEXTDEV_BASE_URL`` overrides for tests."""
    return os.environ.get("OMNIGENT_CONTEXTDEV_BASE_URL", _DEFAULT_CONTEXTDEV_URL).rstrip("/")


def _resolve_max_results(config: dict[str, str], *, has_key: bool) -> int:
    """Read ``max_results`` from spec config, clamped to Context.dev's limits.

    Keyless requests support 1-10 results; keyed requests support 1-100.

    :param config: Spec-level config; ``max_results`` may be a str or int.
    :param has_key: Whether an API key is configured.
    :returns: A valid result count, or the default on missing/invalid input.
    """
    upper = _KEYED_MAX_RESULTS if has_key else _KEYLESS_MAX_RESULTS
    raw = config.get("max_results")
    if raw is None:
        return _DEFAULT_MAX_RESULTS
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return _DEFAULT_MAX_RESULTS
    return max(1, min(value, upper))


def _snippet(item: dict[str, Any]) -> str:
    """Extract and cap a readable snippet from a Context.dev result item."""
    raw = item.get("description")
    if not raw:
        highlights = item.get("highlights")
        if isinstance(highlights, list):
            raw = " ".join(str(part) for part in highlights if part)
    text = str(raw or "")
    return " ".join(text.split())[:_SNIPPET_MAX_CHARS].strip()


def _format_results(data: Any, max_results: int) -> str:
    """Format Context.dev's ``/v1/search`` JSON response into numbered text.

    :param data: Parsed JSON response from Context.dev.
    :param max_results: Maximum number of results to render.
    :returns: Numbered results, or ``"No results found."``.
    """
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list) or not results:
        return "No results found."

    formatted: list[str] = []
    for item in results:
        if len(formatted) >= max_results:
            break
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url:
            continue
        title = " ".join(str(item.get("title") or url).split())
        snippet = _snippet(item)
        formatted.append(f"{len(formatted) + 1}. {title}\n   {url}\n   {snippet}")
    return "\n\n".join(formatted) if formatted else "No results found."


def _search_contextdev(query: str, config: dict[str, str]) -> str:
    """Call Context.dev ``POST /v1/search`` and format the results.

    Keyless by default: when ``api_key`` is omitted, no ``Authorization`` header
    is sent and ``limit`` is capped at 10. With ``api_key``, sends
    ``Authorization: Bearer <api_key>`` and supports up to 100 results.

    :param query: The search query string.
    :param config: Spec-level config; checks optional ``api_key`` and ``max_results``.
    :returns: Formatted results or an error message.
    """
    api_key = (config.get("api_key") or "").strip()
    max_results = _resolve_max_results(config, has_key=bool(api_key))
    trimmed_query = query.strip()[:_MAX_QUERY_CHARS]

    headers: dict[str, str] = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        resp = httpx.post(  # custom-lint: disable=server-call-retry -- fail fast to agent
            f"{_contextdev_base_url()}/v1/search",
            headers=headers,
            json={"query": trimmed_query, "limit": max_results},
            timeout=30.0,
        )
        resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status == 429 and not api_key:
            return (
                "Context.dev search error: HTTP 429 (keyless limit reached). "
                "Add api_key to web_search config or retry later."
            )
        return f"Context.dev search error: HTTP {status}"
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return f"Context.dev search error: {exc}"

    try:
        data = resp.json()
    except ValueError:
        return "Context.dev search error: invalid JSON response"

    return _format_results(data, max_results)
