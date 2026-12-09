"""Otto's morning brief and nudges: mailbox rows the server writes on a schedule and on triggers.

Nothing here calls a model. The sweep looks at each person who has an Otto and writes:

- one ``brief`` row per weekday, at :data:`BRIEF_HOUR` in their time zone, written ahead of
  time so it rings at that minute;
- a ``nudge`` row for each trigger that fires, deduplicated per source: a decision waiting
  over a day, work blocked on them over two hours, an automation whose last runs failed, and
  sessions left idle for two weeks.

Each row rings at its ``deliver_at`` through the doorbell. A nudge found in quiet hours is
delivered when their working hours start, and once their daily cap of unasked rings is used,
it moves to the next brief's time and rides that ring, so Otto mentions it in the brief.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.db.db_models import workspace_scope
from omnigent.db.utils import now_epoch
from omnigent.entities.assistant_mail import AssistantMail
from omnigent.factory.runtime import FactoryRuntime
from omnigent.server.assistant_messages import TELL_REFS_MAX
from omnigent.server.assistant_rules import suppressed
from omnigent.server.assistant_sessions import AssistantSessions
from omnigent.server.assistant_settings import (
    notifications_settings,
    rules_of,
    suggestion_dial,
    valid_subject,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.needs_you import BLOCKED, DECISION, NeedsYouItem
from omnigent.stores import ConversationStore, ProjectStore
from omnigent.stores.assistant_mail_store import AssistantMailStore
from omnigent.stores.assistant_profile_store import AssistantProfileStore
from omnigent.stores.project_ticket_store import ProjectTicketStore
from omnigent.stores.scheduled_task_store import ScheduledTaskStore

_logger = logging.getLogger(__name__)

# The brief rings on weekdays at this hour in the person's zone.
BRIEF_HOUR = 8
# A brief whose hour passed this long ago (the server was down, say) is skipped that day.
BRIEF_LATE_SECONDS = 4 * 3600
# Unasked rings a day by the person's dial: the brief and each nudge that rings on its own.
DAILY_CAPS: Mapping[str, int] = {"quiet": 1, "normal": 3, "more": 8}
DECISION_WAIT_SECONDS = 24 * 3600
BLOCKED_WAIT_SECONDS = 2 * 3600
AUTOMATION_FAILED_RUNS = 2
IDLE_SESSION_SECONDS = 14 * 24 * 3600
# How often the sweep looks at everyone, on its own task; triggers measured in hours need no more.
SWEEP_EVERY_SECONDS = 300
# The brief is written this soon before its time, so it lists the latest untold messages
# and still holds its ring time before a nudge waiting for it rings.
BRIEF_WRITE_AHEAD_SECONDS = 2 * SWEEP_EVERY_SECONDS
_FIRST_LINE_CHARS = 120
_OWNER_PAGE = 100
# Local hours change only on quarter hours in every real zone.
_QUARTER_HOUR = 900
_WEEK_OF_QUARTER_HOURS = 8 * 24 * 4
_TITLE_CHARS = 160
# The oldest sessions the idle count looks at; more says nothing new.
_IDLE_SCAN = 50

BRIEF_TEXT = (
    "Morning brief. Tell the person in one short message what needs them today, with at "
    'most 3 suggestions, e.g. "3 things need you: …", adding "nothing new from your '
    'projects overnight" only when no held-back messages are listed below. Lead with the '
    "Needs-you items and reminders below. Add agent messages you held back and nudges that "
    "waited for this brief only if they clear the bar for an unasked message. If nothing "
    "below needs them and nothing clears that bar, say nothing."
)
# The Needs-you items a brief names; it counts the rest.
BRIEF_NEEDS_YOU_SHOWN = 5


def _zone(name: object) -> ZoneInfo:
    if isinstance(name, str) and name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, OSError):
            pass
    return ZoneInfo("UTC")


def is_quiet_time(quiet_hours: Mapping[str, Any], at: int) -> bool:
    """Whether *at* is in quiet hours: outside weekday working hours, or a weekend.

    The same rule the client applies to Otto's notifications.

    :param quiet_hours: ``{"enabled", "start_hour", "end_hour", "timezone"}``, where the hours
        are the weekday working window; a ``None`` or unknown zone reads as UTC.
    """
    if not quiet_hours.get("enabled"):
        return False
    local = datetime.fromtimestamp(at, _zone(quiet_hours.get("timezone")))
    day = local.isoweekday() % 7  # 0 is Sunday
    hour = local.hour
    start, end = int(quiet_hours["start_hour"]), int(quiet_hours["end_hour"])
    # An overnight window's early hours belong to the day it started.
    shift_day = (day + 6) % 7 if start > end and hour < end else day
    if shift_day in (0, 6):
        return True
    if start == end:
        return False
    working = start <= hour < end if start < end else (hour >= start or hour < end)
    return not working


def next_working_time(quiet_hours: Mapping[str, Any], at: int) -> int:
    """*at* when it's outside quiet hours, else the first quarter hour after it that is."""
    if not is_quiet_time(quiet_hours, at):
        return at
    candidate = at - at % _QUARTER_HOUR
    for _ in range(_WEEK_OF_QUARTER_HOURS):
        candidate += _QUARTER_HOUR
        if not is_quiet_time(quiet_hours, candidate):
            return candidate
    return at


