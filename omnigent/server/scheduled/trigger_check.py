"""Pure helpers for the trigger check, a no-model pre-check before a trigger automation's poll.

The check asks a deployment-registered adapter for one coarse MCP call that answers "is
anything new in this trigger's scope since the last check?". It over-approximates: it never
evaluates the trigger's conditions, and it never moves the agent's own cursor.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask

# The conversation label on the manager session that holds the last definite check's start time.
TRIGGER_CHECK_SINCE_LABEL = "omnigent.trigger_check.since"
# The conversation label that holds the check's start time and the keys it reported when it sent.
TRIGGER_CHECK_SEEN_LABEL = "omnigent.trigger_check.seen"
# Label values are stored with this cap.
TRIGGER_CHECK_LABEL_MAX_LENGTH = 256
# Each reported key is kept as this many hex characters of its SHA-256.
TRIGGER_CHECK_HASH_CHARS = 10
# Characters of the trigger configuration's digest that prefix each stored label value.
TRIGGER_CHECK_FINGERPRINT_CHARS = 8
# Items requested per check; a result short of this page is complete without a count.
TRIGGER_CHECK_PAGE_SIZE = 20
# Queries start this long before the later of the stored check times.
TRIGGER_CHECK_OVERLAP = timedelta(seconds=120)
# The window with no valid check time, matching the lookback the trigger prompt names.
TRIGGER_CHECK_LOOKBACK = timedelta(hours=1)
# A poll is sent when the last recorded poll is at least this old, so a quiet source never stalls.
TRIGGER_CHECK_MAX_SKIP_SECONDS = 60 * 60
# Bounds the whole check: its runner calls and the adapter.
TRIGGER_CHECK_TIMEOUT_SECONDS = 20.0
# Checks that may run at once in one server process. A poll beyond that is sent without a check.
TRIGGER_CHECK_MAX_IN_FLIGHT = 8
# Fields of a trigger header that decide what is searched; a change to any restarts the check.
TRIGGER_CONFIG_FINGERPRINT_FIELDS = ("source", "event", "scope", "scopeOperator")
_TRIGGER_HEADER = re.compile(r"^<!-- omnigent-trigger v\d+ ([^\n]*) -->\n")
_HASH = re.compile(rf"[0-9a-f]{{{TRIGGER_CHECK_HASH_CHARS}}}")
_FINGERPRINT = re.compile(rf"[0-9a-f]{{{TRIGGER_CHECK_FINGERPRINT_CHARS}}}")


@dataclass(frozen=True)
class PlannedCall:
    """One MCP tool call that answers a trigger check, by its namespaced tool name.

    ``page_size`` is the number of items the call asked for, or ``None`` when the schema
    offered no page-size argument. ``versioned`` is true when items must be keyed by their
    update time, since the search finds objects by an update rather than a creation.
    """

    tool_name: str
    arguments: dict[str, Any]
    page_size: int | None = None
    versioned: bool = False


@dataclass(frozen=True)
class CheckResult:
    """The items a check's search returned.

    ``keys`` identify every returned item. ``complete`` is true only when the result is
    known to hold every match.
    """

    keys: tuple[str, ...]
    complete: bool


class TriggerCheckAdapter(Protocol):
    """Plans and interprets a trigger check for one trigger source."""

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        now: datetime,
        /,
    ) -> PlannedCall | None:
        """Return the call that checks for items after ``since``, or ``None`` to poll normally.

        ``config`` is the parsed trigger header and ``tools`` the session's tool schemas,
        whose ``name`` is namespaced as ``<server>__<tool>``. ``now`` is the check's start.
        """
        ...

    def items(self, output: Any, since: datetime, call: PlannedCall, /) -> CheckResult | None:
        """The items in ``output``, or ``None`` when it cannot tell.

        ``call`` is the planned call that produced ``output``: its ``page_size`` says what
        page was requested, and its ``versioned`` flag says whether keys must carry the
        item's update time.
        """
        ...


# custom-lint: disable-next=workspace-scoped-cache -- deployment code keyed by source name
_ADAPTERS: dict[str, TriggerCheckAdapter] = {}


def register_trigger_check_adapter(
    source: str, adapter: TriggerCheckAdapter, *, replace: bool = False
) -> None:
    """Register the adapter for a trigger ``source`` such as ``"jira"``.

    Raises ``ValueError`` when the source already has an adapter, unless ``replace`` is true.
    """
    if source in _ADAPTERS and not replace:
        raise ValueError(f"a trigger check adapter is already registered for {source!r}")
    _ADAPTERS[source] = adapter


def trigger_check_adapter(source: object) -> TriggerCheckAdapter | None:
    """The adapter registered for ``source``, if any."""
    return _ADAPTERS.get(source) if isinstance(source, str) else None


def _names_ending_with(tools: Sequence[Mapping[str, Any]], bare_name: str) -> list[str]:
    """Every listed tool name whose part after ``__`` is ``bare_name``."""
    names = [tool.get("name") for tool in tools]
    return [
        name for name in names if isinstance(name, str) and name.rpartition("__")[2] == bare_name
    ]


def find_tool_name(tools: Sequence[Mapping[str, Any]], bare_name: str) -> str | None:
    """The namespaced name of the one tool whose part after ``__`` is ``bare_name``.

    ``None`` when no tool has that name, or when several do: the server behind the name
    would then be a guess, so the check is declined instead.
    """
    names = _names_ending_with(tools, bare_name)
    return names[0] if len(names) == 1 else None


def is_ambiguous_tool_name(tools: Sequence[Mapping[str, Any]], bare_name: str) -> bool:
    """Whether more than one listed tool has the bare name ``bare_name``."""
    return len(_names_ending_with(tools, bare_name)) > 1


@dataclass(frozen=True)
class ToolShape:
    """The argument names a tool's schema declares, and which ones it requires."""

    name: str
    properties: frozenset[str]
    required: frozenset[str]


