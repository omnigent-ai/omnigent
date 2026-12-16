"""Pure helpers for the trigger check, a no-model pre-check before a trigger automation's poll.

The check asks a deployment-registered adapter for one coarse MCP call that answers "is
anything new in this trigger's scope since the last check?". It over-approximates: it never
evaluates the trigger's conditions, and it never moves the agent's own cursor.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, Protocol

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN

if TYPE_CHECKING:
    from omnigent.entities import ScheduledTask

# Prefixes of the per-trigger labels on the manager session. Each label name ends with a digest of
# the trigger's task ID, so triggers that share one manager keep separate state.
TRIGGER_CHECK_SINCE_LABEL_PREFIX = "omnigent.trigger_check.since."
TRIGGER_CHECK_SEEN_LABEL_PREFIX = "omnigent.trigger_check.seen."
TRIGGER_CHECK_ACCEPTED_LABEL_PREFIX = "omnigent.trigger_check.accepted."
# Hex characters of the task ID's SHA-256 that name its two labels.
TRIGGER_CHECK_TASK_DIGEST_CHARS = 16
# Label values are stored with this cap.
# Each reported key is kept as this many hex characters of its SHA-256.
TRIGGER_CHECK_HASH_CHARS = 10
# Characters of the trigger configuration's digest that prefix each stored label value.
TRIGGER_CHECK_FINGERPRINT_CHARS = 8
# Calls one check may make: one per scope entry for a source with no cross-scope search.
TRIGGER_CHECK_MAX_CALLS = 5
# Keys a check can record in the seen label, the most its 256-character cap holds.
TRIGGER_CHECK_MAX_RECORDED_KEYS = 20
# Items requested per check; a result short of this page is complete without a count.
TRIGGER_CHECK_PAGE_SIZE = 20
# Queries start this long before the later of the stored check times. It matches the manager
# template's search overlap, so an item indexed a few minutes late is still in the next window.
TRIGGER_CHECK_OVERLAP = timedelta(seconds=300)
# Each accepted poll covers at most ten items; larger results retain poll debt.
TRIGGER_CHECK_MAX_HANDLED_PER_POLL = 10
# The window with no valid check time, matching the lookback the trigger prompt names.
# A poll is sent when the last recorded poll is at least this old, so a quiet source never stalls.
# These are the defaults; a deployment can change them, within the bounds below.
TRIGGER_CHECK_MAX_SKIP_SECONDS = 60 * 60
# The base poll interval of a due trigger; the safety net is never shorter than it.
TRIGGER_POLL_SECONDS = 2 * 60

# A deployment's per-trigger check cadence, clamped: a check may run at most
# this often, and no closer than this together.
TRIGGER_CHECK_SECONDS_MIN = 30
TRIGGER_CHECK_SECONDS_MAX = 600
TRIGGER_CHECK_MAX_SKIP_MIN_SECONDS = 300
TRIGGER_CHECK_MAX_SKIP_MAX_SECONDS = 86400
# Bounds the whole check: identity entry, its runner calls and the adapter, and identity exit.
TRIGGER_CHECK_TIMEOUT_SECONDS = 20.0
# A runner reply larger than this is never parsed; the check takes it as no answer. The
# runner sends only the source's search tools and the reply fields an adapter reads, as
# one JSON value the server decodes once: a page of item identities and times is a few
# kilobytes, so the bound keeps that one decode small.
TRIGGER_CHECK_RESPONSE_MAX_BYTES = 32 * 1024
# The request field naming what the runner may send back, and the header a runner sets on
# a reply it cut down that way. A reply without the header is never decoded.
TRIGGER_CHECK_REQUEST_FIELD = "trigger_check"
TRIGGER_CHECK_PROJECTED_HEADER = "x-omnigent-trigger-check"
# Bounds on one request's tool names and reply-field selection.
TRIGGER_CHECK_MAX_REQUEST_TOOLS = 16
# Bounds on the runner's own work for one projection: the tool output text it decodes
# and the values it walks. Past either, the reply is no answer, never a partial one.
TRIGGER_CHECK_MAX_TOOL_OUTPUT_CHARS = 4 * 1024 * 1024
TRIGGER_CHECK_MAX_PROJECTED_VALUES = 20_000
TRIGGER_CHECK_MAX_REPLY_FIELDS = 64
TRIGGER_CHECK_MAX_REPLY_DEPTH = 4
# A reply with more records than this, or with keys beyond this many bytes, is refused
# rather than read: certifying completeness over part of a larger page would hide the rest.
TRIGGER_CHECK_MAX_RECORDS = 200
TRIGGER_CHECK_MAX_RESULT_BYTES = 16 * 1024
# The most keys one check's combined answer may hold, bounding the on-loop work that
# follows (combination, hashing and label arithmetic) whatever one reply claimed.
TRIGGER_CHECK_MAX_COMBINED_KEYS = TRIGGER_CHECK_MAX_CALLS * TRIGGER_CHECK_PAGE_SIZE
# A tool listing longer than this is no answer either, so one listing stays bounded.
TRIGGER_CHECK_MAX_TOOLS = 500
# Seconds past that deadline before the scheduler gives up a pending check on its own.
TRIGGER_CHECK_BACKSTOP_MARGIN_SECONDS = 10
# Checks that may run at once in one server process. A poll beyond that is sent without a check.
TRIGGER_CHECK_MAX_IN_FLIGHT = 8
# Fields of a trigger header that decide what is searched; a change to any restarts the check.
TRIGGER_CONFIG_FINGERPRINT_FIELDS = ("source", "event", "scope", "scopeOperator")
_TRIGGER_HEADER = re.compile(r"^<!-- omnigent-trigger v(\d+) ([^\n]*) -->\n")
_HASH = re.compile(rf"[0-9a-f]{{{TRIGGER_CHECK_HASH_CHARS}}}")
_FINGERPRINT = re.compile(rf"[0-9a-f]{{{TRIGGER_CHECK_FINGERPRINT_CHARS}}}")


@dataclass(frozen=True)
class PlannedCall:
    """One MCP tool call that answers a trigger check, by its namespaced tool name.

    ``page_size`` is the number of items the call asked for, or ``None`` when the schema
    offered no page-size argument. ``versioned`` is true when items must be keyed by their
    update time, since the search finds objects by an update rather than a creation.
    ``reply_fields`` names the parts of the tool's reply the adapter reads.
    """

    tool_name: str
    arguments: dict[str, Any]
    page_size: int | None = None
    versioned: bool = False
    # The reply fields the adapter reads (see ``project_reply``); the runner sends only
    # these. A call without a selection is never made.
    reply_fields: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class CheckResult:
    """The items a check's search returned.

    ``keys`` identify every returned item. ``complete`` is true only when the result is
    known to hold every match.
    """

    keys: tuple[str, ...]
    complete: bool


# A plan is one call, several calls (one per scope entry), or nothing.
PlanResult = PlannedCall | Sequence[PlannedCall] | None


def plan_calls(plan: PlanResult) -> tuple[PlannedCall, ...]:
    """The calls a plan makes, in order: none for ``None``, one for a bare call."""
    if plan is None:
        return ()
    if isinstance(plan, PlannedCall):
        return (plan,)
    return tuple(plan)


def combine_results(results: Sequence[CheckResult]) -> CheckResult:
    """One result for a check's calls: the union of their keys, complete only if every call is.

    An adapter gives keys unique across its calls (for example by including the scope entry in
    a key); a key that still repeats is counted once.
    """
    keys = tuple(dict.fromkeys(key for result in results for key in result.keys))
    return CheckResult(keys, all(result.complete for result in results))


class TriggerCheckAdapter(Protocol):
    """Plans and interprets a trigger check for one trigger source.

    ``search_tool_names`` is optional: it names the bare tools the adapter may search
    with for a configuration, so a caller can tell a session that lacks the source's
    tool from one whose listing the adapter declined for another reason (ambiguity, an
    unusable schema, an unsupported configuration). An adapter without it never
    authorizes the harness fallback.
    """

    def search_tool_names(self, config: Mapping[str, Any], /) -> tuple[str, ...]:
        """The bare tool names this adapter may search with, or empty for none."""
        ...

    def plan(
        self,
        config: Mapping[str, Any],
        tools: Sequence[Mapping[str, Any]],
        since: datetime,
        now: datetime,
        /,
    ) -> PlanResult:
        """Return the calls that check for items after ``since``, or ``None`` to poll normally.

        A source with no cross-scope search returns one call per scope entry, at most
        ``TRIGGER_CHECK_MAX_CALLS``. ``config`` is the parsed trigger header and ``tools`` the
        session's tool schemas, whose ``name`` is namespaced as ``<server>__<tool>``. ``now`` is
        the check's start.
        """
        ...

    def items(self, output: Any, since: datetime, call: PlannedCall, /) -> CheckResult | None:
        """The items in ``output``, or ``None`` when it cannot tell.

        ``call`` is the planned call that produced ``output``: its ``page_size`` says what
        page was requested, and its ``versioned`` flag says whether keys must carry the
        item's update time. Keys must be unique across a plan's calls, so a key that names
        a scope entry includes it.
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


