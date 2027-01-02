"""Parse Jira issue search pages expanded with changelogs."""

from collections.abc import Mapping
from typing import Any

from omnigent.factory.connection_ids import EVENT_IDS

from .types import Item, PageResult, SourceOccurrence, check_response, timestamp

_ASSIGNEE_CHANGED = EVENT_IDS["jira"]["assignee_changed"]


def issue_source_id(issue: dict[str, Any]) -> str:
    return str(issue["fields"]["project"]["id"])


def browse_url(browse_base_url: str, key: str) -> str:
    """The browse page of the issue *key* on the Jira site *browse_base_url*."""
    return f"{browse_base_url.rstrip('/')}/browse/{key}"


def issue_item(issue: dict[str, Any], *, browse_base_url: str) -> Item:
    fields = issue["fields"]
    return Item(
        title=fields["summary"],
        url=browse_url(browse_base_url, issue["key"]),
        attributes={
            "label": tuple(fields.get("labels", [])),
            "assignee_id": (str(fields["assignee"]["accountId"]),)
            if fields.get("assignee")
            else (),
            "status": (str(fields["status"]["id"]),) if fields.get("status") else (),
        },
    )


def parse_page(
    payload: dict[str, Any],
    *,
    provider_instance: str,
    browse_base_url: str,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
) -> PageResult:
    interruption = check_response(payload, status, headers=headers)
    if interruption is not None:
        return interruption
    occurrences = []
    gap = None
    for issue in payload["issues"]:
        fields = issue["fields"]
        item = issue_item(issue, browse_base_url=browse_base_url)
        common = {
            "provider_instance": provider_instance,
            "source_id": issue_source_id(issue),
            "item_id": str(issue["id"]),
            "title": item.title,
            "url": item.url,
        }
        occurrences.append(
            SourceOccurrence(
                **common,
                provider="jira",
                occurrence_id="created",
                event="issue_created",
                occurred_at=timestamp(fields["created"]),
                attributes=item.attributes,
            )
        )
        changelog = issue.get("changelog")
        if (
            changelog is None
            or changelog.get("startAt", 0) != 0
            or changelog["total"] > min(changelog["maxResults"], len(changelog["histories"]))
        ):
            gap = "incomplete_jira_changelog"
            continue
        for history in changelog["histories"]:
            for change in history["items"]:
                if change.get("fieldId", change.get("field")) == "assignee":
                    occurrences.append(
                        SourceOccurrence(
                            **common,
                            provider="jira",
                            occurrence_id=_ASSIGNEE_CHANGED.ids(
                                str(history["id"]), common["item_id"]
                            ).occurrence,
                            event="assignee_changed",
                            occurred_at=timestamp(history["created"]),
                            attributes={
                                "assignee_id": (str(change["to"]),) if change.get("to") else ()
                            },
                        )
                    )
    cursor = payload.get("nextPageToken")
    if cursor is None and "total" in payload:
        offset = payload.get("startAt", 0) + len(payload["issues"])
        if offset < payload["total"]:
            if not payload["issues"]:
                gap = "empty_jira_page_before_total"
            else:
                cursor = str(offset)
    return PageResult(tuple(occurrences), cursor, gap)
