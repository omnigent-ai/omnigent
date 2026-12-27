"""Parse repository-bound issues, pulls and per-pull issue event pages."""

from collections.abc import Mapping, Sequence
from typing import Any

from .types import Item, PageResult, SourceOccurrence, check_response, timestamp


def issue_item(item: dict[str, Any]) -> Item:
    """An issue's or pull's display fields and opening attributes."""
    return Item(
        title=item["title"],
        url=item["html_url"],
        attributes={
            "author_id": (str(item["user"]["id"]),) if item.get("user") else (),
            "label": tuple(str(label["id"]) for label in item.get("labels", [])),
        },
    )


def parse_page(
    *,
    provider_instance: str,
    repository_id: int,
    issues: Sequence[dict[str, Any]] = (),
    pulls: Sequence[dict[str, Any]] = (),
    review_events: Mapping[int, Sequence[dict[str, Any]]] | None = None,
    outstanding_only: bool = False,
    next_cursor: str | None = None,
    status: int = 200,
    headers: Mapping[str, str] | None = None,
    error_body: Mapping[str, Any] | None = None,
) -> PageResult:
    """Repository id and feed binding must be verified by the transport caller."""
    interruption = check_response(error_body or {}, status, headers=headers)
    if interruption is not None:
        return interruption
    if isinstance(repository_id, bool) or not isinstance(repository_id, int) or repository_id <= 0:
        raise ValueError("A numeric repository id is required")
    if outstanding_only and review_events is not None:
        raise ValueError("Choose review history or outstanding snapshot")
    # Issue and pull representations have different database ids for the same number.
    pull_numbers = {item["number"] for item in pulls}
    gap = None
    items = []
    for item in issues:
        if "pull_request" in item:
            if item["number"] not in pull_numbers:
                gap = "missing_pull_representation"
            continue
        items.append((item, False))
    items.extend((item, True) for item in pulls)
    occurrences = []
    for item, is_pull in items:
        item_id = str(item["id"])
        opened = issue_item(item)
        common = {
            "provider_instance": provider_instance,
            "source_id": str(repository_id),
            "item_id": item_id,
            "title": opened.title,
            "url": opened.url,
        }
        occurrences.append(
            SourceOccurrence(
                **common,
                provider="github",
                occurrence_id="opened",
                event="pr_opened" if is_pull else "issue_opened",
                occurred_at=timestamp(item["created_at"]),
                attributes=opened.attributes,
            )
        )
        if not is_pull:
            continue
        if not outstanding_only and (review_events is None or int(item_id) not in review_events):
            gap = "missing_review_history"
        for event in (review_events or {}).get(int(item_id), ()):
            if event["event"] == "review_requested":
                reviewer = event.get("requested_reviewer") or event.get("requested_team")
                reviewer_kind = "user" if event.get("requested_reviewer") else "team"
                occurrences.append(
                    SourceOccurrence(
                        **common,
                        provider="github",
                        occurrence_id=str(event["id"]),
                        event="review_requested",
                        occurred_at=timestamp(event["created_at"]),
                        attributes={
                            "reviewer_id": (f"{reviewer_kind}:{reviewer['id']}",)
                            if reviewer
                            else ()
                        },
                    )
                )
        if outstanding_only:
            reviewers = [("user", reviewer) for reviewer in item.get("requested_reviewers", [])]
            reviewers.extend(("team", team) for team in item.get("requested_teams", []))
            for reviewer_kind, reviewer in reviewers:
                occurrences.append(
                    SourceOccurrence(
                        **common,
                        provider="github",
                        occurrence_id=f"outstanding:{reviewer_kind}:{reviewer['id']}",
                        event="review_requested_outstanding",
                        occurred_at=None,
                        attributes={"reviewer_id": (f"{reviewer_kind}:{reviewer['id']}",)},
                    )
                )
    return PageResult(tuple(occurrences), next_cursor, gap)