# A trigger source may also be served by servers named for its vendor.
_SOURCE_NAME_ALIASES = {"jira": ("jira", "atlassian")}


def server_matches_source(server_name: str, source: str) -> bool:
    """Whether a configured server's name serves ``source``, case-insensitively.

    The source may appear anywhere in the name, so ``team-github`` serves ``github``;
    ``jira`` also matches servers named for Atlassian.
    """
    lowered = server_name.lower()
    names = _SOURCE_NAME_ALIASES.get(source.lower(), (source.lower(),))
    return any(name in lowered for name in names)


# The namespace of a harness-configured tool, ``harness_mcp__<server>__<tool>``.
HARNESS_MCP_TOOL_PREFIX = "harness_mcp__"


def check_tool_parts(tool_name: str) -> tuple[str, str] | None:
    """The (server, tool) of a listed tool name a check may use, or ``None``.

    A session tool is ``<server>__<tool>`` and a harness tool
    ``harness_mcp__<server>__<tool>``. A name with any other number of ``__``
    separators, such as a tool whose own name holds one, does not say which part is
    the operation a call runs, so it never serves a check.
    """
    rest = tool_name.removeprefix(HARNESS_MCP_TOOL_PREFIX)
    parts = rest.split("__")
    if len(parts) != 2 or not all(parts):
        return None
    return parts[0], parts[1]


