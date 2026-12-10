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
# Items requested per check; a result short of this page is complete without a count.
TRIGGER_CHECK_PAGE_SIZE = 20
# Queries start this long before the later of the stored time and the last sent poll.
TRIGGER_CHECK_OVERLAP = timedelta(seconds=120)
# The window with no stored time and no sent poll, matching the lookback the trigger prompt names.
TRIGGER_CHECK_LOOKBACK = timedelta(hours=1)
# A poll is sent when the last sent poll is at least this old, so a quiet source never stalls.
TRIGGER_CHECK_MAX_SKIP_SECONDS = 60 * 60
# Bounds the whole check: its runner calls and the adapter.
TRIGGER_CHECK_TIMEOUT_SECONDS = 20.0

_TRIGGER_HEADER = re.compile(r"^<!-- omnigent-trigger v\d+ ([^\n]*) -->\n")
_HASH = re.compile(rf"[0-9a-f]{{{TRIGGER_CHECK_HASH_CHARS}}}")


@dataclass(frozen=True)
class PlannedCall:
    """One MCP tool call that answers a trigger check, by its namespaced tool name.

    ``page_size`` is the number of items the call asked for, or ``None`` when the
    schema offered no page-size argument.
    """

    tool_name: str
    arguments: dict[str, Any]
    page_size: int | None = None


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

    def items(self, output: Any, since: datetime, page_size: int | None, /) -> CheckResult | None:
        """The items in ``output``, or ``None`` when it cannot tell.

        ``page_size`` is the page the call requested, or ``None`` when it requested none.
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


def find_tool_name(tools: Sequence[Mapping[str, Any]], bare_name: str) -> str | None:
    """The namespaced name of the tool whose part after ``__`` is ``bare_name``, if present."""
    for tool in tools:
        name = tool.get("name")
        if isinstance(name, str) and name.rpartition("__")[2] == bare_name:
            return name
    return None


@dataclass(frozen=True)
class ToolShape:
    """The argument names a tool's schema declares, and which ones it requires."""

    name: str
    properties: frozenset[str]
    required: frozenset[str]


def tool_shape(tools: Sequence[Mapping[str, Any]], bare_name: str) -> ToolShape | None:
    """The shape of the tool named ``bare_name``, or ``None`` if it is absent or malformed.

    The runner lists each input schema under ``parameters``; ``inputSchema`` is read too.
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


def _check_time(value: str | None) -> datetime | None:
    """A stored ISO 8601 check time with a time zone, or ``None`` when it is missing or invalid."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def query_since(
    since_label: str | None, seen_label: str | None, last_run_at: int | None, now: int
) -> datetime:
    """The window start: the later of the since time and a valid seen check time, less overlap.

    ``last_run_at`` is not an anchor: it is stamped at the end of a run, which can be long
    after the search it follows. It only validates the seen time (see :func:`valid_seen`).
    With neither time, the window starts an hour back, as the prompt's own lookback does.
    """
    starts: list[datetime] = []
    since = _check_time(since_label)
    if since is not None:
        starts.append(since)
    seen = valid_seen(seen_label, last_run_at)
    if seen is not None:
        starts.append(seen[0])
    if not starts:
        return datetime.fromtimestamp(now, tz=UTC) - TRIGGER_CHECK_LOOKBACK
    return max(starts) - TRIGGER_CHECK_OVERLAP


def trigger_check_wanted(task: ScheduledTask, now: int) -> bool:
    """Whether a due poll of ``task`` may be checked, without any I/O.

    The source needs a registered adapter, the task needs a session, and a poll must
    have been sent within the safety-net window.
    """
    config = parse_trigger_config(task.prompt)
    if config is None or trigger_check_adapter(config.get("source")) is None:
        return False
    if task.session_id is None or task.last_run_at is None:
        return False
    return now - task.last_run_at < TRIGGER_CHECK_MAX_SKIP_SECONDS


def format_check_time(now: int) -> str:
    """The stored form of a check's start time, ISO 8601 in UTC."""
    return datetime.fromtimestamp(now, tz=UTC).isoformat()


def item_key_hash(key: str) -> str:
    """The stored form of an item key: the first hex characters of its SHA-256."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:TRIGGER_CHECK_HASH_CHARS]


def format_seen(now: int, keys: Sequence[str]) -> str:
    """The ``seen`` label for a check that sent: its start time, then the keys' hashes.

    The hash list is cut so the value stays within the label cap, keeping the first keys.
    """
    stamp = format_check_time(now)
    room = (TRIGGER_CHECK_LABEL_MAX_LENGTH - len(stamp) - 1) // (TRIGGER_CHECK_HASH_CHARS + 1)
    hashes = list(dict.fromkeys(item_key_hash(key) for key in keys))[:room]
    return " ".join([stamp, *hashes])


def parse_seen(value: str | None) -> tuple[datetime, frozenset[str]] | None:
    """Read a ``seen`` label, or ``None`` when it is missing or malformed."""
    if not value or len(value) > TRIGGER_CHECK_LABEL_MAX_LENGTH:
        return None
    stamp, *hashes = value.split(" ")
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if moment.tzinfo is None or not all(_HASH.fullmatch(item) for item in hashes):
        return None
    return moment, frozenset(hashes)


def valid_seen(
    value: str | None, last_run_at: int | None
) -> tuple[datetime, frozenset[str]] | None:
    """The check time and hashes of a ``seen`` label, if a poll was recorded after that check.

    A label whose check had no poll recorded after it, such as a busy-deferred one, is not
    valid: nothing it lists counts as handled, and it does not move the window.
    """
    parsed = parse_seen(value)
    if parsed is None or last_run_at is None:
        return None
    checked_at, hashes = parsed
    if last_run_at < checked_at.timestamp():
        return None
    return checked_at, hashes


def seen_keys(value: str | None, last_run_at: int | None) -> frozenset[str]:
    """The hashes a ``seen`` label counts as handled, or none when the label is not valid."""
    seen = valid_seen(value, last_run_at)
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
