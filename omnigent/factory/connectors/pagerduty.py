"""Parse incident creation independently of current status and alert count."""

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
    occurrences = tuple(
        SourceOccurrence(
            provider="pagerduty",
            provider_instance=provider_instance,
            source_id=incident["service"]["id"],
            item_id=incident["id"],
            occurrence_id="created",
            event="incident_created",
            occurred_at=timestamp(incident["created_at"]),
            title=incident["title"],
            url=incident["html_url"],
            attributes={"status": (incident["status"],)},
        )
        for incident in payload["incidents"]
    )
    more = payload.get("more", False)
    return PageResult(
        occurrences,
        str(payload["offset"] + payload["limit"]) if more else None,
        "empty_incident_page_before_end" if more and not occurrences else None,
    )