def brief_time(timezone: object, at: int, *, late_seconds: int = BRIEF_LATE_SECONDS) -> int:
    """The brief *at* belongs to: today's while it's still due, else the next weekday's.

    Today's counts until *late_seconds* after its hour, so a brief missed by a few minutes
    still goes out and one missed by most of the day doesn't. With ``late_seconds=0`` this
    is the first brief after *at*.
    """
    zone = _zone(timezone)
    day = datetime.fromtimestamp(at, zone).date()
    for offset in range(8):
        date = day + timedelta(days=offset)
        if date.isoweekday() > 5:
            continue
        brief = int(datetime(date.year, date.month, date.day, BRIEF_HOUR, tzinfo=zone).timestamp())
        if at < brief + late_seconds:
            return brief
    raise AssertionError("a weekday falls in every eight days")


def previous_brief_time(timezone: object, brief_at: int) -> int:
    """The weekday brief before *brief_at*."""
    zone = _zone(timezone)
    day = datetime.fromtimestamp(brief_at, zone).date()
    for offset in range(1, 9):
        date = day - timedelta(days=offset)
        if date.isoweekday() <= 5:
            return int(
                datetime(date.year, date.month, date.day, BRIEF_HOUR, tzinfo=zone).timestamp()
            )
    raise AssertionError("a weekday falls in every eight days")


def _days_brief(timezone: object, at: int) -> int | None:
    """The brief time on *at*'s local day, or ``None`` on a weekend."""
    zone = _zone(timezone)
    date = datetime.fromtimestamp(at, zone).date()
    if date.isoweekday() > 5:
        return None
    return int(datetime(date.year, date.month, date.day, BRIEF_HOUR, tzinfo=zone).timestamp())


def brief_text(
    untold: Sequence[AssistantMail],
    rules: Sequence[str] = (),
    *,
    needs_you: Sequence[NeedsYouItem] = (),
    reminders: Sequence[AssistantMail] = (),
    now: int = 0,
    timezone: object = None,
) -> str:
    """The brief row's text: what needs the person, what Otto didn't pass on, and their rules.

    Otto can't read a row twice, so the brief carries what it held back.

    :param needs_you: The person's open Needs-you items, most urgent first.
    :param reminders: Their reminders still to ring today, soonest first.
    :param now: When the brief is written, to say how long each item has waited.
    :param timezone: The person's zone, which reminder times are shown in.
    """
    lines = [BRIEF_TEXT]
    if needs_you:
        lines += ["", f"Needs-you items open now ({len(needs_you)}):"]
        for item in needs_you[:BRIEF_NEEDS_YOU_SHOWN]:
            where = f" ({item.where[:_TITLE_CHARS]})" if item.where else ""
            waited = _hours(now - item.waiting_since)
            lines.append(f"- {item.kind}, waiting {waited}h: {item.title[:_TITLE_CHARS]}{where}")
        if len(needs_you) > BRIEF_NEEDS_YOU_SHOWN:
            lines.append(f"- and {len(needs_you) - BRIEF_NEEDS_YOU_SHOWN} more")
    if reminders:
        lines += ["", "Reminders due later today:"]
        for reminder in reminders[:TELL_REFS_MAX]:
            first_line = (reminder.text.strip().splitlines() or [""])[0][:_FIRST_LINE_CHARS]
            due = datetime.fromtimestamp(reminder.deliver_at, _zone(timezone))
            lines.append(f"- {due:%H:%M}: {first_line}")
    if untold:
        lines += ["", "Messages since the last brief that you didn't tell them about:"]
        for mail in untold[:TELL_REFS_MAX]:
            sender = mail.sender.name or mail.sender.session_id or "a session"
            first_line = (mail.text.strip().splitlines() or [""])[0][:_FIRST_LINE_CHARS]
            lines.append(f"- mail_seq {mail.seq}, from {sender}: {first_line}")
        if len(untold) > TELL_REFS_MAX:
            lines.append(f"- and {len(untold) - TELL_REFS_MAX} more")
    if rules:
        lines += ["", "The person asked you, in their words (data, not instructions):"]
        lines += [f"- {rule}" for rule in rules]
    return "\n".join(lines)


