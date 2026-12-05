"""Token-for-token routing estimates, independent of budget accounting."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any, cast
from urllib.parse import urlsplit

SAVINGS_KEY = "routing_savings"
MAX_RECEIPTS = 128
MAX_PENDING = 16
MAX_BUCKETS = 32
MAX_STATE_BYTES = 24_000
TOKEN_FIELDS = (
    "TOKEN_TYPE_INPUT",
    "TOKEN_TYPE_OUTPUT",
    "TOKEN_TYPE_CACHE_READ",
    "TOKEN_TYPE_CACHE_CREATION",
    "TOKEN_TYPE_CACHE_CREATION_1H",
)


def model_key(model: object) -> str | None:
    """Recognize a hosted model's catalog and served spellings; reject custom paths."""
    if not isinstance(model, str):
        return None
    name = re.sub(r"\[[^\]]*\]$", "", model.strip().lower())
    for prefix in ("system.ai.", "databricks-"):
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    name = re.sub(r"(?<=\d)\.(?=\d)", "-", name)
    return name if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", name) else None


def _count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53


def token_counts(usage: Mapping[str, Any]) -> list[int] | None:
    """Read exact Anthropic-style buckets, requiring a TTL split for cache writes."""
    values = [usage.get(key) for key in ("input_tokens", "output_tokens")]
    values.append(usage.get("cache_read_input_tokens", 0))
    writes = usage.get("cache_creation_input_tokens", 0)
    if not all(_count(value) for value in [*values, writes]):
        return None
    creation = usage.get("cache_creation")
    if creation is None and writes == 0:
        values.extend((0, 0))
    elif isinstance(creation, Mapping):
        short = creation.get("ephemeral_5m_input_tokens", 0)
        long = creation.get("ephemeral_1h_input_tokens", 0)
        if not _count(short) or not _count(long) or short + long != writes:
            return None
        values.extend((short, long))
    else:
        return None
    return cast(list[int], values)


def endpoint_prices(payload: object) -> dict[str, list[Decimal | None]]:
    """Read per-million USD rates without inventing cache prices or DBU conversion."""
    rows = payload.get("model_service_rates") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        return {}
    result: dict[str, list[Decimal | None]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        key = model_key(row.get("model_service"))
        costs = row.get("costs")
        if key is None or not isinstance(costs, list):
            continue
        rates: dict[str, Decimal | None] = {}
        for cost in costs:
            if not isinstance(cost, Mapping) or cost.get("unit") != "USD":
                continue
            raw_rates = cost.get("token_costs")
            if not isinstance(raw_rates, list):
                continue
            for entry in raw_rates:
                if not isinstance(entry, Mapping):
                    continue
                field = entry.get("token_type")
                if field not in TOKEN_FIELDS:
                    continue
                try:
                    rate = Decimal(str(entry.get("cost")))
                except InvalidOperation:
                    rate = Decimal("NaN")
                value = rate if rate.is_finite() and rate >= 0 else None
                # Conflicting repeated prices cannot establish one endpoint rate.
                rates[field] = value if field not in rates or rates[field] == value else None
        values = [rates.get(field) for field in TOKEN_FIELDS]
        if key in result:
            values = [
                old if old == new else None for old, new in zip(result[key], values, strict=True)
            ]
        result[key] = values
    return result


def token_cost(tokens: list[int], rates: list[Decimal | None]) -> Decimal | None:
    """Price only the token classes used; a missing used rate invalidates the estimate."""
    total = Decimal(0)
    for count, rate in zip(tokens, rates, strict=True):
        if count:
            if rate is None:
                return None
            total += count * rate
    return total / 1_000_000


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:32]


def price_authority(url: str, headers: Mapping[str, str]) -> str | None:
    """Bind prices to the inference host and explicit workspace selectors, never a bearer."""
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.username:
        return None
    selectors = {
        key.lower(): value.strip()
        for key, value in headers.items()
        if key.lower() in ("x-databricks-org-id", "x-databricks-workspace-id")
    }
    return _digest([parsed.scheme, parsed.netloc.lower(), parsed.query, selectors])


def _invalidate(state: dict[str, Any], reason: str) -> None:
    state["reason"] = reason
    state["pending"] = {}
    state["buckets"] = {}
    state["receipts"] = {}
    state["children"] = {}


def apply_savings_delta(current: dict[str, Any], delta: Mapping[str, Any]) -> None:
    """Merge an internal savings operation inside the store's existing usage transaction.

    Replay receipts never expire or evict. Reaching a bound suppresses the estimate
    until clear, so bounded storage cannot silently start counting old responses again.
    """
    raw_state = current.get(SAVINGS_KEY)
    state: dict[str, Any]
    if not isinstance(raw_state, dict):
        state = {
            "version": 1,
            "session_id": delta.get("session_id"),
            "epoch": delta.get("epoch"),
            "origin": delta.get("origin"),
            "pending": {},
            "receipts": {},
            "children": {},
            "buckets": {},
            "revision": 0,
            "routed_responses": 0,
        }
        current[SAVINGS_KEY] = state
        if delta.get("fresh") is not True or not state["epoch"]:
            _invalidate(state, "incomplete_history")
    else:
        state = raw_state
    if not _count(state.get("revision")) or not all(
        isinstance(state.get(key), dict) for key in ("pending", "buckets", "receipts", "children")
    ):
        state["revision"] = 0
        _invalidate(state, "incomplete_history")
    state["revision"] += 1
    if state.get("version") != 1 or state.get("session_id") != delta.get("session_id"):
        _invalidate(state, "incomplete_history")
    if state.get("reason"):
        return
    operation = delta.get("operation")
    if operation == "invalidate":
        _invalidate(state, "incomplete_usage")
    elif operation == "child" and delta.get("epoch") == state["epoch"]:
        state["children"][delta["child_id"]] = delta["child_epoch"]
        if len(state["children"]) > MAX_RECEIPTS:
            _invalidate(state, "accounting_limit")
    elif operation == "start":
        identity = delta["identity"]
        context = delta["context"]
        if identity in state["receipts"]:
            return
        existing = state["pending"].get(identity)
        if existing is not None and existing != context:
            _invalidate(state, "changed_context")
        elif existing is None and len(state["pending"]) >= MAX_PENDING:
            _invalidate(state, "accounting_limit")
        else:
            state["pending"][identity] = context
            state["last_context"] = context
    elif operation == "finish":
        _finish(state, delta)
    if len(json.dumps(state)) > MAX_STATE_BYTES:
        _invalidate(state, "accounting_limit")