def tool_shape(tools: Sequence[Mapping[str, Any]], bare_name: str) -> ToolShape | None:
    """The shape of the tool named ``bare_name``, or ``None`` if it is absent or malformed.

    The runner's internal listing names each input schema ``parameters``; the public proxy
    uses ``inputSchema``. Both are read.
    """
    name = find_tool_name(tools, bare_name)
    if name is None:
        return None
    tool = next(tool for tool in tools if tool.get("name") == name)
    schema = tool.get("parameters") or tool.get("inputSchema") or {}
    if not isinstance(schema, Mapping):
        return None
    properties = schema.get("properties") or {}
    required = schema.get("required") or []
    if not isinstance(properties, Mapping) or not isinstance(required, list):
        return None
    if not all(isinstance(item, str) for item in required):
        return None
    return ToolShape(name, frozenset(properties), frozenset(required))


def parse_trigger_config(prompt: str) -> dict[str, Any] | None:
    """The trigger header's JSON object in ``prompt``, or ``None`` if missing or malformed."""
    match = _TRIGGER_HEADER.match(prompt)
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except ValueError:
        return None
    return config if isinstance(config, dict) else None


def trigger_config_fingerprint(config: Mapping[str, Any]) -> str:
    """A short digest of the header fields that define what a check searches.

    Stored state is bound to it: state written for one configuration is ignored under another.
    """
    fields = {name: config.get(name) for name in TRIGGER_CONFIG_FINGERPRINT_FIELDS}
    canonical = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:TRIGGER_CHECK_FINGERPRINT_CHARS]


def _check_time(value: str) -> datetime | None:
    """A stored ISO 8601 check time with a time zone, or ``None`` when it is invalid."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def format_check_time(now: int) -> str:
    """The stored form of a check's start time, ISO 8601 in UTC."""
    return datetime.fromtimestamp(now, tz=UTC).isoformat()


def format_since(now: int, fingerprint: str) -> str:
    """The ``since`` label: the configuration's fingerprint, then the check's start time."""
    return f"{fingerprint} {format_check_time(now)}"


def parse_since(value: str | None, fingerprint: str) -> datetime | None:
    """The check time of a ``since`` label written under ``fingerprint``, else ``None``."""
    if not value or len(value) > TRIGGER_CHECK_LABEL_MAX_LENGTH:
        return None
    label_fingerprint, _, stamp = value.partition(" ")
    if label_fingerprint != fingerprint:
        return None
    return _check_time(stamp)