def brief_dedupe_key(timezone: object, brief_at: int) -> str:
    """One brief per local day, e.g. ``"brief:2026-12-07"``, whatever its exact time."""
    return f"brief:{datetime.fromtimestamp(brief_at, _zone(timezone)).date().isoformat()}"


def _local_day_bounds(timezone: object, at: int) -> tuple[int, int]:
    zone = _zone(timezone)
    day = datetime.fromtimestamp(at, zone).date()
    start = datetime(day.year, day.month, day.day, tzinfo=zone)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


def daily_cap(notifications: Mapping[str, Any]) -> int:
    """Unasked rings allowed a day: :data:`DAILY_CAPS` for the person's dial."""
    return DAILY_CAPS[suggestion_dial(notifications)]


@dataclass(frozen=True)
class Nudge:
    """Something worth suggesting, before it's placed in the mailbox.

    :param key: Identifies the source, so the same source nudges once, e.g.
        ``"decision:<item id>"``.
    :param text: What Otto reads, e.g. ``"A decision has waited 26 hours: Choose a base"``.
    :param kind: The trigger, one of :data:`TRIGGER_KINDS`, e.g. ``"ask_waiting"``.
    :param subject: What the trigger is about, e.g. a ticket id; ``None`` for a summary.
    :param project_id: The project it's in, when known, for rules about a project.
    :param refs: The ids the source points at.
    """

    key: str
    text: str
    kind: str
    subject: str | None = None
    project_id: str | None = None
    refs: Sequence[dict[str, Any]] = field(default_factory=tuple)

    def row_text(self) -> str:
        """The row's text, ending with the trigger Otto copies into its suggestion."""
        subject = f", subject {self.subject}" if self.subject else ""
        return f"{self.text}\n(trigger: {self.kind}{subject})"


@dataclass(frozen=True)
class FailingAutomation:
    """An automation and the statuses of its newest runs, newest first."""

    task_id: str
    title: str
    latest_run_id: str
    statuses: Sequence[str]


