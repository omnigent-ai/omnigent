"""Parse Linear GraphQL issue connections with immutable team and issue ids."""

from collections.abc import Mapping
from typing import Any

from .types import PageResult, SourceOccurrence, check_response, timestamp


def parse_page(
    payload: dict[str, Any],
    *,
    provider_instance: str,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> PageResult:
    interruption = check_response(payload, status, headers=headers)
    if interruption is not None:
        return interruption
    connection = payload["data"]["issues"]
    occurrences = tuple(
        SourceOccurrence(
            provider="linear",
            provider_instance=provider_instance,
            source_id=str(issue["team"]["id"]),
            item_id=issue["id"],
            occurrence_id="created",
            event="issue_created",
            occurred_at=timestamp(issue["createdAt"]),
            title=issue["title"],
            url=issue["url"],
            attributes={
                "assignee_id": (issue["assignee"]["id"],) if issue.get("assignee") else (),
                "label": tuple(
                    label["id"] for label in (issue.get("labels") or {}).get("nodes", [])
                ),
            },
        )
        for issue in connection["nodes"]
    )
    info = connection["pageInfo"]
    cursor = info.get("endCursor") if info["hasNextPage"] else None
    return PageResult(
        occurrences,
        cursor,
        "missing_linear_cursor" if info["hasNextPage"] and not cursor else None,
    )
