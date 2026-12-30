"""Pure provider payload contracts and explicit checkpoint decisions."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Literal

from omnigent.util.http_retry import is_rate_limited

RuleProvider = Literal["jira", "linear", "github", "pagerduty"]
#: Providers whose item numbers are unique only within their source, as GitHub's per repository.
SOURCE_SCOPED_ITEM_IDS: frozenset[str] = frozenset({"github"})


@dataclass(frozen=True)
class Capability:
    history_available: bool
    label: str
    # Attribute keys the event's parser emits with event-time meaning. Creation events
    # omit poll-time status, assignee and label, which cannot show creation-time state.
    filters: frozenset[str] = frozenset()


CAPABILITIES: dict[RuleProvider, dict[str, Capability]] = {
    "jira": {
        "issue_created": Capability(True, "Visible issue creation"),
        "assignee_changed": Capability(
            True, "Complete issue changelog required", frozenset({"assignee_id"})
        ),
    },
    "linear": {"issue_created": Capability(True, "Visible team issue creation")},
    "github": {
        "issue_opened": Capability(True, "Visible issue creation", frozenset({"author_id"})),
        "pr_opened": Capability(True, "Visible pull request creation", frozenset({"author_id"})),
        "review_requested": Capability(
            True, "Review request event history required", frozenset({"reviewer_id"})
        ),
        "review_requested_outstanding": Capability(
            False, "Outstanding review requests only", frozenset({"reviewer_id"})
        ),
    },
    "pagerduty": {"incident_created": Capability(True, "Incident creation, all statuses")},
}


@dataclass(frozen=True)
class WatchSpec:
    provider: RuleProvider
    provider_instance: str
    source_ids: frozenset[str]
    events: frozenset[str]
    filters: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        capabilities = CAPABILITIES[self.provider]
        if not self.events <= capabilities.keys():
            raise ValueError("Unsupported event")
        # Every selected event must support every filter; an empty selection supports none.
        if self.filters and not (
            self.events
            and all(self.filters.keys() <= capabilities[event].filters for event in self.events)
        ):
            raise ValueError(
                "Unsupported filter for the selected events; "
                "resolve account-relative filters at setup"
            )


@dataclass(frozen=True)
class SourceOccurrence:
    provider: RuleProvider
    provider_instance: str
    source_id: str
    item_id: str
    occurrence_id: str
    event: str
    occurred_at: datetime | None
    title: str
    url: str
    attributes: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def identity(self) -> tuple[str, ...]:
        return (
            self.provider,
            self.provider_instance,
            *((self.source_id,) if self.provider in SOURCE_SCOPED_ITEM_IDS else ()),
            self.item_id,
            self.event,
            self.occurrence_id,
        )


@dataclass(frozen=True)
class Item:
    """One item's display fields and stable-id attributes, all untrusted provider text."""

    title: str = field(repr=False)
    url: str = field(repr=False)
    attributes: Mapping[str, tuple[str, ...]] = field(default_factory=dict, repr=False)


class CheckpointState(Enum):
    COMPLETE = "complete"


#: Why a page left a hole in the source's history that retrying can't fill.
COVERAGE_GAP_REASONS = frozenset({"cursor_expired", "late_occurrence", "oversized_occurrence"})
#: Why a page must be fetched again before its checkpoint can advance.
RETRY_REASONS = frozenset({"delayed_indexing", "rate_limited", "provider_unavailable"})


@dataclass(frozen=True)
class PageResult:
    occurrences: tuple[SourceOccurrence, ...] = ()
    next_cursor: str | None = None
    coverage_gap: str | None = None
    retry_reason: str | None = None

    def confirmed_cursor(
        self, previous_cursor: str | CheckpointState | None, *, durably_accepted: bool
    ) -> str | CheckpointState | None:
        """Failed or incomplete pages cannot advance an accepted checkpoint."""
        if not durably_accepted or self.coverage_gap or self.retry_reason:
            return previous_cursor
        return self.next_cursor if self.next_cursor is not None else CheckpointState.COMPLETE


class ScopeDeniedError(PermissionError):
    """The provider refused access; this is not an empty authorized scope."""


class ProviderResponseError(RuntimeError):
    """The provider returned an error unrelated to scope denial."""


#: How :func:`classify_response` reads a provider's answer.
ResponseClass = Literal["ok", "rate_limited", "denied", "not_found", "unavailable", "failed"]


def classify_response(
    payload: Any, status: int, *, headers: Mapping[str, str] | None = None
) -> ResponseClass:
    """Read an HTTP status, then a 2xx GraphQL body's error codes, as one outcome."""
    message = str(payload.get("message", "")) if isinstance(payload, Mapping) else ""
    if is_rate_limited(status, headers or {}, message=message):
        return "rate_limited"
    if status in (401, 403):
        return "denied"
    if status == 404:
        return "not_found"
    if status >= 500:
        return "unavailable"
    if status >= 400:
        return "failed"
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not errors:
        return "ok"
    codes = {
        str(error.get("extensions", {}).get("code", error.get("type", ""))).upper()
        for error in errors
    }
    if "FORBIDDEN" in codes:
        return "denied"
    if codes & {"NOT_FOUND", "NOTFOUND"}:
        return "not_found"
    if codes & {"RATELIMITED", "RATE_LIMITED"}:
        return "rate_limited"
    if codes & {"INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE"}:
        return "unavailable"
    return "failed"


def check_response(
    payload: Any, status: int, *, headers: Mapping[str, str] | None = None
) -> PageResult | None:
    outcome = classify_response(payload, status, headers=headers)
    graphql = "GraphQL " if status < 400 else ""
    if outcome == "rate_limited":
        return interrupted_page("rate_limited")
    if outcome in ("denied", "not_found"):
        raise ScopeDeniedError(f"Provider {graphql}scope is unavailable or denied")
    if outcome == "unavailable":
        return PageResult(retry_reason="provider_unavailable")
    if outcome == "failed":
        raise ProviderResponseError(
            "Provider GraphQL response contains errors"
            if graphql
            else f"Provider response failed: {status}"
        )
    return None


def timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Provider timestamps must include a timezone")
    return result


def matching_occurrences(
    watch: WatchSpec, occurrences: Iterable[SourceOccurrence]
) -> tuple[SourceOccurrence, ...]:
    return tuple(
        item
        for item in occurrences
        if (
            item.provider == watch.provider
            and item.provider_instance == watch.provider_instance
            and item.source_id in watch.source_ids
            and item.event in watch.events
            and all(value in item.attributes.get(key, ()) for key, value in watch.filters.items())
        )
    )


def unseen_occurrences(
    occurrences: Iterable[SourceOccurrence], accepted: frozenset[tuple[str, ...]]
) -> tuple[SourceOccurrence, ...]:
    """Deduplicate against durable identities without mutating caller state."""
    seen = set(accepted)
    result = []
    for occurrence in occurrences:
        if occurrence.identity not in seen:
            result.append(occurrence)
            seen.add(occurrence.identity)
    return tuple(result)


def interrupted_page(
    reason: Literal["cursor_expired", "delayed_indexing", "rate_limited"],
) -> PageResult:
    if reason in COVERAGE_GAP_REASONS:
        return PageResult(coverage_gap=reason)
    return PageResult(retry_reason=reason)
