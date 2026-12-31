"""Complete explicit Factory link results using the runner's bound connection."""

from __future__ import annotations

import json
import weakref
from urllib.parse import quote, urlsplit, urlunsplit

import httpx

from omnigent.cli_auth import DATABRICKS_ORG_ID_HEADER
from omnigent.util.server_url import workspace_browser_base

# Managers can be recreated for each call; the authenticated connection owns the cache.
# Session separation prevents sharing bases between users of the same runner client.
_BROWSER_BASES: weakref.WeakKeyDictionary[
    httpx.AsyncClient, dict[tuple[str, str, int, str | None, int], str]
] = weakref.WeakKeyDictionary()


def complete_ticket_url(
    client: httpx.AsyncClient, session_id: str, output: str, *, generation: int
) -> str:
    """Complete an authorized server result without fetching or caching ticket access."""
    unavailable = json.dumps({"ticket_url": None})
    try:
        coordinates = json.loads(output)
    except (ValueError, TypeError):
        return unavailable
    if not isinstance(coordinates, dict):
        return unavailable
    workspace_id = coordinates.get("workspace_id")
    project_id = coordinates.get("project_id")
    number = coordinates.get("number")
    if (
        type(workspace_id) is not int
        or workspace_id <= 0
        or not isinstance(project_id, str)
        or not project_id
        or type(number) is not int
        or not 0 < number < 10**15
    ):
        return unavailable
    selector = client.headers.get(DATABRICKS_ORG_ID_HEADER)
    if selector is not None and selector != str(workspace_id):
        return unavailable
    api_base = str(client.base_url)
    key = (session_id, api_base, workspace_id, selector, generation)
    cache = _BROWSER_BASES.setdefault(client, {})
    base = cache.get(key)
    if base is None:
        base = workspace_browser_base(api_base, workspace_id)
        if base is None:
            return unavailable
        if len(cache) >= 128:
            cache.clear()
        cache[key] = base
    parsed = urlsplit(base)
    path = f"{parsed.path}/projects/{quote(project_id, safe='')}/T-{number}"
    return json.dumps({"ticket_url": urlunsplit(parsed._replace(path=path))})