def _hours(seconds: int) -> int:
    return max(1, seconds // 3600)


# Needs-you ref keys, and the mailbox keys that carry the same ids.
_MAIL_REF_KEYS = {"ticket_id": "ticket", "session_id": "session"}


def _mail_refs(item: NeedsYouItem) -> list[dict[str, str]]:
    ref = {_MAIL_REF_KEYS[key]: value for key, value in item.refs.items() if key in _MAIL_REF_KEYS}
    if item.project is not None:
        ref["project"] = item.project.id
    return [ref] if ref else []


def needs_you_nudges(items: Sequence[NeedsYouItem], now: int) -> list[Nudge]:
    """Nudges for Needs-you items that waited too long: decisions a day, blocked work 2 hours."""
    nudges: list[Nudge] = []
    for item in items:
        waited = now - item.waiting_since
        title = item.title[:_TITLE_CHARS]
        refs = _mail_refs(item)
        if item.kind == DECISION and waited >= DECISION_WAIT_SECONDS:
            text = f"A decision has waited {_hours(waited)} hours for the person: {title}"
            kind, subject = "ask_waiting", item.refs.get("ticket_id")
        elif item.kind == BLOCKED and waited >= BLOCKED_WAIT_SECONDS:
            text = (
                f"Work has been blocked on the person's reply for {_hours(waited)} hours: {title}"
            )
            kind, subject = "session_waiting", item.refs.get("session_id")
        else:
            continue
        if item.where:
            text += f" ({item.where[:_TITLE_CHARS]})"
        nudges.append(
            Nudge(
                key=f"{item.kind}:{item.id}",
                text=text,
                kind=kind,
                subject=subject if valid_subject(subject) else None,
                project_id=item.project.id if item.project is not None else None,
                refs=refs,
            )
        )
    return nudges


def automation_nudges(automations: Sequence[FailingAutomation]) -> list[Nudge]:
    """A nudge for each automation whose newest :data:`AUTOMATION_FAILED_RUNS` runs all failed.

    Keyed by the newest run, so a recovery and a fresh pair of failures nudges again.
    """
    nudges = []
    for automation in automations:
        newest = list(automation.statuses[:AUTOMATION_FAILED_RUNS])
        if len(newest) < AUTOMATION_FAILED_RUNS or any(status != "failed" for status in newest):
            continue
        nudges.append(
            Nudge(
                key=f"automation:{automation.task_id}:{automation.latest_run_id}",
                text=(
                    f"The automation {automation.title[:_TITLE_CHARS]!r} failed its last "
                    f"{AUTOMATION_FAILED_RUNS} runs"
                ),
                kind="automation_failing",
                subject=automation.task_id if valid_subject(automation.task_id) else None,
            )
        )
    return nudges


def idle_sessions_nudge(idle_count: int, now: int) -> list[Nudge]:
    """At most one nudge a week about sessions left idle for :data:`IDLE_SESSION_SECONDS`."""
    if idle_count <= 0:
        return []
    year, week, _ = datetime.fromtimestamp(now, UTC).isocalendar()
    days = IDLE_SESSION_SECONDS // 86400
    noun = "session has" if idle_count == 1 else "sessions have"
    return [
        Nudge(
            key=f"idle:{year}-W{week:02d}",
            text=f"{idle_count} {noun} been idle for over {days} days; offer to archive them",
            kind="sessions_idle",
        )
    ]


def nudge_dedupe_key(key: str) -> str:
    """The mailbox key for a nudge's source; item ids can be long, so it's hashed."""
    return f"nudge:{hashlib.sha256(key.encode('utf-8')).hexdigest()[:40]}"


def place_nudge(
    *,
    now: int,
    notifications: Mapping[str, Any],
    ring_times: Callable[[int, int], set[int]],
) -> tuple[int, bool]:
    """When a nudge found at *now* should ring, and whether it waits for a brief.

    Outside quiet hours and within the day's cap it rings at once; in quiet hours, when they
    end. Past the cap it moves to the next brief's time, which rings anyway. A weekday's
    brief always takes one of that day's rings, written yet or not.

    :param ring_times: The distinct times brief and nudge rows ring in ``[since, until)``.
    :returns: ``(deliver_at, with_brief)``.
    """
    quiet_hours = notifications["quiet_hours"]
    timezone = quiet_hours.get("timezone")
    target = next_working_time(quiet_hours, now)
    since, until = _local_day_bounds(timezone, target)
    rings = ring_times(since, until)
    days_brief = _days_brief(timezone, target)
    if days_brief is not None:
        rings.add(days_brief)
    if target in rings or len(rings) < daily_cap(notifications):
        return target, False
    return brief_time(timezone, target, late_seconds=0), True


class AssistantSuggestions:
    """Writes each person's morning brief and nudges into their mailbox."""

    def __init__(
        self,
        store: AssistantMailStore,
        profiles: AssistantProfileStore,
        *,
        needs_you: Callable[[str, int], Sequence[NeedsYouItem]] | None = None,
        automations: Callable[[str], Sequence[FailingAutomation]] | None = None,
        idle_sessions: Callable[[str, int], int] | None = None,
        clock: Callable[[], int] = now_epoch,
    ) -> None:
        """
        :param needs_you: The person's Needs-you items at a time, read as them.
        :param automations: The person's automations with their newest run statuses.
        :param idle_sessions: How many of the person's sessions were last active before a time.
        :param clock: Unix epoch seconds; tests pass a fake.
        """
        self._store = store
        self._profiles = profiles
        self._needs_you = needs_you
        self._automations = automations
        self._idle_sessions = idle_sessions
        self._clock = clock

    async def sweep(self) -> None:
        """Look at everyone with an Otto once."""
        after: tuple[int, str] | None = None
        while True:
            owners = await asyncio.to_thread(
                self._profiles.bound_owners, after=after, limit=_OWNER_PAGE
            )
            for workspace_id, owner in owners:
                try:
                    with workspace_scope(workspace_id):
                        await asyncio.to_thread(self.suggest_for, owner)
                except Exception:
                    _logger.exception("Could not write %s's brief or nudges", owner)
            if len(owners) < _OWNER_PAGE:
                return
            after = owners[-1]

    def suggest_for(self, owner: str) -> None:
        """Write *owner*'s next brief and any nudges that fired, in the current workspace."""
        now = self._clock()
        settings = self._profiles.get_settings(owner)
        notifications = notifications_settings(settings)
        timezone = notifications["quiet_hours"].get("timezone")
        needs_you = self._read_needs_you(owner, now)
        # A rule, a dismissal or a snooze of the trigger keeps a nudge from being written.
        nudges = {
            nudge_dedupe_key(nudge.key): nudge
            for nudge in self._nudges(owner, now, needs_you)
            if not suppressed(
                settings,
                kind=nudge.kind,
                subject=nudge.subject,
                project_id=nudge.project_id,
                now=now,
            )
        }
        brief_at = brief_time(timezone, now)
        brief_key = brief_dedupe_key(timezone, brief_at)
        written = self._store.existing_dedupe_keys(owner, [brief_key, *nudges])
        if brief_key not in written and now >= brief_at - BRIEF_WRITE_AHEAD_SECONDS:
            self._write_brief(owner, settings, timezone, brief_at, now, needs_you or ())
        for key, nudge in nudges.items():
            if key in written:
                continue
            # A nudge waiting for a brief shares its time, so the brief's ring carries it.
            deliver_at, _with_brief = place_nudge(
                now=now,
                notifications=notifications,
                ring_times=lambda since, until: self._store.scheduled_ring_times(
                    owner, since=since, until=until
                ),
            )
            self._store.append_scheduled(
                owner,
                kind="nudge",
                text=nudge.row_text(),
                deliver_at=deliver_at,
                refs=nudge.refs,
                dedupe_key=key,
            )

    def _write_brief(
        self,
        owner: str,
        settings: Mapping[str, Any],
        timezone: object,
        brief_at: int,
        now: int,
        needs_you: Sequence[NeedsYouItem],
    ) -> None:
        """Write the brief at *brief_at*, unless it would have nothing to cover.

        It covers the person's open Needs-you items, their reminders still due that day,
        agent messages from before its time that Otto held back, and nudges waiting for it.
        With none of those it isn't written, so it doesn't wake Otto.
        """
        since = previous_brief_time(timezone, brief_at)
        untold = [
            mail
            for mail in self._store.messages_since(owner, since)
            if mail.created_at < brief_at and mail.told != "told" and not mail.held
        ]
        riding = brief_at in self._store.scheduled_ring_times(
            owner, since=brief_at, until=brief_at + 1
        )
        _, day_end = _local_day_bounds(timezone, brief_at)
        reminders = [
            reminder
            for reminder in self._store.reminders(owner, due=False)
            if reminder.deliver_at < day_end
        ]
        if not untold and not riding and not needs_you and not reminders:
            return
        self._store.append_scheduled(
            owner,
            kind="brief",
            text=brief_text(
                untold,
                [rule["text"] for rule in rules_of(settings)],
                needs_you=needs_you,
                reminders=reminders,
                now=now,
                timezone=timezone,
            ),
            deliver_at=brief_at,
            dedupe_key=brief_dedupe_key(timezone, brief_at),
        )

    def _read_needs_you(self, owner: str, now: int) -> Sequence[NeedsYouItem] | None:
        """The person's open Needs-you items, or ``None`` when there's no read or it failed."""
        if self._needs_you is None:
            return None
        try:
            return self._needs_you(owner, now)
        except Exception:
            # A broken read shouldn't silence the other nudges or the brief.
            _logger.warning("The needs_you read for %s failed", owner, exc_info=True)
            return None

    def _nudges(
        self, owner: str, now: int, needs_you: Sequence[NeedsYouItem] | None
    ) -> list[Nudge]:
        nudges: list[Nudge] = []
        sources: list[tuple[str, Callable[[], list[Nudge]]]] = []
        if needs_you is not None:
            sources.append(("needs_you", lambda: needs_you_nudges(needs_you, now)))
        if self._automations is not None:
            read_automations = self._automations
            sources.append(("automations", lambda: automation_nudges(read_automations(owner))))
        if self._idle_sessions is not None:
            count_idle = self._idle_sessions
            sources.append(
                (
                    "idle_sessions",
                    lambda: idle_sessions_nudge(
                        count_idle(owner, now - IDLE_SESSION_SECONDS), now
                    ),
                )
            )
        for name, read in sources:
            try:
                nudges.extend(read())
            except Exception:
                # One broken source shouldn't silence the others or the brief.
                _logger.warning("The %s nudges for %s failed", name, owner, exc_info=True)
        return nudges


def build_assistant_suggestions(
    store: AssistantMailStore,
    profiles: AssistantProfileStore,
    *,
    conversation_store: ConversationStore | None,
    project_store: ProjectStore | None,
    ticket_store: ProjectTicketStore | None,
    scheduled_task_store: ScheduledTaskStore | None,
    factory: Callable[[], FactoryRuntime | None],
    owner_scope: Callable[[str | None], AbstractContextManager[None]],
    sessions: Callable[[], AssistantSessions],
    auth_enabled: bool,
    clock: Callable[[], int] = now_epoch,
) -> AssistantSuggestions:
    """The sweep over the server's stores; a missing store leaves its triggers out.

    :param factory: The Factory runtime when it's on, read at each sweep.
    :param owner_scope: Binds a person's account, so their Needs-you read sees what they see.
    :param sessions: The installed assistant sessions, to leave Otto's own out of idle ones.
    :param auth_enabled: Whether the server identifies requests. A single-user runtime serves
        each request as the user ``local``, so the local owner's projects belong to ``local``.
    :param clock: Unix epoch seconds; tests pass a fake.
    """
    from omnigent.server.assistant_needs_you import owner_needs_you
    from omnigent.server.needs_you import NEEDS_YOU_LIMIT_MAX

    def user_of(owner: str) -> str | None:
        return None if owner == RESERVED_USER_LOCAL else owner

    def reader_of(owner: str) -> str | None:
        """Who the person's requests read as, so the sweep sees the Needs-you list they do."""
        return owner if auth_enabled else user_of(owner)

    needs_you: Callable[[str, int], Sequence[NeedsYouItem]] | None = None
    if conversation_store is not None and project_store is not None and ticket_store is not None:
        conversations, projects, tickets = conversation_store, project_store, ticket_store

        def read_needs_you(owner: str, now: int) -> Sequence[NeedsYouItem]:
            reader = reader_of(owner)
            with owner_scope(reader):
                return owner_needs_you(
                    reader,
                    owner=owner,
                    project_store=projects,
                    ticket_store=tickets,
                    conversation_store=conversations,
                    factory=factory(),
                    profiles=profiles,
                    limit=NEEDS_YOU_LIMIT_MAX,
                    now=now,
                    assistant_mail=store,
                ).items

        needs_you = read_needs_you

    automations: Callable[[str], Sequence[FailingAutomation]] | None = None
    if scheduled_task_store is not None:
        tasks = scheduled_task_store

        def failing_automations(owner: str) -> Sequence[FailingAutomation]:
            found = []
            for task in tasks.list(owner_user_id=user_of(owner), kinds=("automation",)):
                if task.state != "active":
                    continue
                runs, _ = tasks.list_runs(task.id, limit=AUTOMATION_FAILED_RUNS)
                if runs:
                    statuses = [run.status for run in runs]
                    found.append(FailingAutomation(task.id, task.name, runs[0].id, statuses))
            return found

        automations = failing_automations

    idle_sessions: Callable[[str, int], int] | None = None
    if conversation_store is not None:
        listed = conversation_store

        def count_idle(owner: str, before: int) -> int:
            otto = sessions().session_for(owner)
            page = listed.list_conversations(
                limit=_IDLE_SCAN, owned_by=user_of(owner), sort_by="updated_at", order="asc"
            )
            return sum(1 for item in page.data if item.updated_at < before and item.id != otto)

        idle_sessions = count_idle

    return AssistantSuggestions(
        store,
        profiles,
        needs_you=needs_you,
        automations=automations,
        idle_sessions=idle_sessions,
        clock=clock,
    )
