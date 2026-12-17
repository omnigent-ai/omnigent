"""Built-in *global risk score* policy (MCP-agnostic).

A single configurable policy-callable factory, :func:`risk_score_policy`, that
implements the "session risk score" pattern from the sample-policies wishlist:

- **Accrue risk** as the agent takes risky actions. Two sources:
  - *Tool calls* — each call to a configured tool adds points
    (``tool_points``), e.g. a ``web_search`` adds 10. This source needs no
    special support from any tool, so it works out of the box.
  - *Tool results* — a result carrying a sensitive data-classification label
    adds points (``sensitive_labels``), e.g. a result tagged
    ``"Highly Confidential"`` adds 30. The label is read out of the tool's
    result payload (scanning the keys in ``label_keys``), so this works with
    *any* MCP server that annotates its results with a classification field —
    configure ``sensitive_labels`` to match whatever values that server emits.
    (Not every MCP labels its output; when none do, leave ``sensitive_labels``
    empty and rely on ``tool_points`` alone.)
- **Gate sensitive actions** once the accrued score crosses ``threshold``:
  configured ``guarded_tools`` (e.g. ``gmail_message_send``) escalate from
  ALLOW to **ASK** (default) or **DENY**, forcing human oversight on a session
  that has touched enough risky material.

The running score lives in the engine's persisted ``session_state`` under
``state_key`` (default ``"risk_score"``) and is bumped via ``increment``
state-updates, so it accumulates across turns. A per-actor starting offset
(``initial_scores_by_actor``, keyed on ``context.actor.run_as``) lets you
"start a session at higher risk" for specific users without writing Python —
something a single global ``threshold`` can't express. (A flat, all-users
offset is intentionally omitted: it would be mathematically identical to
lowering ``threshold`` by the same amount.)

**Tool matching is MCP-agnostic.** A configured tool name matches the raw event
tool when they are equal *or* the raw name ends with ``"__" + name`` — so
``"gmail_message_send"`` matches ``"mcp__google__gmail_message_send"``,
``"google__gmail_message_send"``, and the bare ``"gmail_message_send"`` alike,
with no server-prefix configuration.

This factory must be referenced via ``function: {path, arguments}`` with a
non-empty ``arguments`` block (the registry declares it ``kind: "factory"``).

YAML usage::

    policies:
      session_risk:
        type: function
        function:
          path: omnigent.policies.builtins.risk_score.risk_score_policy
          arguments:
            threshold: 50
            tool_points: {web_search: 10, fetch: 5}
            # Only if your MCP annotates results with these exact label values.
            sensitive_labels: {"Highly Confidential": 30, RESTRICTED: 30}
            guarded_tools: [gmail_message_send, drive_permission_create]
            escalate_action: ASK
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, cast

from omnigent.policies.schema import PolicyEvent, PolicyResponse, StateUpdateEntry

_log = logging.getLogger(__name__)

# ── Constants ─────────────────────────────────────────────────────────────────

# Default session-state key holding the running score. Public: it surfaces in
# the conversation's persisted ``session_state`` and callers may inspect it.
DEFAULT_RISK_STATE_KEY = "risk_score"

# Result-payload keys whose string value is treated as a data-classification /
# DLP sensitivity label. Drive results use ``label_classification``; the others
# cover common variants so the policy works across MCP servers.
_DEFAULT_LABEL_KEYS: tuple[str, ...] = (
    "label_classification",
    "classification",
    "sensitivity",
    "sensitivity_label",
    "dlp_label",
)

# Max recursion depth when scanning a tool-result payload for labels. Bounds the
# walk so a crafted, deeply-nested MCP response can't exhaust the Python stack;
# real results are only a few levels deep. Truncating is fail-safe here — an
# unscanned label simply adds no risk (it never *lowers* the score).
_MAX_RESULT_SCAN_DEPTH = 20

# Failed JSON decode attempts allowed per segment of a scanned string (see _embedded_json).
# Bounds the work a segment of unclosed brackets causes; other segments are decoded regardless.
_MAX_FAILED_DECODES_PER_SEGMENT = 8

# Characters handed to one embedded-record decode. A larger record is skipped, adding no
# labels — fail-safe for scoring — so one giant embedded record cannot hold the GIL-bound
# C parse. Records this policy reads labels from are configuration-sized, far below it.
_EMBEDDED_DECODE_WINDOW_CHARS = 64 * 1024

# Work allowed for scanning one tool result, across every string and nested record in it:
# characters searched or handed to the decoder, decode attempts, and containers walked.
# Exhausting any of them scores the result as if it carried the riskiest configured label,
# so a result too large to scan can never let a guarded tool through.
_MAX_RESULT_SCAN_CHARS = 16 * 1024 * 1024
_MAX_RESULT_SCAN_DECODES = 32_768
_MAX_RESULT_SCAN_NODES = 262_144


class _ScanBudgetExhausted(Exception):
    """A tool result needs more scanning than :class:`_ScanBudget` allows."""


@dataclass
class _ScanBudget:
    """
    The work left for scanning one tool result; see ``_MAX_RESULT_SCAN_*``.

    :param chars: Characters that may still be searched or handed to the decoder.
    :param decodes: Decode attempts left.
    :param nodes: Dicts and lists left to walk.
    """

    chars: int
    decodes: int
    nodes: int

    @classmethod
    def for_one_result(cls) -> _ScanBudget:
        """A fresh budget for one result."""
        return cls(
            chars=_MAX_RESULT_SCAN_CHARS,
            decodes=_MAX_RESULT_SCAN_DECODES,
            nodes=_MAX_RESULT_SCAN_NODES,
        )

    def charge(self, *, chars: int = 0, decodes: int = 0, nodes: int = 0) -> None:
        """
        Spend work from the budget.

        :raises _ScanBudgetExhausted: When any allowance goes below zero.
        """
        self.chars -= chars
        self.decodes -= decodes
        self.nodes -= nodes
        if self.chars < 0 or self.decodes < 0 or self.nodes < 0:
            raise _ScanBudgetExhausted


# A segment starts at a line whose first character does not continue a JSON block: inner lines of
# a pretty-printed block are indented, close it, or (without indentation) open with a quoted key.
_SEGMENT_BOUNDARY = re.compile(r'\n(?=[^ \t\r\n}\],"])')

_JSON_OPENER = re.compile(r"[\[{]")

# A string field is decoded only when it is serialized JSON, not text that quotes some.
_SERIALIZED_JSON_PREFIX = re.compile(r"\s*[\[{]")

_JSON_DECODER = json.JSONDecoder()

# The two verdicts a guarded tool may escalate to. Validated at factory build.
_VALID_ESCALATIONS = frozenset({"ASK", "DENY"})

_ALLOW: PolicyResponse = {"result": "ALLOW"}


# ── Configuration ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _RiskCfg:
    """
    Resolved risk-score configuration shared by the evaluator's phase handlers.

    :param threshold: Score at/above which ``guarded_tools`` escalate.
    :param tool_points: Canonical tool name → points added on each call, e.g.
        ``{"web_search": 10}``.
    :param sensitive_labels: Lower-cased classification label → points added
        when a ``tool_result`` carries that label, e.g.
        ``{"highly confidential": 30}``.
    :param guarded_tools: Canonical tool names that escalate once the score is
        at/above ``threshold``, e.g. ``{"gmail_message_send"}``.
    :param escalate_action: Verdict for a guarded tool over threshold —
        ``"ASK"`` or ``"DENY"``.
    :param initial_scores_by_actor: ``context.actor.run_as`` email → starting
        offset for that user, e.g. ``{"intern@example.com": 40}``.
    :param state_key: ``session_state`` key holding the running score.
    :param label_keys: Result-payload keys inspected for a classification label.
    :param reason: Human-readable prefix on ASK / DENY escalations.
    """

    threshold: int
    tool_points: dict[str, int]
    sensitive_labels: dict[str, int]
    guarded_tools: frozenset[str]
    escalate_action: str
    initial_scores_by_actor: dict[str, int]
    state_key: str
    label_keys: tuple[str, ...]
    reason: str


# ── Shared helpers ────────────────────────────────────────────────────────────


def _tool_matches(raw_tool: str, name: str) -> bool:
    """
    Check whether a raw event tool name matches a configured (canonical) name.

    MCP-agnostic: matches on exact equality or on a ``"__"``-delimited suffix,
    so ``"gmail_message_send"`` matches ``"mcp__google__gmail_message_send"``
    and the bare name alike, without configuring server prefixes.

    :param raw_tool: Tool name from the event, e.g.
        ``"mcp__google__gmail_message_send"``.
    :param name: Configured canonical tool name, e.g. ``"gmail_message_send"``.
    :returns: ``True`` when *raw_tool* refers to *name*.
    """
    return raw_tool == name or raw_tool.endswith(f"__{name}")


def _points_for_tool(raw_tool: str, tool_points: dict[str, int]) -> int:
    """
    Sum the configured points for a tool call.

    :param raw_tool: Tool name from the event, e.g. ``"mcp__google__fetch"``.
    :param tool_points: Canonical tool name → points mapping.
    :returns: Total points (0 when no configured name matches). When several
        configured names match the same raw tool, their points sum — configure
        distinct names to avoid surprise.
    """
    return sum(points for name, points in tool_points.items() if _tool_matches(raw_tool, name))


def _is_guarded(raw_tool: str, guarded_tools: frozenset[str]) -> bool:
    """
    Check whether a raw event tool is one of the guarded (gated) tools.

    :param raw_tool: Tool name from the event, e.g.
        ``"mcp__google__gmail_message_send"``.
    :param guarded_tools: Configured canonical guarded-tool names.
    :returns: ``True`` when *raw_tool* matches any guarded name.
    """
    return any(_tool_matches(raw_tool, name) for name in guarded_tools)


def _parse_result_payload(data: Any) -> Any:  # type: ignore[explicit-any]
    """
    Extract and parse the tool output from a ``tool_result`` event.

    Handles the server-side shape (``{"result": "<json-or-text>"}``, value
    stringified) and the runner-side shape (raw string / already-structured).

    :param data: The raw ``event["data"]`` on a ``tool_result`` event, e.g.
        ``{"result": '{"label_classification": "internal"}'}``.
    :returns: The parsed structure when the payload was JSON, else the raw value.
    """
    inner = data
    if isinstance(data, dict) and "result" in data:
        inner = data["result"]
    if isinstance(inner, str):
        # RecursionError: a deeply nested string falls back to the raw text, which
        # _collect_text_labels still scans block by block.
        with contextlib.suppress(ValueError, TypeError, RecursionError):
            return json.loads(inner)
    return inner


def _collect_labels(  # type: ignore[explicit-any]
    payload: Any, label_keys: tuple[str, ...], max_depth: int, budget: _ScanBudget
) -> set[str]:
    """
    Recursively collect data-classification labels from a result payload.

    Walks dicts/lists up to *max_depth* and gathers the lower-cased string value
    of any key in *label_keys*. Depth-bounded so a crafted, deeply-nested MCP
    response can't exhaust the recursion stack; unscanned labels simply add no
    risk (fail-safe — the score never drops).

    A string is decoded only where a server puts serialized records: the ``text``
    of an MCP text content block, and a string that itself starts with ``{`` or
    ``[``. Any other string (an email body, a file's content) is data, so label
    JSON it merely quotes is not a label of the result.

    :param payload: Parsed ``tool_result`` payload — dict, list, or scalar, e.g.
        ``{"label_classification": "Highly Confidential"}``.
    :param label_keys: Keys whose string value is a classification label.
    :param max_depth: Remaining levels to descend; decremented per recursion. At
        ``0`` the walk stops.
    :param budget: The work left for scanning this result.
    :returns: Set of lower-cased label strings found under any *label_keys* key.
    :raises _ScanBudgetExhausted: When the result needs more work than *budget* holds.
    """
    if max_depth <= 0:
        return set()
    labels: set[str] = set()
    if isinstance(payload, dict | list):
        budget.charge(nodes=1)
    if isinstance(payload, dict):
        is_text_block = payload.get("type") == "text"
        for key, nested in payload.items():
            if key in label_keys and isinstance(nested, str):
                budget.charge(chars=len(nested))
                if nested.strip():
                    labels.add(nested.strip().lower())
            if not isinstance(nested, str):
                labels.update(_collect_labels(nested, label_keys, max_depth - 1, budget))
            elif (is_text_block and key == "text") or _SERIALIZED_JSON_PREFIX.match(nested):
                labels.update(_collect_text_labels(nested, label_keys, max_depth - 1, budget))
    elif isinstance(payload, list):
        for item in payload:
            if not isinstance(item, str):
                labels.update(_collect_labels(item, label_keys, max_depth - 1, budget))
            elif _SERIALIZED_JSON_PREFIX.match(item):
                labels.update(_collect_text_labels(item, label_keys, max_depth - 1, budget))
    return labels


def _collect_text_labels(
    text: str, label_keys: tuple[str, ...], max_depth: int, budget: _ScanBudget
) -> set[str]:
    """
    Collect labels from the JSON embedded in a result envelope's text.

    :param text: The top-level result text, an MCP text block's ``text``, or a
        string holding serialized JSON.
    :param label_keys: Keys whose string value is a classification label.
    :param max_depth: Remaining levels to descend, as in :func:`_collect_labels`.
    :param budget: The work left for scanning this result.
    :returns: Set of lower-cased label strings found in the embedded JSON.
    :raises _ScanBudgetExhausted: When the result needs more work than *budget* holds.
    """
    labels: set[str] = set()
    for fragment in _embedded_json(text, budget):
        labels.update(_collect_labels(fragment, label_keys, max_depth, budget))
    return labels


def _embedded_json(text: str, budget: _ScanBudget) -> Iterator[Any]:  # type: ignore[explicit-any]
    """
    Decode every JSON object or array embedded in *text*.

    Tool results reach the policy as one string when MCP text blocks are joined with newlines,
    or when JSON follows prose or an ``Error:`` prefix, so ``json.loads`` on the whole string
    fails. The text is split at ``_SEGMENT_BOUNDARY``: a block starts at a line start, and a
    JSON string cannot hold a raw newline. Each segment is decoded on its own, from its first
    ``{`` or ``[`` through the values that follow, so the scan is linear in ``len(text)`` and a
    segment that fails to decode (malformed, or too deeply nested for the decoder) hides no
    other. Decodes read from a chunk of at most twice ``_EMBEDDED_DECODE_WINDOW_CHARS``
    characters that starts at most one window before the record, so a record up to one window
    long always decodes, a record over two windows is skipped rather than parsed, and the
    chunks copied add up to about twice the segment. The whole text is charged to *budget*
    before it is searched, and so is each attempt with the characters it could read.

    :param text: A tool-result string, e.g.
        ``'{"label_classification": "public"}\n{"label_classification": "Highly Confidential"}'``.
    :param budget: The work left for scanning this result.
    :returns: Decoded objects and arrays, in order of appearance.
    :raises _ScanBudgetExhausted: When the text needs more work than *budget* holds.
    """
    # Every character is searched at least once, so the whole text is charged before any
    # search; a text over the budget is never scanned.
    budget.charge(chars=len(text))
    if "{" not in text and "[" not in text:
        return
    segment_start = 0
    boundaries = itertools.chain(
        (match.end() for match in _SEGMENT_BOUNDARY.finditer(text)), (len(text),)
    )
    for segment_end in boundaries:
        failures = 0
        chunk = ""
        chunk_start = 0
        opener = _JSON_OPENER.search(text, segment_start, segment_end)
        while opener is not None and failures < _MAX_FAILED_DECODES_PER_SEGMENT:
            start = opener.start()
            # Re-slice once fewer than a window of chunk is left, so one record's decode
            # can't parse the whole multi-megabyte segment and copies stay linear.
            chunk_end = chunk_start + len(chunk)
            if start + _EMBEDDED_DECODE_WINDOW_CHARS > chunk_end and chunk_end < segment_end:
                chunk_start = start
                chunk = text[start : min(start + 2 * _EMBEDDED_DECODE_WINDOW_CHARS, segment_end)]
            offset = start - chunk_start
            try:
                value, value_end = _JSON_DECODER.raw_decode(chunk, offset)
            except (ValueError, RecursionError):
                budget.charge(chars=len(chunk) - offset, decodes=1)
                failures += 1
                resume_at = start + 1
            else:
                budget.charge(chars=value_end - offset, decodes=1)
                yield value
                resume_at = chunk_start + value_end
            opener = _JSON_OPENER.search(text, resume_at, segment_end)
        segment_start = segment_end


def _current_score(event: PolicyEvent, cfg: _RiskCfg) -> int:
    """
    Compute the session's effective risk score for this event.

    Effective score = this actor's starting offset + the accumulated value
    persisted in ``session_state[state_key]``.

    :param event: The policy event (read for ``session_state`` and the actor).
    :param cfg: Resolved risk configuration.
    :returns: The effective integer score (≥ the actor's offset).
    """
    state = event.get("session_state") or {}
    accumulated_value = state.get(cfg.state_key, 0)
    accumulated = int(accumulated_value) if isinstance(accumulated_value, int | float | str) else 0
    context = event.get("context")
    actor = context.get("actor") if context is not None else None
    run_as = actor.get("run_as", "") if actor is not None else ""
    actor_offset = cfg.initial_scores_by_actor.get(run_as, 0)
    return actor_offset + accumulated


def _increment(state_key: str, points: int) -> PolicyResponse:
    """
    Build an ALLOW response that adds *points* to the running score.

    :param state_key: ``session_state`` key to increment.
    :param points: Points to add (must be > 0; callers gate on this).
    :returns: An ALLOW :class:`PolicyResponse` with one ``increment``
        state-update.
    """
    update: StateUpdateEntry = {"key": state_key, "action": "increment", "value": points}
    return {"result": "ALLOW", "state_updates": [update]}


# ── Phase handlers ────────────────────────────────────────────────────────────


def _decide_tool_call(event: PolicyEvent, cfg: _RiskCfg) -> PolicyResponse | None:
    """
    Gate (when over threshold) or score a ``tool_call`` event.

    Order of precedence: a guarded tool whose session score is already at/above
    ``threshold`` escalates (ASK/DENY) and does **not** score — the escalation
    is the response, and on ASK the engine withholds state-updates anyway.
    Otherwise, if the tool has configured points, accrue them; else abstain.

    :param event: The ``tool_call`` policy event.
    :param cfg: Resolved risk configuration.
    :returns: An escalation, an ALLOW-with-increment, or ``None`` to abstain.
    """
    data = event.get("data")
    if not isinstance(data, dict):
        return None
    raw_tool = data.get("name", "")
    if not raw_tool:
        return None

    if _is_guarded(raw_tool, cfg.guarded_tools):
        score = _current_score(event, cfg)
        if score >= cfg.threshold:
            # ``escalate_action`` is validated to "ASK"/"DENY" at factory build,
            # so the cast to the PolicyResponse ``result`` Literal is sound.
            return cast(
                PolicyResponse,
                {
                    "result": cfg.escalate_action,
                    "reason": (
                        f"{cfg.reason} Session risk score {score} ≥ threshold "
                        f"{cfg.threshold}; {raw_tool} requires review."
                    ),
                },
            )

    points = _points_for_tool(raw_tool, cfg.tool_points)
    if points > 0:
        return _increment(cfg.state_key, points)
    return None


def _decide_tool_result(event: PolicyEvent, cfg: _RiskCfg) -> PolicyResponse | None:
    """
    Accrue risk when a ``tool_result`` carries a sensitive classification label.

    Parses the result payload, collects any classification labels, and adds the
    **maximum** matching label's points (a single result usually carries one
    classification; taking the max avoids double-counting nested copies of the
    same doc).

    :param event: The ``tool_result`` policy event.
    :param cfg: Resolved risk configuration.
    :returns: An ALLOW-with-increment when a sensitive label matched or the result was
        too large to scan, else ``None`` to abstain.
    """
    if not cfg.sensitive_labels:
        return None
    payload = _parse_result_payload(event.get("data"))
    budget = _ScanBudget.for_one_result()
    try:
        if isinstance(payload, str):
            labels = _collect_text_labels(payload, cfg.label_keys, _MAX_RESULT_SCAN_DEPTH, budget)
        else:
            labels = _collect_labels(payload, cfg.label_keys, _MAX_RESULT_SCAN_DEPTH, budget)
    except _ScanBudgetExhausted:
        # Labels past the scanned part are unknown, so score the riskiest configured one.
        points = max(cfg.sensitive_labels.values())
        _log.warning(
            "risk_score: result of tool %r was too large to scan for labels; added %d points"
            " to %r as for its riskiest configured label",
            _result_tool_name(event),
            points,
            cfg.state_key,
        )
        return _increment(cfg.state_key, points)
    matched = sorted(label for label in labels if label in cfg.sensitive_labels)
    if not matched:
        return None
    points = max(cfg.sensitive_labels[label] for label in matched)
    # Label names come from the policy's configuration; result content is never logged.
    _log.info(
        "risk_score: result of tool %r added %d points to %r (sensitive labels: %s)",
        _result_tool_name(event),
        points,
        cfg.state_key,
        matched,
    )
    return _increment(cfg.state_key, points)


def _result_tool_name(event: PolicyEvent) -> str:
    """Name the tool behind a ``tool_result`` event; native hooks carry it in ``request_data``."""
    target = event.get("target")
    if isinstance(target, str) and target:
        return target
    request_data = event.get("request_data")
    name = request_data.get("name") if isinstance(request_data, dict) else None
    return name if isinstance(name, str) else ""


# ── Factory ───────────────────────────────────────────────────────────────────


def risk_score_policy(
    *,
    threshold: int = 50,
    tool_points: dict[str, int] | None = None,
    sensitive_labels: dict[str, int] | None = None,
    guarded_tools: list[str] | None = None,
    escalate_action: str = "ASK",
    initial_scores_by_actor: dict[str, int] | None = None,
    state_key: str = DEFAULT_RISK_STATE_KEY,
    label_keys: list[str] | None = None,
    reason: str = "Elevated session risk.",
) -> Callable[[PolicyEvent], PolicyResponse | None]:
    """
    Build a global session-risk-score policy callable.

    The returned callable accrues a risk score from tool calls and sensitive
    tool results, and escalates guarded tools to ASK/DENY once the score crosses
    ``threshold``. State persists across turns via ``session_state``.

    :param threshold: Score at/above which ``guarded_tools`` escalate. Defaults
        to ``50``.
    :param tool_points: Canonical tool name → points added on each call, e.g.
        ``{"web_search": 10, "fetch": 5}``. ``None`` means no per-call scoring.
    :param sensitive_labels: Data-classification label → points added when a
        ``tool_result`` carries that label, e.g.
        ``{"Highly Confidential": 30, "RESTRICTED": 30}``. Matching is
        case-insensitive. ``None`` means no label-based scoring.
    :param guarded_tools: Canonical tool names gated once the score reaches
        ``threshold``, e.g. ``["gmail_message_send"]``. ``None`` means nothing
        is gated (pure scorer).
    :param escalate_action: Verdict for a guarded tool over threshold —
        ``"ASK"`` (default, human approval) or ``"DENY"`` (hard block).
    :param initial_scores_by_actor: ``context.actor.run_as`` email → starting
        offset, e.g. ``{"contractor@example.com": 40}`` to start that user
        closer to the threshold. ``None`` means no per-actor offset. (A flat,
        all-users offset is intentionally omitted — it would be identical to
        lowering ``threshold``.)
    :param state_key: ``session_state`` key holding the running score. Defaults
        to ``"risk_score"``.
    :param label_keys: Result-payload keys inspected for a classification label.
        ``None`` uses the defaults (``label_classification``, ``classification``,
        ``sensitivity``, ``sensitivity_label``, ``dlp_label``).
    :param reason: Human-readable prefix on ASK / DENY escalations.
    :returns: A one-argument policy callable.
    :raises ValueError: If ``escalate_action`` is not ``"ASK"`` or ``"DENY"``.
    """
    normalized_escalation = escalate_action.strip().upper()
    if normalized_escalation not in _VALID_ESCALATIONS:
        raise ValueError(
            f"risk_score_policy: escalate_action must be one of {sorted(_VALID_ESCALATIONS)}, "
            f"got {escalate_action!r}"
        )
    cfg = _RiskCfg(
        threshold=threshold,
        tool_points=dict(tool_points or {}),
        # Lower-case label keys once so matching against collected labels is
        # case-insensitive without per-event normalization.
        sensitive_labels={k.strip().lower(): v for k, v in (sensitive_labels or {}).items()},
        guarded_tools=frozenset(guarded_tools or []),
        escalate_action=normalized_escalation,
        initial_scores_by_actor=dict(initial_scores_by_actor or {}),
        state_key=state_key,
        label_keys=tuple(label_keys) if label_keys is not None else _DEFAULT_LABEL_KEYS,
        reason=reason,
    )

    def _evaluate(event: PolicyEvent) -> PolicyResponse | None:
        """
        Route a risk event: score/gate tool calls, score sensitive results.

        :param event: The policy event.
        :returns: A :class:`PolicyResponse`, or ``None`` to abstain.
        """
        phase = event.get("type")
        if phase == "tool_call":
            return _decide_tool_call(event, cfg)
        if phase == "tool_result":
            return _decide_tool_result(event, cfg)
        return None

    return _evaluate


# ── Registry ──────────────────────────────────────────────────────────────────

POLICY_REGISTRY: list[dict[str, Any]] = [  # type: ignore[explicit-any]
    {
        "handler": "omnigent.policies.builtins.risk_score.risk_score_policy",
        "kind": "factory",
        "name": "Session Risk Score",
        "description": (
            "Accrues a per-session risk score from risky tool calls and from "
            "tool results carrying a sensitive data-classification label, then "
            "escalates configured sensitive tools to ASK (or DENY) once the score "
            "crosses a threshold. MCP-agnostic; score persists across turns via "
            "session_state."
        ),
        "params_schema": {
            "type": "object",
            "properties": {
                "threshold": {
                    "type": "integer",
                    "description": "Score at/above which guarded_tools escalate.",
                    "default": 50,
                },
                "tool_points": {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                    "description": "Tool name -> points added on each call "
                    '(e.g. {"web_search": 10}).',
                },
                "sensitive_labels": {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                    "description": "Data-classification label -> points added when a "
                    "tool result carries it (case-insensitive, e.g. "
                    '{"Highly Confidential": 30}).',
                },
                "guarded_tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Tool names gated once the score reaches threshold "
                    '(e.g. ["gmail_message_send"]).',
                },
                "escalate_action": {
                    "type": "string",
                    "enum": ["ASK", "DENY"],
                    "description": "Verdict for a guarded tool over threshold.",
                    "default": "ASK",
                },
                "initial_scores_by_actor": {
                    "type": "object",
                    "additionalProperties": {"type": "integer"},
                    "description": "Actor run_as email -> starting offset "
                    '(e.g. {"contractor@example.com": 40}).',
                },
                "state_key": {
                    "type": "string",
                    "description": "session_state key holding the running score.",
                    "default": DEFAULT_RISK_STATE_KEY,
                },
                "label_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Result-payload keys inspected for a classification "
                    "label (default: label_classification, classification, "
                    "sensitivity, sensitivity_label, dlp_label).",
                },
                "reason": {
                    "type": "string",
                    "description": "Human-readable prefix on ASK / DENY escalations.",
                },
            },
        },
    },
]
