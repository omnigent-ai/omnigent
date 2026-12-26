"""Parse Jira issue search pages expanded with changelogs."""

from collections.abc import Mapping
from typing import Any

from .types import PageResult, SourceOccurrence, check_response, timestamp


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
        common = {
            "provider_instance": provider_instance,
            "source_id": str(fields["project"]["id"]),
            "item_id": str(issue["id"]),
            "title": fields["summary"],
            "url": f"{browse_base_url.rstrip('/')}/browse/{issue['key']}",
        }
        attributes = {
            "label": tuple(fields.get("labels", [])),
            "assignee_id": (str(fields["assignee"]["accountId"]),)
            if fields.get("assignee")
            else (),
            "status": (str(fields["status"]["id"]),) if fields.get("status") else (),
        }
        occurrences.append(
            SourceOccurrence(
                **common,
                provider="jira",
                occurrence_id="created",
                event="issue_created",
                occurred_at=timestamp(fields["created"]),
                attributes=attributes,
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
                            occurrence_id=str(history["id"]),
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
