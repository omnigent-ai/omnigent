"""Parse incident creation independently of current status and alert count."""

from collections.abc import Mapping
from typing import Any

from omnigent.factory.connection_ids import EVENT_IDS

from .types import Item, PageResult, SourceOccurrence, check_response, timestamp

_INCIDENT_CREATED = EVENT_IDS["pagerduty"]["incident_created"]


def incident_source_id(incident: dict[str, Any]) -> str:
    return incident["service"]["id"]


def incident_item(incident: dict[str, Any]) -> Item:
    return Item(
        title=incident["title"],
        url=incident["html_url"],
        attributes={"status": (incident["status"],)},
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
    occurrences = tuple(
        SourceOccurrence(
            provider="pagerduty",
            provider_instance=provider_instance,
            source_id=incident_source_id(incident),
            item_id=_INCIDENT_CREATED.ids(incident["id"]).item,
            occurrence_id="created",
            event="incident_created",
            occurred_at=timestamp(incident["created_at"]),
            title=item.title,
            url=item.url,
            attributes=item.attributes,
        )
        for incident in payload["incidents"]
        for item in (incident_item(incident),)
    )
    more = payload.get("more", False)
    return PageResult(
        occurrences,
        str(payload["offset"] + payload["limit"]) if more else None,
        "empty_incident_page_before_end" if more and not occurrences else None,
    )