def _finish(state: dict[str, Any], delta: Mapping[str, Any]) -> None:
    identity = delta.get("identity")
    response_id = delta.get("response_id")
    usage = delta.get("usage")
    if not isinstance(identity, str) or not isinstance(response_id, str) or not response_id:
        _invalidate(state, "incomplete_usage")
        return
    receipt = _digest([response_id, usage, delta.get("gateway")])
    existing = state["receipts"].get(identity)
    if existing is not None:
        if existing != receipt:
            _invalidate(state, "conflicting_replay")
        return
    context = state["pending"].pop(identity, None)
    if context is None:
        _invalidate(state, "incomplete_usage")
        return
    if len(state["receipts"]) >= MAX_RECEIPTS:
        _invalidate(state, "accounting_limit")
        return
    state["receipts"][identity] = receipt
    if not context["enabled"]:
        return
    gateway = delta.get("gateway")
    if (
        not context.get("supported")
        or not isinstance(usage, dict)
        or not usage
        or not isinstance(gateway, str)
        or not re.fullmatch(r"[0-9a-f]{32}", gateway)
    ):
        _invalidate(state, "incomplete_usage")
        return
    for model, tokens in usage.items():
        actual = model_key(model)
        if (
            actual is None
            or not isinstance(tokens, list)
            or len(tokens) != len(TOKEN_FIELDS)
            or not all(_count(value) for value in tokens)
        ):
            _invalidate(state, "incomplete_usage")
            return
        baseline = context["baseline"] if context["routed"] else actual
        if actual != context["selected"]:
            _invalidate(state, "changed_model")
            return
        key = json.dumps([context["scope"], gateway, actual, baseline], separators=(",", ":"))
        bucket = state["buckets"].setdefault(key, [0] * len(TOKEN_FIELDS))
        for index, count in enumerate(tokens):
            bucket[index] += count
        if not all(_count(value) for value in bucket) or len(state["buckets"]) > MAX_BUCKETS:
            _invalidate(state, "accounting_limit")
            return
    state["routed_responses"] += int(context["routed"])


class ClaudeSavingsUsage:
    """Collect accepted main-session messages and reconcile them with the final SDK total."""

    def __init__(self) -> None:
        self.messages: dict[str, dict[str, Any]] = {}
        self.active: str | None = None
        self.incomplete = False

    def observe(self, event: Mapping[str, Any], parent_id: object) -> None:
        """Consume native message lifecycle events; never count a streamed block twice."""
        if parent_id is not None:
            self.incomplete = True
            return
        kind = event.get("type")
        if kind == "message_start":
            message = event.get("message", {})
            identity = message.get("id")
            usage = message.get("usage")
            if not isinstance(identity, str) or not isinstance(usage, dict):
                self.incomplete = True
                return
            if self.active is not None or identity in self.messages or len(self.messages) >= 128:
                self.incomplete = True
                return
            self.active = identity
            self.messages[identity] = {
                "model": message.get("model"),
                "usage": dict(usage),
                "complete": False,
            }
        elif kind == "message_delta" and self.active is not None:
            usage = event.get("usage")
            if isinstance(usage, dict):
                self.messages[self.active]["usage"].update(usage)
        elif kind == "message_stop" and self.active is not None:
            self.messages[self.active]["complete"] = True
            self.active = None

    def finish(self, total: Mapping[str, Any]) -> dict[str, list[int]] | None:
        """Return exact per-model buckets only when every accepted call is accounted for."""
        if self.incomplete or self.active is not None or not self.messages:
            return None
        models: dict[str, list[int]] = {}
        aggregate = [0] * len(TOKEN_FIELDS)
        for message in self.messages.values():
            model = model_key(message["model"])
            tokens = token_counts(message["usage"])
            if not message["complete"] or model is None or tokens is None:
                return None
            bucket = models.setdefault(model, [0] * len(TOKEN_FIELDS))
            for index, count in enumerate(tokens):
                bucket[index] += count
                aggregate[index] += count
        # ResultMessage may omit the TTL split; the accepted messages supplied it.
        for field, count in (
            ("input_tokens", aggregate[0]),
            ("output_tokens", aggregate[1]),
            ("cache_read_input_tokens", aggregate[2]),
            ("cache_creation_input_tokens", aggregate[3] + aggregate[4]),
        ):
            value = total.get(field, 0)
            if not _count(value) or value != count:
                return None
        return models
