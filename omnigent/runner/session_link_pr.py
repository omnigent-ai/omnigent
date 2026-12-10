"""Link a session's PR through the authenticated resource API."""

import json
from typing import Any

import httpx

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.session_host import normalize_session_id


async def execute_link_pr_tool(
    args: dict[str, Any], client: httpx.AsyncClient | None, source_id: str | None
) -> str:
    if client is None or source_id is None:
        return json.dumps({"error": "PR linking requires an authenticated runner"})
    try:
        target = normalize_session_id(args.get("session_id", source_id))
    except ValueError:
        return json.dumps({"error": "Provide a valid session_id"})
    url = args.get("url")
    action = args.get("action", "attach")
    if not isinstance(url, str) or not url.strip() or action not in ("attach", "remove"):
        return json.dumps({"error": "Provide a PR url and action attach or remove"})
    requested = False
    try:
        info = await client.get("/v1/info", timeout=30)
        info.raise_for_status()
        if info.json().get("scripted_sessions") is not True:
            return json.dumps(
                {"error": "Scripted session PR linking is unavailable on this server"}
            )
        path = f"/v1/sessions/{target}/resources/github/prs/orchestrated"
        headers = {ORCHESTRATION_SOURCE_HEADER: source_id}
        payload = {"url": url, "action": action}
        requested = True
        # The client's routing transport keys the request by its session's host.
        response = await client.post(path, headers=headers, json=payload, timeout=60)
        if response.is_error:
            if response.status_code >= 500 or response.status_code in (408, 429):
                raise httpx.HTTPError("Missing acknowledgement")
            return json.dumps({"error": "PR link update refused", "detail": response.text[:1000]})
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("Expected PR panel state")
        return json.dumps(_link_summary(result, url, action))
    except (httpx.HTTPError, ValueError):
        if requested:
            return json.dumps(
                {
                    "error": "PR link update could not be confirmed; "
                    "inspect the session's PR panel before retrying"
                }
            )
        return json.dumps(
            {"error": "Could not resolve PR linking capability or target host; no update was sent"}
        )


def _link_summary(result: dict[str, Any], url: str, action: str) -> dict[str, Any]:
    """What the agent needs from the server's answer: the PR, its title and state, the count.

    An older server answers with the whole panel, so this reads only fields both answers have.
    """
    listed = [entry for entry in result.get("prs") or [] if isinstance(entry, dict)]
    if action == "remove":
        return {"unlinked": url, "linked_count": len(listed)}
    linked = (
        result.get("selected_pr_url") if isinstance(result.get("selected_pr_url"), str) else url
    )
    entry = next((entry for entry in listed if entry.get("url") == linked), {})
    raw_pr = result.get("pr")
    pr = raw_pr if isinstance(raw_pr, dict) else {}
    summary = {
        "linked": linked,
        "title": entry.get("title") or pr.get("title"),
        "state": entry.get("state") or pr.get("state"),
        "linked_count": len(listed),
    }
    return {key: value for key, value in summary.items() if value is not None}