def check_tool_allowed(tool_name: str, source: str, tools: Collection[str]) -> bool:
    """Whether a check for ``source`` may call ``tool_name``: one of ``tools``, by its
    exact name, on a server named for the source."""
    parts = check_tool_parts(tool_name)
    return parts is not None and server_matches_source(parts[0], source) and parts[1] in tools


def tools_serving_source(
    tools: Sequence[Mapping[str, Any]], source: str
) -> list[Mapping[str, Any]]:
    """The listed tools whose server namespace serves ``source``.

    A tool name alone says nothing of which source answers it, so a tool without a
    server namespace, from a server named for another source, or whose name does
    not split into exactly a server and a tool, never certifies one.
    """
    serving: list[Mapping[str, Any]] = []
    for tool in tools:
        name = tool.get("name")
        parts = check_tool_parts(name) if isinstance(name, str) else None
        if parts is not None and server_matches_source(parts[0], source):
            serving.append(tool)
    return serving


@dataclass(frozen=True)
class TriggerCheckRequest:
    """What a check lets the runner send back: the source's named tools, or chosen fields.

    A listing keeps only ``tools`` (bare names) of servers named for ``source``; a call's
    output keeps only ``reply_fields``. The runner reads it from the request's
    ``TRIGGER_CHECK_REQUEST_FIELD``.
    """

    source: str
    tools: tuple[str, ...] = ()
    reply_fields: Mapping[str, Any] | None = None

    def to_json(self) -> dict[str, Any]:
        body: dict[str, Any] = {"source": self.source}
        if self.tools:
            body["tools"] = list(self.tools)
        if self.reply_fields is not None:
            body["reply_fields"] = self.reply_fields
        return body


def parse_trigger_check_request(value: object) -> TriggerCheckRequest | None:
    """The request a check sent, or ``None`` when it is absent or not within bounds."""
    if not isinstance(value, Mapping):
        return None
    source, tools, fields = value.get("source"), value.get("tools", []), value.get("reply_fields")
    if not isinstance(source, str) or not source:
        return None
    if (
        not isinstance(tools, list)
        or len(tools) > TRIGGER_CHECK_MAX_REQUEST_TOOLS
        or not all(isinstance(tool, str) and tool for tool in tools)
    ):
        return None
    if fields is not None and not reply_fields_valid(fields):
        return None
    if not tools and fields is None:
        return None
    return TriggerCheckRequest(source, tuple(tools), fields)


def reply_fields_valid(fields: object) -> bool:
    """Whether ``fields`` is a bounded selection: names mapped to ``True`` or a nested one."""
    names = 0

    def valid(node: object, depth: int) -> bool:
        nonlocal names
        if not isinstance(node, Mapping) or not node or depth > TRIGGER_CHECK_MAX_REPLY_DEPTH:
            return False
        for name, nested in node.items():
            names += 1
            if names > TRIGGER_CHECK_MAX_REPLY_FIELDS or not isinstance(name, str):
                return False
            if nested is not True and not valid(nested, depth + 1):
                return False
        return True

    return valid(fields, 1)


class ReplyTooLarge(ValueError):
    """A projection that would walk more values than ``TRIGGER_CHECK_MAX_PROJECTED_VALUES``."""


def project_reply(value: Any, fields: Mapping[str, Any]) -> Any:
    """``value`` with only the selected fields of each object, applied through lists.

    A field selected with ``True`` keeps its value whole and a nested selection applies
    to it; a list applies the selection to each element, and any other value is kept,
    so an adapter reads the same shape, types and completeness fields as in the full
    reply. Pure Python, so a worker thread running it yields the interpreter.

    :raises ReplyTooLarge: When the walk passes ``TRIGGER_CHECK_MAX_PROJECTED_VALUES``.
    """
    remaining = [TRIGGER_CHECK_MAX_PROJECTED_VALUES]

    def walk(node: Any, selection: Mapping[str, Any]) -> Any:
        remaining[0] -= 1
        if remaining[0] < 0:
            raise ReplyTooLarge
        if isinstance(node, list):
            return [walk(element, selection) for element in node]
        if isinstance(node, Mapping):
            return {
                name: node[name] if nested is True else walk(node[name], nested)
                for name, nested in selection.items()
                if name in node
            }
        return node

    return walk(value, fields)


