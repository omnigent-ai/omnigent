"""Parse Linear GraphQL issue connections with immutable team and issue ids."""

from collections.abc import Mapping
from typing import Any

from omnigent.factory.connection_ids import EVENT_IDS

from .types import Item, PageResult, SourceOccurrence, check_response, timestamp

_ISSUE_CREATED = EVENT_IDS["linear"]["issue_created"]


def issue_source_id(issue: dict[str, Any]) -> str:
    return str(issue["team"]["id"])


def issue_item(issue: dict[str, Any]) -> Item:
    return Item(
        title=issue["title"],
        url=issue["url"],
        attributes={
            "assignee_id": (issue["assignee"]["id"],) if issue.get("assignee") else (),
            "label": tuple(label["id"] for label in (issue.get("labels") or {}).get("nodes", [])),
        },
    )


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
            source_id=issue_source_id(issue),
            item_id=_ISSUE_CREATED.ids(issue["id"]).item,
            occurrence_id="created",
            event="issue_created",
            occurred_at=timestamp(issue["createdAt"]),
            title=item.title,
            url=item.url,
            attributes=item.attributes,
        )
        for issue in connection["nodes"]
        for item in (issue_item(issue),)
    )
    info = connection["pageInfo"]
    cursor = info.get("endCursor") if info["hasNextPage"] else None
    return PageResult(
        occurrences,
        cursor,
        "missing_linear_cursor" if info["hasNextPage"] and not cursor else None,
    )
