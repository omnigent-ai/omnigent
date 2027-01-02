"""The stall rules the board scanner and the ticket cards share.

Everything here is a pure function of a ticket's labels and stage, the project's
reliability settings and its recorded activity, so the scanner and a card read the
same answer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from omnigent.factory.assignees import assigned_identity, assigned_person

DEFAULT_STALL_MINUTES = 30
WAITING_LABEL = "waiting"
NEEDS_HUMAN_LABEL = "needs-human"
#: An untimed wait stays quiet until this long after its ticket's last genuine activity.
UNTIMED_WAIT_QUIET_SECONDS = 24 * 3600


def system_event(event: Any) -> bool:
    """An agent identity writing without an acting session is a system writer."""
    return event.actor.agent_id is not None and event.actor.session_id is None


def positive_minutes(value: object, default: float) -> float:
    """*value* when it's a positive number of minutes, else *default*."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return value
    return default


@dataclass(frozen=True)
class StallRules:
    """A project's reliability settings for stall reminders, read once per pass.

    :param enabled: Whether reminders run at all.
    :param watched: Stage ids whose idle cards can stall, each mapped to its name.
    :param thresholds: The raw per-stage minutes, as the project stored them.
    :param default_minutes: The project's stall minutes, which a stage without its own uses.
    """

    enabled: bool
    watched: dict[str, str] = field(default_factory=dict)
    thresholds: Mapping[str, Any] = field(default_factory=dict)
    default_minutes: float = DEFAULT_STALL_MINUTES

    def minutes_for(self, stage_id: str) -> float:
        """The idle minutes a card in *stage_id* may stay before it stalls."""
        value = self.thresholds.get(stage_id, self.default_minutes)
        return positive_minutes(value, self.default_minutes)


def stall_rules(project_config: Mapping[str, Any], stages: Iterable[Any]) -> StallRules:
    """The stall rules for a project's *stages*: each has ``id``, ``name``, ``is_complete``."""
    raw = project_config.get("reliability")
    settings = raw if isinstance(raw, dict) else {}
    thresholds = settings.get("stage_minutes")
    thresholds = thresholds if isinstance(thresholds, dict) else {}
    stall_minutes = settings.get("stall_minutes", DEFAULT_STALL_MINUTES)
    default = positive_minutes(stall_minutes, DEFAULT_STALL_MINUTES)
    return StallRules(
        enabled=settings.get("enabled") is not False,
        watched={
            stage.id: stage.name
            for stage in stages
            if not stage.is_complete and thresholds.get(stage.id) not in (0, False)
        },
        thresholds=thresholds,
        default_minutes=default,
    )


def _label_value(labels: Sequence[Mapping[str, Any]], key: str) -> object:
    return next((label.get("value") for label in labels if label.get("key") == key), None)


def assignee_role(labels: Sequence[Mapping[str, Any]]) -> str:
    """The role id a ticket's assignee names, or empty for a person, a legacy name or none."""
    return assigned_identity(_label_value(labels, "assignee")) or ""


def assignee_person(labels: Sequence[Mapping[str, Any]]) -> str:
    """The email of a person assignee, or empty for a role, a legacy name or none."""
    return assigned_person(_label_value(labels, "assignee")) or ""


def agent_label(labels: Sequence[Mapping[str, Any]]) -> str:
    """The recorded agent of a handed-off ticket; empty when no agent is recorded."""
    value = _label_value(labels, "agent")
    return value if isinstance(value, str) else ""


def _asked_or_waiting(labels: Sequence[Mapping[str, Any]]) -> bool:
    return any(label.get("key") in (WAITING_LABEL, NEEDS_HUMAN_LABEL) for label in labels)


def without_holds(labels: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """*labels* without ``waiting`` or ``needs-human``, which never hide a merged linked PR."""
    return [
        label for label in labels if label.get("key") not in (WAITING_LABEL, NEEDS_HUMAN_LABEL)
    ]


def needs_link(
    labels: Sequence[Mapping[str, Any]], stage_id: str, watched: Mapping[str, str]
) -> bool:
    """A person's unlabelled ticket that qualifies only with a linked agent session."""
    return (
        stage_id in watched
        and bool(assignee_person(labels))
        and not agent_label(labels)
        and not _asked_or_waiting(labels)
    )


def stall_watched(
    labels: Sequence[Mapping[str, Any]],
    stage_id: str,
    watched: Mapping[str, str],
    roles: Mapping[str, str],
    *,
    linked: bool,
    prose_wait_ok: bool = False,
) -> bool:
    """Whether a reminder can name this ticket if it goes quiet.

    :param watched: The stages a reminder watches, by id.
    :param roles: The project's role names by id.
    :param linked: Whether the ticket has at least one linked session.
    :param prose_wait_ok: Allow a role's initial-stage wait with no parsed timestamp.
    """
    if stage_id not in watched or any(label.get("key") == NEEDS_HUMAN_LABEL for label in labels):
        return False
    if any(label.get("key") == WAITING_LABEL for label in labels):
        return prose_wait_ok and assignee_role(labels) in roles
    handled = bool(assignee_person(labels)) and bool(agent_label(labels))
    if assignee_role(labels) in roles or handled:
        return True
    return needs_link(labels, stage_id, watched) and linked


def parse_wait(labels: Sequence[Mapping[str, Any]]) -> tuple[str, float, str] | None:
    """Read a waiting timestamp with an explicit timezone and its optional note."""
    for label in labels:
        if label["key"] != "waiting":
            continue
        raw = label.get("value", "")
        when, _, note = raw.strip().partition(" ")
        try:
            parsed = datetime.fromisoformat(when)
            # Never guess the setter's timezone; retain ambiguous waits for correction.
            if parsed.tzinfo is not None:
                return raw, parsed.timestamp(), note.strip()
        except (ValueError, OverflowError):
            pass
    return None


def untimed_wait_watched(
    labels: Sequence[Mapping[str, Any]],
    stage_id: str,
    first_stage_id: str,
    watched: Mapping[str, str],
    roles: Mapping[str, str],
) -> bool:
    """A role's wait past the first stage that no ISO time can time.

    Such a wait stays quiet for UNTIMED_WAIT_QUIET_SECONDS after the ticket's last genuine
    activity, then the stall path reminds the role.
    """
    return (
        stage_id != first_stage_id
        and stage_id in watched
        and assignee_role(labels) in roles
        and any(label.get("key") == WAITING_LABEL for label in labels)
        and parse_wait(labels) is None
        and not any(label.get("key") == NEEDS_HUMAN_LABEL for label in labels)
    )


def genuine_activity(events: Iterable[Any]) -> Any | None:
    """The newest event a person or an agent session caused; reminders don't count."""
    ordered = sorted(events, key=lambda event: event.position, reverse=True)
    return next((event for event in ordered if not system_event(event)), None)