def query_since(
    since_label: str | None,
    seen_label: str | None,
    last_run_at: int | None,
    now: int,
    fingerprint: str,
) -> datetime:
    """The window start: the later of the since time and a valid seen check time, less overlap.

    Labels written under another configuration are ignored. ``last_run_at`` is not an
    anchor: a run stamps it when it ends, so it can be long after the search it follows. It
    only validates the seen time. With no valid time, the window starts an hour back.
    """
    starts: list[datetime] = []
    since = parse_since(since_label, fingerprint)
    if since is not None:
        starts.append(since)
    seen = valid_seen(seen_label, last_run_at, fingerprint)
    if seen is not None:
        starts.append(seen[0])
    if not starts:
        return datetime.fromtimestamp(now, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    return max(starts) - TRIGGER_CHECK_OVERLAP


def trigger_check_wanted(task: ScheduledTask, now: int) -> bool:
    """Whether a due poll of ``task`` may be checked, without any I/O.

    The source needs a registered adapter, the task needs a session, and a poll must
    have been recorded within the safety-net window.
    """
    config = parse_trigger_config(task.prompt)
    if config is None or trigger_check_adapter(config.get("source")) is None:
        return False
    if task.session_id is None or task.last_run_at is None:
        return False
    return now - task.last_run_at < TRIGGER_CHECK_MAX_SKIP_SECONDS


def item_key_hash(key: str) -> str:
    """The stored form of an item key: the first hex characters of its SHA-256."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:TRIGGER_CHECK_HASH_CHARS]


def format_seen(now: int, keys: Sequence[str], fingerprint: str) -> str:
    """The ``seen`` label for a sent check: fingerprint, check time, then the keys' hashes.

    The hash list is cut so the value stays within the label cap, keeping the first keys.
    """
    prefix = f"{fingerprint} {format_check_time(now)}"
    room = (TRIGGER_CHECK_LABEL_MAX_LENGTH - len(prefix)) // (TRIGGER_CHECK_HASH_CHARS + 1)
    hashes = list(dict.fromkeys(item_key_hash(key) for key in keys))[:room]
    return " ".join([prefix, *hashes])


def parse_seen(value: str | None, fingerprint: str) -> tuple[datetime, frozenset[str]] | None:
    """Read a ``seen`` label written under ``fingerprint``, or ``None`` when it is not usable."""
    if not value or len(value) > TRIGGER_CHECK_LABEL_MAX_LENGTH:
        return None
    tokens = value.split(" ")
    if len(tokens) < 2 or tokens[0] != fingerprint:
        return None
    stamp, hashes = tokens[1], tokens[2:]
    moment = _check_time(stamp)
    if moment is None or not all(_HASH.fullmatch(item) for item in hashes):
        return None
    return moment, frozenset(hashes)


def valid_seen(
    value: str | None, last_run_at: int | None, fingerprint: str
) -> tuple[datetime, frozenset[str]] | None:
    """The check time and hashes of a ``seen`` label, if a poll was recorded after that check.

    A label whose check had no poll recorded after it, such as a busy-deferred one, is not
    valid: nothing it lists counts as handled, and it does not move the window.
    """
    parsed = parse_seen(value, fingerprint)
    if parsed is None or last_run_at is None:
        return None
    checked_at, hashes = parsed
    if last_run_at < checked_at.timestamp():
        return None
    return checked_at, hashes


def seen_keys(value: str | None, last_run_at: int | None, fingerprint: str) -> frozenset[str]:
    """The hashes a ``seen`` label counts as handled, or none when the label is not valid."""
    seen = valid_seen(value, last_run_at, fingerprint)
    return frozenset() if seen is None else seen[1]


def decide_check(
    result: CheckResult | None, seen: frozenset[str]
) -> Literal["nothing_new", "new", "unknown"]:
    """Whether a check found nothing new, found something, or could not tell.

    Nothing is new only when the result is complete and every key was already handled.
    """
    if result is None:
        return "unknown"
    unseen = [key for key in result.keys if item_key_hash(key) not in seen]
    if result.complete and not unseen:
        return "nothing_new"
    return "new"
