"""Otto's per-person settings: the validation and shape of the document on ``assistant_profiles``.

The document has three parts, all written through :meth:`AssistantProfileStore.update_settings`:

- ``notifications``: how Otto's toasts, sound, desktop alerts and quiet hours behave;
- ``flags``: items Otto flagged for the person's Needs you list, at most :data:`MAX_FLAGS`;
- ``snoozes``: Needs-you items hidden until a time, at most :data:`MAX_SNOOZES`;
- ``dismissals``: Needs-you items hidden for good, at most :data:`MAX_DISMISSALS`.

Every value is checked here before it is stored. Bad input raises ``INVALID_INPUT``.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL

NOTIFICATIONS_KEY = "notifications"
# How Otto's own session asks: "default" asks as today; "auto" is the owner's choice that
# Otto's routine changes, such as creating automations, go ahead as in a session they started.
PERMISSION_MODE_KEY = "permission_mode"
ASSISTANT_PERMISSION_MODES = ("default", "auto")
ASSISTANT_DEFAULT_PERMISSION_MODE = "default"
ASSISTANT_AUTO_PERMISSION_MODE = "auto"
FLAGS_KEY = "flags"
SNOOZES_KEY = "snoozes"
DISMISSALS_KEY = "dismissals"

DESKTOP_MODES = ("needs_you", "all", "off")
#: How many unasked messages Otto may send a day: Quiet, Normal or Keep me posted.
SUGGESTION_DIALS = ("quiet", "normal", "more")
SNOOZE_CHOICES = ("hour", "tomorrow", "next_week")
FLAG_KINDS = ("ticket", "session", "project")
FLAG_OUTCOMES = ("resolved", "dismissed")
MAX_FLAGS = 10
MAX_SNOOZES = 20
#: Dismissed Needs-you items kept; the oldest go first. An item's id changes with each new ask.
MAX_DISMISSALS = 200
FLAG_REASON_MAX_CHARS = 160
REF_ID_MAX_CHARS = 64
ITEM_ID_MAX_CHARS = 200
TIMEZONE_MAX_CHARS = 64
#: How far ahead a snooze may run: 90 days, the longest reminder Otto sets.
SNOOZE_MAX_SECONDS = 90 * 24 * 60 * 60

# ``timezone`` stays ``None`` until the person or their device sets one, so a client
# fills in the device's zone only when none was chosen. Readers take ``None`` as UTC.
DEFAULT_NOTIFICATIONS: dict[str, Any] = {
    "toasts": True,
    "sound": False,
    "desktop": "needs_you",
    "quiet_hours": {"enabled": True, "start_hour": 9, "end_hour": 18, "timezone": None},
    "suggestions": "normal",
}

_NOTIFICATION_FIELDS = frozenset(DEFAULT_NOTIFICATIONS)
_QUIET_HOURS_FIELDS = frozenset(DEFAULT_NOTIFICATIONS["quiet_hours"])
_FLAG_REF_FIELDS = frozenset({"kind", "id", "project"})
_UNSAFE_TEXT = re.compile(r"[\x00-\x1f\x7f]")


def owner_key(user_id: str | None) -> str:
    """The key a person's settings are stored under; the local owner when sign-in is off."""
    return user_id if user_id is not None else RESERVED_USER_LOCAL


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def require_object(value: object, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _invalid(f"{what} must be an object")
    return value


def reject_unknown_fields(body: Mapping[str, Any], allowed: frozenset[str], what: str) -> None:
    extra = sorted(str(key) for key in body if key not in allowed)
    if extra:
        raise _invalid(f"{what} has unknown fields: {', '.join(extra)}")


def _bool(value: object, name: str) -> bool:
    if not isinstance(value, bool):
        raise _invalid(f"{name} must be true or false")
    return value


def _hour(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 23:
        raise _invalid(f"{name} must be a whole hour from 0 to 23")
    return value


def valid_timezone(name: object) -> bool:
    """Whether *name* is an IANA time zone this server can resolve."""
    if not isinstance(name, str) or not name or len(name) > TIMEZONE_MAX_CHARS:
        return False
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _quiet_hours(value: object) -> dict[str, Any]:
    body = require_object(value, "quiet_hours")
    reject_unknown_fields(body, _QUIET_HOURS_FIELDS, "quiet_hours")
    changes: dict[str, Any] = {}
    if "enabled" in body:
        changes["enabled"] = _bool(body["enabled"], "quiet_hours.enabled")
    for name in ("start_hour", "end_hour"):
        if name in body:
            changes[name] = _hour(body[name], f"quiet_hours.{name}")
    if "timezone" in body:
        if not valid_timezone(body["timezone"]):
            raise _invalid(
                "quiet_hours.timezone must be a known IANA time zone, e.g. Europe/Paris"
            )
        changes["timezone"] = body["timezone"]
    return changes


def validate_notifications(body: object) -> dict[str, Any]:
    """The fields a notification-settings body sets, each checked.

    Only the fields present come back, so a partial body changes just those.

    :raises OmnigentError: ``INVALID_INPUT`` for an unknown field or a bad value.
    """
    fields = require_object(body, "Notification settings")
    reject_unknown_fields(fields, _NOTIFICATION_FIELDS, "Notification settings")
    changes: dict[str, Any] = {}
    for name in ("toasts", "sound"):
        if name in fields:
            changes[name] = _bool(fields[name], name)
    if "desktop" in fields:
        if fields["desktop"] not in DESKTOP_MODES:
            raise _invalid("desktop must be needs_you, all or off")
        changes["desktop"] = fields["desktop"]
    if "quiet_hours" in fields:
        changes["quiet_hours"] = _quiet_hours(fields["quiet_hours"])
    if "suggestions" in fields:
        if fields["suggestions"] not in SUGGESTION_DIALS:
            raise _invalid("suggestions must be quiet, normal or more")
        changes["suggestions"] = fields["suggestions"]
    return changes


def notifications_settings(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The complete notification settings: the stored ones over the defaults."""
    merged = copy.deepcopy(DEFAULT_NOTIFICATIONS)
    stored = settings.get(NOTIFICATIONS_KEY)
    if isinstance(stored, Mapping):
        for name, value in stored.items():
            if name not in merged:
                continue
            if isinstance(merged[name], dict) and isinstance(value, Mapping):
                merged[name].update(
                    {key: item for key, item in value.items() if key in merged[name]}
                )
            else:
                merged[name] = value
    return merged


def suggestion_dial(notifications: Mapping[str, Any]) -> str:
    """The person's dial from complete notification settings; a stored stray value is Normal."""
    dial = notifications.get("suggestions")
    return dial if dial in SUGGESTION_DIALS else "normal"


def merge_notifications(settings: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    """*settings* with the validated *changes* applied, as the complete document."""
    current = notifications_settings(settings)
    for name, value in changes.items():
        if isinstance(value, dict):
            current[name].update(value)
        else:
            current[name] = value
    return current


def validate_flag_reason(value: object) -> str:
    """A flag's reason: one line of text, trimmed and capped.

    :raises OmnigentError: ``INVALID_INPUT`` when it's empty, runs over the cap, or spans lines.
    """
    if not isinstance(value, str):
        raise _invalid("reason must be a string")
    text = value.strip()
    if not text:
        raise _invalid("reason must not be blank")
    if len(text) > FLAG_REASON_MAX_CHARS:
        raise _invalid(f"reason must be at most {FLAG_REASON_MAX_CHARS} characters")
    if _UNSAFE_TEXT.search(text):
        raise _invalid("reason must be one line of plain text")
    return text


def _ref_id(value: object, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{name} must be a non-empty string")
    text = value.strip()
    if len(text) > REF_ID_MAX_CHARS or _UNSAFE_TEXT.search(text) or " " in text:
        raise _invalid(
            f"{name} must be an ID without spaces, at most {REF_ID_MAX_CHARS} characters"
        )
    return text


def validate_flag_ref(value: object) -> tuple[str, str, str | None]:
    """A flag's reference: ``(kind, id, project)``, where ``project`` names a ticket's project.

    :raises OmnigentError: ``INVALID_INPUT`` for a bad kind, a missing id, or a ticket without
        its project.
    """
    body = require_object(value, "ref")
    reject_unknown_fields(body, _FLAG_REF_FIELDS, "ref")
    kind = body.get("kind")
    if kind not in FLAG_KINDS:
        raise _invalid("ref.kind must be ticket, session or project")
    ref_id = _ref_id(body.get("id"), "ref.id")
    project: str | None = None
    if kind == "ticket":
        if "project" not in body:
            raise _invalid("a ticket ref needs its project, by ID or name")
        project = _ref_id(body["project"], "ref.project")
    elif "project" in body:
        raise _invalid("only a ticket ref takes a project")
    return kind, ref_id, project


def validate_flag_body(body: object) -> tuple[str, str, str | None, str]:
    """``(kind, ref_id, project, reason)`` of a flag body.

    :raises OmnigentError: ``INVALID_INPUT`` for an unknown field or a bad ref or reason.
    """
    fields = require_object(body, "Flag")
    reject_unknown_fields(fields, frozenset({"ref", "reason"}), "Flag")
    kind, ref_id, project = validate_flag_ref(fields.get("ref"))
    return kind, ref_id, project, validate_flag_reason(fields.get("reason"))


def flag_id(kind: str, ref_id: str) -> str:
    """The stable Needs-you id of a flag on *ref_id*: the same ref always gets the same id."""
    return f"flagged:{kind}:{ref_id}"


def validate_item_id(value: object) -> str:
    """A Needs-you item id: a non-empty string without spaces, capped."""
    if not isinstance(value, str) or not value.strip():
        raise _invalid("item id must be a non-empty string")
    text = value.strip()
    if len(text) > ITEM_ID_MAX_CHARS or _UNSAFE_TEXT.search(text) or " " in text:
        raise _invalid(f"item id must be at most {ITEM_ID_MAX_CHARS} characters, with no spaces")
    return text


def validate_unflag(body: object) -> tuple[str, str]:
    """``(id, outcome)`` of an unflag body. The outcome defaults to ``resolved``."""
    fields = require_object(body, "Unflag")
    reject_unknown_fields(fields, frozenset({"id", "outcome"}), "Unflag")
    item_id = validate_item_id(fields.get("id"))
    outcome = fields.get("outcome", "resolved")
    if outcome not in FLAG_OUTCOMES:
        raise _invalid("outcome must be resolved or dismissed")
    return item_id, outcome


def validate_snooze(body: object, *, now: int) -> tuple[int, str | None]:
    """``(until, choice)`` of a snooze body. ``until`` is authoritative; ``choice`` is for metrics.

    :raises OmnigentError: ``INVALID_INPUT`` when ``until`` isn't a time in the next
        :data:`SNOOZE_MAX_SECONDS`, or ``choice`` isn't one of the presets.
    """
    fields = require_object(body, "Snooze")
    reject_unknown_fields(fields, frozenset({"until", "choice"}), "Snooze")
    until = fields.get("until")
    if isinstance(until, bool) or not isinstance(until, int):
        raise _invalid("until must be a time, in epoch seconds")
    if not now < until <= now + SNOOZE_MAX_SECONDS:
        raise _invalid("until must be later than now, and at most 90 days ahead")
    choice = fields.get("choice")
    if choice is not None and choice not in SNOOZE_CHOICES:
        raise _invalid("choice must be hour, tomorrow or next_week")
    return until, choice


def in_app_href(href: object) -> bool:
    """Whether *href* is a path inside Omnigent: no scheme, no host, no protocol-relative form."""
    if not isinstance(href, str) or not href.startswith("/") or href.startswith("//"):
        return False
    if "\\" in href or _UNSAFE_TEXT.search(href):
        return False
    parts = urlsplit(href)
    return parts.scheme == "" and parts.netloc == ""


def flags_of(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The stored flag records, oldest first."""
    stored = settings.get(FLAGS_KEY)
    if not isinstance(stored, list):
        return []
    return [record for record in stored if isinstance(record, dict)]


def snoozes_of(settings: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """The stored snoozes, by item id: ``{"until": epoch_s, "choice": str | None}``."""
    stored = settings.get(SNOOZES_KEY)
    if not isinstance(stored, dict):
        return {}
    return {
        item_id: entry
        for item_id, entry in stored.items()
        if isinstance(entry, dict) and isinstance(entry.get("until"), int)
    }


def dismissals_of(settings: Mapping[str, Any]) -> dict[str, int]:
    """The dismissed Needs-you items, by item id, with when each was dismissed."""
    stored = settings.get(DISMISSALS_KEY)
    if not isinstance(stored, dict):
        return {}
    return {
        item_id: at
        for item_id, at in stored.items()
        if isinstance(item_id, str) and isinstance(at, int) and not isinstance(at, bool)
    }


# ── Suggestion rules and suggestion states ────────────

RULES_KEY = "rules"
SUGGESTION_STATES_KEY = "suggestion_states"
#: What a suggestion can be about, as the trigger that raised it.
TRIGGER_KINDS = (
    "brief",
    "ask_waiting",
    "session_waiting",
    "automation_failing",
    "ticket_stalled",
    "sessions_idle",
)
MAX_RULES = 20
RULE_TEXT_MAX_CHARS = 200
#: Snoozed and dismissed suggestions kept; the oldest go first.
MAX_SUGGESTION_STATES = 40
SUGGESTION_ID_MAX_CHARS = 160
_SUBJECT = re.compile(r"[\w.#@~-][\w.#@:~-]{0,127}")
_RULE_ID = re.compile(r"r_[0-9a-f]{12}")
_RULE_FIELDS = frozenset({"text", "trigger_kind", "project_id", "from_suggestion"})


def suggestion_id(kind: str, subject: str | None, token: str) -> str:
    """A suggestion's id: its trigger, so snoozing or dismissing it needs no lookup.

    A suggestion with no subject gets ``kind:~token``, which never matches a trigger.
    """
    return f"{kind}:{subject}" if subject else f"{kind}:~{token}"


def parse_suggestion_id(value: object) -> tuple[str, str | None]:
    """``(kind, subject)`` of a suggestion id; ``subject`` is ``None`` for a subject-less one."""
    if not isinstance(value, str) or len(value) > SUGGESTION_ID_MAX_CHARS:
        raise _invalid("Unknown suggestion")
    kind, _, subject = value.partition(":")
    if kind not in TRIGGER_KINDS or not _SUBJECT.fullmatch(subject):
        raise _invalid("Unknown suggestion")
    return kind, None if subject.startswith("~") else subject


def valid_subject(value: object) -> bool:
    """Whether *value* can be a trigger's subject: a short id, not starting with ``~``."""
    return isinstance(value, str) and not value.startswith("~") and bool(_SUBJECT.fullmatch(value))


def _rule_text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid("text must be a non-empty string")
    text = " ".join(value.split())
    if len(text) > RULE_TEXT_MAX_CHARS or _UNSAFE_TEXT.search(text):
        raise _invalid(f"text must be one line of at most {RULE_TEXT_MAX_CHARS} characters")
    return text


def validate_rule_body(body: object) -> dict[str, str | None]:
    """The fields of a new rule: the person's words, and what it applies to if anything."""
    fields = require_object(body, "Rule")
    reject_unknown_fields(fields, _RULE_FIELDS, "Rule")
    trigger_kind = fields.get("trigger_kind")
    if trigger_kind is not None and trigger_kind not in TRIGGER_KINDS:
        raise _invalid(f"trigger_kind must be one of {', '.join(TRIGGER_KINDS)}")
    project_id = fields.get("project_id")
    if project_id is not None:
        project_id = _ref_id(project_id, "project_id")
    from_suggestion = fields.get("from_suggestion")
    if from_suggestion is not None:
        parse_suggestion_id(from_suggestion)
    return {
        "text": _rule_text(fields.get("text")),
        "trigger_kind": trigger_kind,
        "project_id": project_id,
        "from_suggestion": from_suggestion,
    }


def validate_rule_edit(body: object) -> str:
    """The new text of a rule edit; only the person's words change."""
    fields = require_object(body, "Rule")
    reject_unknown_fields(fields, frozenset({"text"}), "Rule")
    return _rule_text(fields.get("text"))


def validate_rule_id(value: object) -> str:
    if not isinstance(value, str) or not _RULE_ID.fullmatch(value):
        raise OmnigentError("Rule not found", code=ErrorCode.NOT_FOUND)
    return value


def rules_of(settings: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The person's rules, oldest first."""
    stored = settings.get(RULES_KEY)
    if not isinstance(stored, list):
        return []
    return [
        rule for rule in stored if isinstance(rule, dict) and isinstance(rule.get("text"), str)
    ]


def suggestion_states_of(settings: Mapping[str, Any], now: int) -> dict[str, dict[str, Any]]:
    """Dismissed suggestions, and snoozed ones whose snooze hasn't ended, by suggestion id."""
    stored = settings.get(SUGGESTION_STATES_KEY)
    if not isinstance(stored, dict):
        return {}
    states: dict[str, dict[str, Any]] = {}
    for key, entry in stored.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("state") == "dismissed":
            states[key] = {"state": "dismissed", "until": None, "at": entry.get("at")}
        elif entry.get("state") == "snoozed" and isinstance(entry.get("until"), int):
            if entry["until"] > now:
                states[key] = {"state": "snoozed", "until": entry["until"], "at": entry.get("at")}
    return states


def assistant_permission_mode(settings: Mapping[str, Any]) -> str:
    """The permission mode the owner picked for Otto, ``"default"`` until they pick one."""
    mode = settings.get(PERMISSION_MODE_KEY)
    return mode if mode in ASSISTANT_PERMISSION_MODES else ASSISTANT_DEFAULT_PERMISSION_MODE


def validate_permission_mode(body: object) -> str:
    """The mode in ``{"mode": ...}``, one of :data:`ASSISTANT_PERMISSION_MODES`.

    :raises OmnigentError: ``INVALID_INPUT`` for any other body.
    """
    if (
        not isinstance(body, dict)
        or set(body) != {"mode"}
        or body["mode"] not in (ASSISTANT_PERMISSION_MODES)
    ):
        raise OmnigentError(
            f'Send {{"mode": ...}} with one of {", ".join(ASSISTANT_PERMISSION_MODES)}',
            code=ErrorCode.INVALID_INPUT,
        )
    return str(body["mode"])