def project_tool_output(output: Any, fields: Mapping[str, Any]) -> Any:
    """A tool output cut down to ``fields``, as a JSON value rather than JSON text.

    The runner decodes JSON text once, so the server decodes the reply once and an
    adapter never decodes the output again. Text that is not JSON has no fields to
    select and is kept as it is; the server reads no more of a reply than
    ``TRIGGER_CHECK_RESPONSE_MAX_BYTES`` either way.
    """
    if isinstance(output, str):
        if len(output) > TRIGGER_CHECK_MAX_TOOL_OUTPUT_CHARS:
            return None
        try:
            output = json.loads(output)
        except ValueError:
            return output
    try:
        return project_reply(output, fields)
    except (ReplyTooLarge, RecursionError):
        return None


def render_check_output(output: Any, fields: Mapping[str, Any] | None) -> bytes:
    """The runner's whole reply to a check's call: its projected output, encoded.

    Encoded here, off the runner's loop; a reply the server would not read (over
    ``TRIGGER_CHECK_RESPONSE_MAX_BYTES``, or not JSON-encodable) carries no output, so
    the check is inconclusive instead of reading a truncated answer.
    """
    projected = None if fields is None else project_tool_output(output, fields)
    try:
        body = json.dumps(
            {"result": {"output": projected}},
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError):
        body = b""
    if not body or len(body) > TRIGGER_CHECK_RESPONSE_MAX_BYTES:
        return b'{"result":{"output":null}}'
    return body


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


def declared_search_tools(
    adapter: TriggerCheckAdapter, config: Mapping[str, Any]
) -> tuple[str, ...] | None:
    """The bare tool names the adapter may search with, or ``None`` when it does not say.

    An adapter without the optional hook, or one naming no tool for a configuration,
    never authorizes the harness fallback, so a deployment adapter that declines keeps
    polling as before.
    """
    declare = getattr(adapter, "search_tool_names", None)
    if declare is None:
        return None
    names = declare(config)
    if not isinstance(names, tuple) or not all(isinstance(name, str) for name in names):
        return None
    return names


def part_within_bounds(keys: Sequence[str]) -> bool:
    """Whether one deployment adapter's part fits the per-part bounds a check reads.

    The shipped adapters enforce ``result_within_bounds`` themselves; this central
    bound keeps the record and byte guarantees for one that does not.
    """
    if len(keys) > TRIGGER_CHECK_MAX_RECORDS:
        return False
    return _keys_within_bytes(keys)


def _keys_within_bytes(keys: Sequence[str]) -> bool:
    """Whether the keys fit ``TRIGGER_CHECK_MAX_RESULT_BYTES`` in UTF-8, stopping early.

    A key's characters never outnumber its bytes, so an over-long key is refused before
    it is encoded, and the running total stops at the first key past the bound.
    """
    total = 0
    for key in keys:
        if len(key) > TRIGGER_CHECK_MAX_RESULT_BYTES - total:
            return False
        total += len(key.encode("utf-8"))
        if total > TRIGGER_CHECK_MAX_RESULT_BYTES:
            return False
    return True


def result_within_bounds(keys: Sequence[str], call: PlannedCall) -> bool:
    """Whether one reply's keys fit the bounds a check may read.

    Every adapter keys one item per record, so the key count is the record count.
    Pagination metadata is not trusted to say so: a page longer than the requested size
    is refused even when the reply claims no more pages, and key sizes are counted in
    UTF-8 bytes.
    """
    if len(keys) > TRIGGER_CHECK_MAX_RECORDS:
        return False
    if call.page_size is not None and len(keys) > call.page_size:
        return False
    return _keys_within_bytes(keys)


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


# A trigger header larger than this is not parsed or fingerprinted: the scheduler
# reads it on its event loop, so the bound keeps both off unbounded input.
TRIGGER_HEADER_MAX_BYTES = 8 * 1024
# The fingerprint's inputs are bounded by the same byte bound, applied to their
# serialized form.
TRIGGER_FINGERPRINT_MAX_BYTES = 2 * 1024
#: The only trigger header version the form and the check both understand.
TRIGGER_HEADER_VERSION = 1
#: The longest body a check will certify: beyond it, hashing is not worth doing.
TRIGGER_CERTIFIABLE_BODY_MAX_BYTES = 128 * 1024


