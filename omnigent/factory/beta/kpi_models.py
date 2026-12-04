"""Project KPIs: a small set of targets, each tied to a metric computed from project data.

The set is versioned and append-only. Every change stores a new revision holding the
whole set; the newest revision is the current one. Only the project owner or the
current Lead acting for the owner may write a revision.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

KpiMetricId = Literal[
    "merged_prs",
    "spend_usd",
    "tickets_shipped",
    "rework_tickets",
    "time_to_merged_median_hours",
    "time_to_merged_p90_hours",
    "changes_landed",
    "daily_active_humans",
    "spend_per_finished_ticket_usd",
    "none",
]
KpiDirection = Literal["at_least", "at_most"]
KpiUnit = Literal["count", "usd", "hours"]

#: The metric ID for a KPI the project tracks but can't measure yet.
UNMEASURED_METRIC: KpiMetricId = "none"
PROJECT_KPIS_MAX = 6
KPI_NAME_MAX = 80
KPI_WHY_MAX = 500
KPI_REASON_MAX = 300
KPI_REVISIONS_PAGE_MAX = 100


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    return " ".join(value.split()) or None


class ProjectKpi(BaseModel):
    """One KPI definition."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1, max_length=KPI_NAME_MAX, description="Short name, e.g. 'Weekly PRs'."
    )
    metric: KpiMetricId = Field(
        description=(
            "The computed metric this KPI tracks, or 'none' when it can't be measured yet "
            "(then give not_measured_reason)."
        )
    )
    why: str = Field(
        min_length=1,
        max_length=KPI_WHY_MAX,
        description="Why it matters to the project, in a sentence.",
    )
    target: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description="The target value in the metric's unit (count, USD or hours).",
    )
    direction: KpiDirection | None = Field(
        default=None,
        description="at_least: the value should reach the target; at_most: stay under it.",
    )
    not_measured_reason: str | None = Field(
        default=None,
        max_length=KPI_REASON_MAX,
        description="Required when metric is 'none': why it isn't measured yet.",
    )

    @field_validator("name", "why", "not_measured_reason")
    @classmethod
    def _normalize(cls, value: str | None) -> str | None:
        return _clean(value)

    @model_validator(mode="after")
    def _consistent(self) -> ProjectKpi:
        if not self.name or not self.why:
            raise ValueError("name and why must not be blank")
        if self.metric == UNMEASURED_METRIC:
            if not self.not_measured_reason:
                raise ValueError("A KPI with metric 'none' needs a not_measured_reason")
        else:
            if self.not_measured_reason is not None:
                raise ValueError("not_measured_reason is only for metric 'none'")
            if self.target is None or self.direction is None:
                raise ValueError("A measured KPI needs a target and a direction")
        if (self.target is None) != (self.direction is None):
            raise ValueError("Give target and direction together")
        return self


class SetProjectKpis(BaseModel):
    """Replace the project's KPI set by appending a new revision."""

    model_config = ConfigDict(extra="forbid")

    kpis: list[ProjectKpi] = Field(
        max_length=PROJECT_KPIS_MAX,
        description="The complete new set, in display order; an empty list clears it.",
    )
    base_revision: int | None = Field(
        default=None,
        ge=0,
        description=(
            "The revision this edit starts from (0 when none exists yet). When given and "
            "it isn't the current revision, the write is refused so a concurrent edit "
            "isn't overwritten."
        ),
    )
    replace_unreadable: bool = Field(
        default=False,
        strict=True,
        description=(
            "Explicitly replace definitions this server cannot read. Requires base_revision "
            "to match the current head; ordinary saves refuse an unreadable current revision."
        ),
    )

    @model_validator(mode="after")
    def _unique_names(self) -> SetProjectKpis:
        names = [kpi.name.casefold() for kpi in self.kpis]
        if len(names) != len(set(names)):
            raise ValueError("KPI names must be unique")
        if self.replace_unreadable and self.base_revision is None:
            raise ValueError("Replacing unreadable KPIs requires base_revision")
        return self


class ProjectKpiRevision(BaseModel):
    """A stored revision of the KPI set: the set itself and who wrote it, when."""

    model_config = ConfigDict(strict=True)

    revision: int = Field(ge=1, lt=10**18)
    kpis: list[ProjectKpi]
    created_by_user_id: str | None
    created_by_session_id: str | None
    created_at: int


def parse_revision(payload: dict[str, Any] | None, revision: int) -> dict[str, Any] | None:
    """Read supported revisions whose definitions and metadata match their storage key."""
    if payload is None or type(payload.get("v")) is not int or payload["v"] != 1:
        return None
    try:
        parsed = ProjectKpiRevision.model_validate(payload)
        SetProjectKpis(kpis=parsed.kpis)
    except ValidationError:
        return None
    if parsed.revision != revision:
        return None
    return {"v": 1, **parsed.model_dump()}
