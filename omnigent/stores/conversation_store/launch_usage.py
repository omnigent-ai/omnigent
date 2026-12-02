"""Apply invocation usage without repricing a previous launch's token history."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from omnigent.llms.context_window import ModelPricing

TOKEN_KEYS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
MAX_SUBAGENT_COSTS = 200


@dataclass(frozen=True)
class LaunchUsage:
    """Validated counters; cumulative inputs may include their cache-read portion."""

    mode: Literal["delta", "cumulative"]
    counts: Mapping[str, int]
    model: str | None = None
    report_id: str | None = None
    reported_cost_usd: float | None = None
    policy_cost_usd: float | None = None
    inclusive_input: bool = False
    cost_complete: bool | None = None
    subagent_costs: Mapping[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.mode == "delta" and not self.report_id:
            raise ValueError("delta usage requires a stable response id")
        for key, value in self.counts.items():
            if key not in TOKEN_KEYS or type(value) is not int or value < 0:
                raise ValueError("invalid launch token counter")
        for value in (self.reported_cost_usd, self.policy_cost_usd):
            if value is not None and (
                isinstance(value, bool) or not math.isfinite(value) or value < 0
            ):
                raise ValueError("invalid launch cost")


@dataclass(frozen=True)
class LaunchUsageResult:
    """The committed session totals and this report's newly accounted cost."""

    usage: dict[str, Any]
    cost_delta_usd: float
    applied: bool


def encode_checkpoint(checkpoint: Mapping[str, object]) -> bytes:
    """Keep the relational checkpoint bounded on every supported engine."""
    payload = json.dumps(checkpoint, allow_nan=False, sort_keys=True).encode("ascii")
    if len(payload) > 8192:
        raise ValueError("launch usage checkpoint exceeds its storage bound")
    return payload


def initial_checkpoint(baseline: Mapping[str, int | float]) -> bytes:
    """Start from an explicitly supplied resume baseline, never another launch's prices."""
    allowed = {*TOKEN_KEYS, "reported_cost_usd", "policy_cost_usd"}
    if any(key not in allowed for key in baseline):
        raise ValueError("unknown launch usage baseline field")
    counts = {key: value for key, value in baseline.items() if key in TOKEN_KEYS}
    if any(type(value) is not int or value < 0 for value in counts.values()):
        raise ValueError("invalid launch token baseline")
    checkpoint: dict[str, object] = {"raw": counts}
    for key in ("reported_cost_usd", "policy_cost_usd"):
        value = baseline.get(key, 0)
        if isinstance(value, bool) or not math.isfinite(value) or value < 0:
            raise ValueError("invalid launch cost baseline")
        checkpoint["raw_" + key] = str(Decimal(str(value)))
    return encode_checkpoint(checkpoint)


def apply_launch_usage(
    current: dict[str, Any],
    checkpoint: dict[str, Any],
    report: LaunchUsage,
    pricing: ModelPricing | None,
) -> float:
    """Mutate one locked checkpoint and its session totals; return new billed USD."""
    from omnigent.stores.conversation_store import apply_session_usage_delta

    raw = dict(checkpoint.get("raw", {}))
    counts: dict[str, int] = {}
    for key, value in report.counts.items():
        previous = int(raw.get(key, 0))
        counts[key] = value if report.mode == "delta" else max(0, value - previous)
        raw[key] = value + previous if report.mode == "delta" else max(previous, value)
    checkpoint["raw"] = raw
    if report.inclusive_input:
        # A delayed cache split cannot charge already-counted input a second time.
        cached = min(counts.get("cache_read_input_tokens", 0), counts.get("input_tokens", 0))
        if counts.keys() & {"input_tokens", "output_tokens", "cache_creation_input_tokens"}:
            counts["total_tokens"] = (
                counts.get("input_tokens", 0)
                + counts.get("output_tokens", 0)
                + counts.get("cache_creation_input_tokens", 0)
            )
        if "input_tokens" in counts:
            counts["input_tokens"] -= cached
            counts["cache_read_input_tokens"] = cached
        elif "cache_read_input_tokens" in counts:
            counts["cache_read_input_tokens"] = 0

    def amount(key: str) -> Decimal:
        return Decimal(str(checkpoint.get(key, "0")))

    charged = amount("charged_usd")
    authoritative_delta = Decimal(0)
    if report.reported_cost_usd is not None:
        reported = Decimal(str(report.reported_cost_usd))
        previous = amount("raw_reported_cost_usd")
        authoritative_delta = (
            reported if report.mode == "delta" else max(Decimal(0), reported - previous)
        )
        checkpoint["raw_reported_cost_usd"] = str(
            previous + reported if report.mode == "delta" else max(previous, reported)
        )
        checkpoint["reported_usd"] = str(amount("reported_usd") + authoritative_delta)
        checkpoint["estimate_since_report_usd"] = "0"

    estimate: Decimal | None = None
    if pricing is not None and (report.reported_cost_usd is None or report.mode == "cumulative"):
        from omnigent.llms.context_window import compute_llm_cost

        try:
            value = compute_llm_cost(counts, pricing)
            if math.isfinite(value) and value >= 0:
                estimate = Decimal(str(value))
        except (ArithmeticError, TypeError, ValueError):
            # An unavailable estimate must not discard authoritative billing.
            estimate = None

    priced = report.reported_cost_usd is not None or estimate is not None
    if report.mode == "delta":
        cost_delta = authoritative_delta if report.reported_cost_usd is not None else estimate
        candidate = charged + (cost_delta or Decimal(0))
    else:
        if report.reported_cost_usd is None and estimate is not None:
            checkpoint["estimate_since_report_usd"] = str(
                amount("estimate_since_report_usd") + estimate
            )
        candidate = amount("reported_usd") + amount("estimate_since_report_usd")
    new_charged = max(charged, candidate)
    checkpoint["charged_usd"] = str(new_charged)
    cost_delta_usd = float(new_charged - charged)

    delta: dict[str, object] = dict(counts)
    if priced:
        delta["total_cost_usd"] = cost_delta_usd
    if authoritative_delta or report.reported_cost_usd is not None:
        delta["reported_cost_usd"] = float(authoritative_delta)
    if report.model:
        delta["by_model"] = {report.model: dict(delta)}
    apply_session_usage_delta(current, delta)

    if report.policy_cost_usd is not None:
        policy = Decimal(str(report.policy_cost_usd))
        previous = amount("raw_policy_cost_usd")
        policy_delta = max(Decimal(0), policy - previous)
        checkpoint["raw_policy_cost_usd"] = str(max(previous, policy))
        current["policy_cost_usd"] = max(
            float(current.get("total_cost_usd", 0)),
            float(current.get("policy_cost_usd", 0)) + float(policy_delta),
        )
    if report.cost_complete is not None:
        current["native_cost_complete"] = (
            report.cost_complete and report.reported_cost_usd is not None
        )
    elif report.mode == "cumulative":
        current.pop("native_cost_complete", None)
    if report.subagent_costs:
        stored = current.get("subagent_costs_usd")
        merged = dict(stored) if isinstance(stored, dict) else {}
        for child_id, child_cost in report.subagent_costs.items():
            if child_id in merged or len(merged) < MAX_SUBAGENT_COSTS:
                merged[child_id] = max(float(merged.get(child_id, 0)), child_cost)
        current["subagent_costs_usd"] = merged
    return cost_delta_usd