def _match_trigger_header(prompt: str) -> tuple[str, str, int] | None:
    """The prompt's trigger header as (version, payload, body), or ``None``.

    Only the opening header line is bounded, not the prompt: rendered template bodies
    run long, so a prompt longer than ``TRIGGER_HEADER_MAX_BYTES`` still parses while
    its first line ends within the bound. A header line that reaches past the bound
    reads as malformed — the check is skipped and the normal poll is sent, without
    scanning or copying the rest.
    """
    if (
        len(prompt) > TRIGGER_HEADER_MAX_BYTES
        and prompt.find("\n", 0, TRIGGER_HEADER_MAX_BYTES) < 0
    ):
        return None
    match = _TRIGGER_HEADER.match(prompt)
    if match is None:
        return None
    # The version stays a literal: a malformed or enormous digit string is a
    # mismatch, never an unbounded integer conversion.
    payload: str = match[2]
    return match[1], payload, match.end()


def parse_trigger_config(prompt: str) -> dict[str, Any] | None:
    """The trigger header's JSON object in ``prompt``, or ``None`` if missing or malformed."""
    match = _match_trigger_header(prompt)
    if match is None:
        return None
    try:
        config = json.loads(match[1])
    except ValueError:
        return None
    return config if isinstance(config, dict) else None


def trigger_body_fingerprint(config: Mapping[str, Any], body: str) -> str:
    """The trigger form's edit-detection hash of a configuration and the body it rendered.

    Matches the form's cyrb53 over UTF-16 code units, so the server certifies exactly
    the prompts the form generated. Change detection only, not a security boundary.
    """
    text = (json.dumps(config, separators=(",", ":"), ensure_ascii=False) + "\n" + body).encode(
        "utf-16-le"
    )
    h1, h2 = 0xDEADBEEF, 0x41C6CE57
    for offset in range(0, len(text), 2):
        code = int.from_bytes(text[offset : offset + 2], "little")
        h1 = ((h1 ^ code) * 2654435761) & 0xFFFFFFFF
        h2 = ((h2 ^ code) * 1597334677) & 0xFFFFFFFF
    h1 = (((h1 ^ (h1 >> 16)) * 2246822507) ^ ((h2 ^ (h2 >> 13)) * 3266489909)) & 0xFFFFFFFF
    h2 = (((h2 ^ (h2 >> 16)) * 2246822507) ^ ((h1 ^ (h1 >> 13)) * 3266489909)) & 0xFFFFFFFF
    return f"{((h2 & 2097151) << 32) + h1:014x}"


def trigger_prompt_certifiable(prompt: str) -> str | None:
    """Why a check may not certify ``prompt``, or ``None`` when it is a generated prompt.

    A check answers for the configuration the trigger form saved, so it certifies
    only supported header versions whose stored fingerprint still matches the
    configuration and the body it rendered — the same integrity the form's edit
    detection applies, over a body no longer than the certification bound.
    Anything else — a newer version, a body edited as free text, an oversized
    body, a missing or unverifiable fingerprint — is a reason to poll normally.
    """
    match = _match_trigger_header(prompt)
    if match is None:
        return "prompt_unreadable"
    version, payload, body_start = match
    if version != str(TRIGGER_HEADER_VERSION):
        return "prompt_version_unsupported"
    try:
        config = json.loads(payload)
    except ValueError:
        return "prompt_unreadable"
    if not isinstance(config, dict):
        return "prompt_unreadable"
    stored = config.get("fingerprint")
    if not isinstance(stored, str):
        return "prompt_unverifiable"
    if len(prompt) - body_start > TRIGGER_CERTIFIABLE_BODY_MAX_BYTES:
        # The bound is checked before the body is sliced or hashed, so the
        # certification work stays bounded whatever the prompt holds.
        return "prompt_oversized"
    rendered = {key: value for key, value in config.items() if key != "fingerprint"}
    if trigger_body_fingerprint(rendered, prompt[body_start:]) != stored:
        return "prompt_edited"
    return None


def trigger_config_fingerprint(config: Mapping[str, Any]) -> str:
    """A short digest of the header fields that define what a check searches.

    Stored state is bound to it: state written for one configuration is ignored under
    another. Fields whose serialized form exceeds ``TRIGGER_FINGERPRINT_MAX_BYTES``
    digest as that fact, so an unbounded scope cannot grow the fingerprint's work.
    """
    fields: dict[str, Any] = {}
    for name in TRIGGER_CONFIG_FINGERPRINT_FIELDS:
        value = config.get(name)
        if value is None:
            fields[name] = None
            continue
        serialized = json.dumps(value, sort_keys=True, separators=(",", ":"))
        fields[name] = (
            # A field larger than the fingerprint bound is digested by its
            # content, never by its length: two equal-length scopes are different
            # scopes, and the 8 KiB header cap already bounds the work.
            f"<sha256:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}>"
            if len(serialized) > TRIGGER_FINGERPRINT_MAX_BYTES
            else value
        )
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


def trigger_check_label_keys(task_id: str) -> tuple[str, str]:
    """The (since, seen) label keys that hold the check state of the task ``task_id``."""
    digest = hashlib.sha256(task_id.encode()).hexdigest()[:TRIGGER_CHECK_TASK_DIGEST_CHARS]
    return (
        f"{TRIGGER_CHECK_SINCE_LABEL_PREFIX}{digest}",
        f"{TRIGGER_CHECK_SEEN_LABEL_PREFIX}{digest}",
    )


def trigger_check_accepted_key(task_id: str) -> str:
    """The label key holding the run that accepted the task's latest delivered prompt."""
    digest = hashlib.sha256(task_id.encode()).hexdigest()[:TRIGGER_CHECK_TASK_DIGEST_CHARS]
    return f"{TRIGGER_CHECK_ACCEPTED_LABEL_PREFIX}{digest}"


def format_accepted(fingerprint: str, run_id: str, fired_at: int, count: int) -> str:
    """The accepted label: fingerprint, the run that took a prompt, its start, and
    how many accepted polls this configuration has delivered."""
    return f"{fingerprint} {run_id} {fired_at} {count}"


def parse_accepted(value: str | None, fingerprint: str) -> tuple[str, int, int] | None:
    """The (run id, start time, acceptance count) an accepted label under
    ``fingerprint`` names, or ``None`` — another configuration's evidence is none."""
    if not value or len(value) > LABEL_VALUE_MAX_LEN:
        return None
    tokens = value.split(" ")
    if len(tokens) != 4 or tokens[0] != fingerprint:
        return None
    run_id, stamp, count = tokens[1], tokens[2], tokens[3]
    if not run_id or not stamp.isdigit() or not count.isdigit():
        return None
    return run_id, int(stamp), int(count)


def format_since(now: int, fingerprint: str) -> str:
    """The ``since`` label: the configuration's fingerprint, then the check's start time."""
    return f"{fingerprint} {format_check_time(now)}"


def parse_since(value: str | None, fingerprint: str) -> datetime | None:
    """The check time of a ``since`` label written under ``fingerprint``, else ``None``."""
    if not value or len(value) > LABEL_VALUE_MAX_LEN:
        return None
    label_fingerprint, _, stamp = value.partition(" ")
    if label_fingerprint != fingerprint:
        return None
    return _check_time(stamp)


def query_since(
    since_label: str | None,
    seen_label: str | None,
    accepted_label: str | None,
    now: int,
    fingerprint: str,
    last_poll_at: int | None,
) -> datetime | None:
    """The window a search starts at.

    Anchored at the since time, a valid seen time or the accepted poll's
    start, less the overlap; an uncovered pending debt clamps the start to
    its searched-from bound.
    """
    limit = datetime.fromtimestamp(now, tz=UTC)
    starts: list[datetime] = []
    since = parse_since(since_label, fingerprint)
    if since is not None and since <= limit:
        starts.append(since)
    seen = valid_seen(seen_label, accepted_label, fingerprint)
    if seen is not None and seen[0] <= limit:
        starts.append(seen[0])
    if not starts:
        if last_poll_at is None:
            return None
        starts.append(datetime.fromtimestamp(last_poll_at, tz=UTC))
    start = max(starts) - TRIGGER_CHECK_OVERLAP
    pending = parse_seen(seen_label, fingerprint)
    if pending is not None and seen is None:
        # Pending debt keeps the window at the bound its search covered; without
        # a recorded bound there is no trustworthy window, and the caller polls.
        searched_from = pending[4]
        if searched_from is None:
            return None
        if searched_from <= limit:
            start = min(start, searched_from)
    return start


def trigger_check_wanted(
    task: ScheduledTask, now: int, max_skip_seconds: int = TRIGGER_CHECK_MAX_SKIP_SECONDS
) -> bool:
    """Whether a due poll of ``task`` may be checked, without any I/O.

    The source needs a registered adapter, the task needs a session, and a poll must
    have been recorded within the safety-net window, ``max_skip_seconds`` long.
    """
    config = parse_trigger_config(task.prompt)
    if config is None or trigger_check_adapter(config.get("source")) is None:
        return False
    if task.session_id is None or task.last_run_at is None:
        return False
    return now - task.last_run_at < max_skip_seconds


def item_key_hash(key: str) -> str:
    """The stored form of an item key: the first hex characters of its SHA-256."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:TRIGGER_CHECK_HASH_CHARS]


def _seen_prefix(
    fingerprint: str,
    now: int,
    polls_needed: int,
    accepted_base: int,
    searched_from: int | None,
) -> str:
    """The seen label's head, before the key hashes."""
    bound = "" if searched_from is None else f" {format_check_time(searched_from)}"
    return f"{fingerprint} {format_check_time(now)} {polls_needed} {accepted_base}{bound}"


def seen_label_room(
    fingerprint: str,
    polls_needed: int = 1,
    accepted_base: int = 0,
    *,
    searched_from: int | None = None,
) -> int:
    """How many key hashes a seen label with this prefix can hold.

    The fire path refuses to write a state whose hashes would not all fit, so the
    label is never silently cut: a cut record would hide the keys it dropped.
    """
    prefix = _seen_prefix(fingerprint, 0, polls_needed, accepted_base, searched_from)
    return (LABEL_VALUE_MAX_LEN - len(prefix)) // (TRIGGER_CHECK_HASH_CHARS + 1)


def format_seen(
    now: int,
    keys: Sequence[str],
    fingerprint: str,
    *,
    polls_needed: int = 1,
    accepted_base: int = 0,
    searched_from: int | None = None,
) -> str:
    """The ``seen`` label for a sent check: fingerprint, check time, the accepted-poll
    deficit, the acceptance count it is measured from, the lower bound the check
    actually searched from, then the keys' hashes.

    One poll handles at most ``TRIGGER_CHECK_MAX_HANDLED_PER_POLL`` items, so a
    check that finds more records how many accepted polls must follow before its
    keys count as handled. While that debt is outstanding the search keeps
    starting at the recorded bound, so nothing the finding search covered can
    fall out of a later one. The hash list is cut so the value stays within the
    label cap, keeping the first keys.
    """
    prefix = _seen_prefix(fingerprint, now, polls_needed, accepted_base, searched_from)
    room = seen_label_room(fingerprint, polls_needed, accepted_base, searched_from=searched_from)
    hashes = list(dict.fromkeys(item_key_hash(key) for key in keys))[:room]
    return " ".join([prefix, *hashes])


def parse_seen(
    value: str | None, fingerprint: str
) -> tuple[datetime, frozenset[str], int, int, datetime | None] | None:
    """Read a ``seen`` label written under ``fingerprint``, or ``None`` when it is not usable.

    The fifth field, when it parses as a time, is the lower bound the check that
    wrote the state actually searched from. A label without it carries no
    trustworthy bound: its debt cannot keep a search conservative.
    """
    if not value or len(value) > LABEL_VALUE_MAX_LEN:
        return None
    tokens = value.split(" ")
    if len(tokens) < 4 or tokens[0] != fingerprint:
        return None
    stamp, polls, base, rest = tokens[1], tokens[2], tokens[3], tokens[4:]
    moment = _check_time(stamp)
    if moment is None or not polls.isdigit() or not base.isdigit():
        return None
    searched_from = None
    if rest and _check_time(rest[0]) is not None:
        searched_from = _check_time(rest[0])
        rest = rest[1:]
    if not all(_HASH.fullmatch(item) for item in rest):
        return None
    return moment, frozenset(rest), int(polls), int(base), searched_from


def valid_seen(
    seen_label: str | None, accepted_label: str | None, fingerprint: str
) -> tuple[datetime, frozenset[str]] | None:
    """The check time and hashes of a ``seen`` label, once its accepted polls are counted.

    A check's keys count as handled only after the manager was actually polled
    enough times to handle them: the seen state names how many accepted polls it
    needs and the acceptance count it started from, and the accepted label under
    the same fingerprint counts upward from there. A failed dispatch, a refusal or
    another configuration's acceptance does not validate the label, so nothing it
    lists counts as handled and it does not move the window.
    """
    parsed = parse_seen(seen_label, fingerprint)
    accepted = parse_accepted(accepted_label, fingerprint)
    if parsed is None or accepted is None:
        return None
    checked_at, hashes, polls_needed, accepted_base, _searched_from = parsed
    _run_id, _started_at, count = accepted
    # A zero-poll state is the unresolved marker: a search whose result could not
    # be recorded. No acceptance count ever covers it.
    if polls_needed == 0 or count - accepted_base < polls_needed:
        return None
    return checked_at, hashes


def seen_keys(
    seen_label: str | None, accepted_label: str | None, fingerprint: str
) -> frozenset[str]:
    """The hashes a ``seen`` label counts as handled, or none when the label is not valid."""
    seen = valid_seen(seen_label, accepted_label, fingerprint)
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


def clamp_check_seconds(value: int) -> int:
    """A per-trigger check cadence within its allowed bounds."""
    return min(max(value, TRIGGER_CHECK_SECONDS_MIN), TRIGGER_CHECK_SECONDS_MAX)


def clamp_check_max_skip_seconds(value: int) -> int:
    """A safety-net window within its bounds."""
    return min(max(value, TRIGGER_CHECK_MAX_SKIP_MIN_SECONDS), TRIGGER_CHECK_MAX_SKIP_MAX_SECONDS)


@dataclass(frozen=True)
class TriggerPollSettings:
    """Polling overrides for one trigger. ``None`` leaves a field to the next source.

    The sources, in order, are the deployment's hook, the server configuration, and then the
    built-in defaults. ``check_enabled`` only restricts: the ``trigger_mcp_check`` feature flag
    must be on, and then ``False`` opts a trigger out. ``True`` or ``None`` never enables a check
    while the feature is off. A deployment rolls out per trigger by turning the feature on and
    answering ``False`` for triggers not yet included.
    """

    check_enabled: bool | None = None
    check_max_skip_seconds: int | None = None
    check_seconds: int | None = None


@dataclass(frozen=True)
class ResolvedTriggerPoll:
    """The clamped check settings in force for one trigger at one time.

    ``check_seconds`` is ``0`` when no cadence applies: the trigger keeps the
    schedule's own due times, and the hook is not consulted for them.
    """

    check_enabled: bool
    check_max_skip_seconds: int
    check_seconds: int


# A deployment's per-trigger settings. Called on every due trigger poll and on each
# schedule computation, so it must be cheap and must not raise.
TriggerPollHook = Callable[["ScheduledTask"], TriggerPollSettings]

_trigger_poll_logger = logging.getLogger(__name__)


def _first(*values: int | bool | None) -> int | bool | None:
    return next((value for value in values if value is not None), None)


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _as_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


class TriggerPollResolver:
    """Resolves each trigger's polling in force: hook, then server defaults, then the feature flag.

    A hook that raises or returns something other than :class:`TriggerPollSettings` is
    treated as unset for that call, and logged once per poll pass.
    """

    def __init__(
        self,
        *,
        feature_enabled: Callable[[], bool],
        defaults: TriggerPollSettings | None = None,
        hook: TriggerPollHook | None = None,
    ) -> None:
        self._feature_enabled = feature_enabled
        self._defaults = defaults if defaults is not None else TriggerPollSettings()
        self._hook = hook
        self._failure_logged_at: int | None = None
        self._flag_failure_logged_at: int | None = None

    def resolve(self, task: ScheduledTask, now: int) -> ResolvedTriggerPoll:
        """The check settings in force for ``task`` at ``now``; cheap, with no I/O.

        The feature flag is read first, and a provider that raises means the
        feature is off for this call: a due poll is never stopped, and a
        delivered prompt is never failed, by the flag's own provider. With the
        flag off the hook is never called and every field takes its inert
        value, so nothing this feature adds changes the trigger's schedule.
        """
        try:
            enabled = self._feature_enabled()
        except Exception:  # noqa: BLE001
            enabled = False
            if self._flag_failure_logged_at != now:
                self._flag_failure_logged_at = now
                _trigger_poll_logger.warning(
                    "The trigger check feature provider raised; the feature is "
                    "off for this poll pass"
                )
        if not enabled:
            return ResolvedTriggerPoll(
                check_enabled=False,
                check_max_skip_seconds=TRIGGER_CHECK_MAX_SKIP_SECONDS,
                check_seconds=0,
            )
        supplied = self._supplied(task, now)
        # The feature flag is a prerequisite: a setting can opt a trigger out, never in.
        restriction = _as_bool(supplied.check_enabled)
        if restriction is None:
            restriction = _as_bool(self._defaults.check_enabled)
        if restriction is False:
            return ResolvedTriggerPoll(
                check_enabled=False,
                check_max_skip_seconds=TRIGGER_CHECK_MAX_SKIP_SECONDS,
                check_seconds=0,
            )
        check_enabled = True
        max_skip = _as_int(supplied.check_max_skip_seconds)
        if max_skip is None:
            max_skip = _as_int(self._defaults.check_max_skip_seconds)
        max_skip_seconds = clamp_check_max_skip_seconds(
            max_skip if max_skip is not None else TRIGGER_CHECK_MAX_SKIP_SECONDS
        )
        cadence = _as_int(supplied.check_seconds)
        if cadence is None:
            cadence = _as_int(self._defaults.check_seconds)
        check_seconds = clamp_check_seconds(cadence) if cadence is not None else 0
        # A safety net shorter than the trigger's own poll interval would never
        # be reached as a skip.
        return ResolvedTriggerPoll(
            check_enabled=check_enabled,
            check_max_skip_seconds=max(max_skip_seconds, TRIGGER_POLL_SECONDS),
            check_seconds=check_seconds,
        )

    def _supplied(self, task: ScheduledTask, now: int) -> TriggerPollSettings:
        if self._hook is None:
            return TriggerPollSettings()
        try:
            supplied = self._hook(task)
        except Exception:  # noqa: BLE001
            supplied = None
        if isinstance(supplied, TriggerPollSettings):
            return supplied
        if self._failure_logged_at != now:
            self._failure_logged_at = now
            _trigger_poll_logger.warning(
                "The trigger poll settings hook failed or returned no settings; "
                "using the defaults for this poll pass"
            )
        return TriggerPollSettings()
