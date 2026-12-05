"""Opt-in session savings using accepted usage and asynchronous endpoint prices."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.entities.conversation import Conversation
from omnigent.runner.subagent_routing import subagent_routing_enabled
from omnigent.runtime import get_caps
from omnigent.runtime.policies.builder import load_session_tree
from omnigent.server.routing_backend import backends_from_caps
from omnigent.server.smart_routing import ExternalRoutingClient, routing_settings
from omnigent.smart_routing_savings import SAVINGS_KEY, endpoint_prices, model_key, token_cost
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)
_MAX_PRICE_AGE = 24 * 60 * 60
_RETRY_SECONDS = 60


@dataclass
class _Prices:
    authority: str | None = None
    rates: dict[str, tuple[list[Decimal | None], float]] = field(default_factory=dict)
    checked: dict[str, float] = field(default_factory=dict)


_prices: WorkspaceScopedCache[str, _Prices] = WorkspaceScopedCache(lambda: LRUCache(maxsize=64))
_refreshes: WorkspaceScopedCache[str, asyncio.Task[None]] = WorkspaceScopedCache()
_waiting: WorkspaceScopedCache[str, dict[str, ConversationStore]] = WorkspaceScopedCache()


def enabled() -> bool:
    """Read the deployment's explicit opt-in; a routing toggle never enables savings."""
    return routing_settings(get_caps()).savings_enabled


def _client() -> ExternalRoutingClient | None:
    client = backends_from_caps(get_caps()).external
    return client if isinstance(client, ExternalRoutingClient) else None


def initialize(
    conversation: Conversation,
    store: ConversationStore,
    *,
    created: bool = False,
) -> dict[str, Any]:
    """Persist a new accounting generation and freeze a child's original main model."""
    existing = conversation.session_usage.get(SAVINGS_KEY)
    if isinstance(existing, dict):
        return existing
    epoch = uuid.uuid4().hex
    origin: dict[str, Any] = {"root_id": conversation.id, "root_epoch": epoch}
    fresh = created or (not conversation.session_usage and conversation.next_position == 0)
    parent_state = None
    if conversation.parent_conversation_id is not None:
        parent = store.get_conversation(conversation.parent_conversation_id)
        parent_state = parent.session_usage.get(SAVINGS_KEY) if parent else None
        if parent is None or not isinstance(parent_state, dict) or not parent_state.get("origin"):
            fresh = False
        else:
            from omnigent.server.routes._sessions.helpers import _resolve_llm_model

            origin = dict(parent_state["origin"])
            pending_baselines = {
                context.get("baseline") for context in parent_state.get("pending", {}).values()
            }
            origin["baseline"] = origin.get("baseline") or (
                next(iter(pending_baselines))
                if len(pending_baselines) == 1
                else None
                if pending_baselines
                else model_key(parent.model_override or _resolve_llm_model(parent))
            )
    result = store.increment_session_usage(
        conversation.id,
        {
            SAVINGS_KEY: {
                "operation": "initialize",
                "session_id": conversation.id,
                "epoch": epoch,
                "origin": origin,
                "fresh": fresh,
            }
        },
    )
    state = result.get(SAVINGS_KEY, {})
    if conversation.parent_conversation_id is not None and isinstance(parent_state, dict):
        store.increment_session_usage(
            conversation.parent_conversation_id,
            {
                SAVINGS_KEY: {
                    "operation": "child",
                    "session_id": conversation.parent_conversation_id,
                    "epoch": parent_state.get("epoch"),
                    "child_id": conversation.id,
                    "child_epoch": state.get("epoch"),
                }
            },
        )
    return state


def controls_changed(conversation: Conversation, store: ConversationStore) -> None:
    """Advance the accounting revision so an older ready snapshot cannot undo a toggle."""
    if enabled():
        initialize(conversation, store)
        store.increment_session_usage(
            conversation.id,
            {
                SAVINGS_KEY: {
                    "operation": "touch",
                    "session_id": conversation.id,
                }
            },
        )


def prepare_turn(
    conversation: Conversation,
    store: ConversationStore,
    *,
    identity: str,
    main_model: str | None,
    selected_model: str | None,
    harness: str | None,
    routed: bool,
    gateway_backed: bool,
) -> None:
    """Freeze inclusion, baseline and chosen model before forwarding a message."""
    if not enabled():
        return
    state = initialize(conversation, store)
    client = _client()
    parent = (
        store.get_conversation(conversation.parent_conversation_id)
        if conversation.parent_conversation_id
        else None
    )
    previous = state.get("last_context", {})
    selected = model_key(selected_model)
    if parent is not None:
        included = subagent_routing_enabled(parent.subagent_routing_override)
        baseline = state.get("origin", {}).get("baseline")
        routed = routed or bool(previous.get("routed") and previous.get("selected") == selected)
    else:
        included = subagent_routing_enabled(conversation.subagent_routing_override)
        baseline = model_key(main_model)
        routed = False
    # Native cumulative reporters and Auto have no accepted-usage/baseline join yet.
    supported = bool(
        client
        and gateway_backed
        and baseline
        and selected
        and harness == "claude-sdk"
        and (parent is not None or conversation.cost_control_mode_override != "on")
    )
    context = {
        "baseline": baseline,
        "selected": selected,
        "enabled": included,
        "routed": routed,
        "supported": supported,
        "scope": client.savings_price_scope if client else None,
    }
    store.increment_session_usage(
        conversation.id,
        {
            SAVINGS_KEY: {
                "operation": "start",
                "session_id": conversation.id,
                "identity": identity,
                "context": context,
            }
        },
    )


def record_response(response: dict[str, Any], session_id: str, store: ConversationStore) -> None:
    """Account for a terminal response, including usage on failed or cancelled work."""
    if not enabled():
        return
    usage = response.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    store.increment_session_usage(
        session_id,
        {
            SAVINGS_KEY: {
                "operation": "finish",
                "session_id": session_id,
                "identity": response.get("routing_savings_id"),
                "response_id": response.get("id"),
                "usage": usage.get("routing_savings_usage"),
                "gateway": usage.get("routing_savings_gateway"),
            }
        },
    )


def _subtree(tree: list[Conversation], session_id: str) -> list[Conversation]:
    included = {session_id}
    for _ in range(len(tree)):
        children = {row.id for row in tree if row.parent_conversation_id in included}
        if children <= included:
            break
        included.update(children)
    return [row for row in tree if row.id in included]


def snapshot(tree: list[Conversation], session_id: str) -> dict[str, Any]:
    """Render a snapshot from one tree read and cached prices; never wait on pricing."""
    try:
        result = _snapshot(tree, session_id)
        current = next((row for row in tree if row.id == session_id), None)
        state = current.session_usage.get(SAVINGS_KEY) if current else None
        if isinstance(state, dict) and isinstance(state.get("epoch"), str):
            revision = sum(
                row.session_usage.get(SAVINGS_KEY, {}).get("revision", 0)
                for row in _subtree(tree, session_id)
            )
            result["revision"] = f"{state['epoch']}:{revision}"
        return result
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return {"version": 1, "status": "unavailable"}


def _snapshot(tree: list[Conversation], session_id: str) -> dict[str, Any]:
    from omnigent.server.routes._sessions.helpers import cost_display_hidden

    unavailable = {"version": 1, "status": "unavailable"}
    if not enabled() or cost_display_hidden():
        return {"version": 1, "status": "disabled"}
    rows = _subtree(tree, session_id)
    current = next((row for row in rows if row.id == session_id), None)
    if current is None:
        return unavailable
    state = current.session_usage.get(SAVINGS_KEY, {})
    origin = state.get("origin")
    root = next((row for row in tree if origin and row.id == origin["root_id"]), None)
    if root is None:
        return unavailable
    if not subagent_routing_enabled(root.subagent_routing_override):
        return {"version": 1, "status": "disabled"}
    root_state = root.session_usage.get(SAVINGS_KEY, {})
    if root_state.get("epoch") != origin.get("root_epoch"):
        return unavailable
    actual = baseline = Decimal(0)
    routed_responses = 0
    expires_at = float("inf")
    now = time.time()
    for row in rows:
        ledger = row.session_usage.get(SAVINGS_KEY)
        if not isinstance(ledger, dict):
            # An uninstrumented child may already be spending before its first usage report.
            return unavailable
        row_origin = ledger.get("origin", {})
        if row_origin.get("root_epoch") != origin["root_epoch"]:
            continue  # A late child from before clear cannot restore the cleared estimate.
        if (
            ledger.get("reason")
            or ledger.get("session_id") != row.id
            or ledger.get("version") != 1
        ):
            return unavailable
        for child_id, epoch in ledger.get("children", {}).items():
            child = next((candidate for candidate in rows if candidate.id == child_id), None)
            if child is None or child.session_usage.get(SAVINGS_KEY, {}).get("epoch") != epoch:
                return unavailable
        if ledger.get("pending"):
            return {"version": 1, "status": "pending"}
        if not ledger.get("receipts"):
            return unavailable
        routed_responses += ledger.get("routed_responses", 0)
        for encoded, tokens in ledger.get("buckets", {}).items():
            scope, gateway, actual_model, baseline_model = json.loads(encoded)
            if (
                not isinstance(tokens, list)
                or len(tokens) != 5
                or not all(type(count) is int and 0 <= count < 2**53 for count in tokens)
            ):
                return unavailable
            prices = _prices.get(scope)
            if prices is None or prices.authority != gateway:
                return unavailable
            for model, is_baseline in ((actual_model, False), (baseline_model, True)):
                entry = prices.rates.get(model)
                if entry is None or entry[1] <= now:
                    return unavailable
                cost = token_cost(tokens, entry[0])
                if cost is None:
                    return unavailable
                expires_at = min(expires_at, entry[1])
                if is_baseline:
                    baseline += cost
                else:
                    actual += cost
    if not routed_responses or baseline <= 0:
        return unavailable
    saved = baseline - actual
    if not all(
        math.isfinite(value) for value in (actual, baseline, saved, saved / baseline * 100)
    ):
        return unavailable
    return {
        "version": 1,
        "status": "ready",
        "actual_cost_usd": float(actual),
        "baseline_cost_usd": float(baseline),
        "saved_usd": float(saved),
        "percent": float(saved / baseline * 100),
        "expires_at": expires_at,
    }


def _models(tree: list[Conversation], scope: str) -> set[str]:
    models: set[str] = set()
    for row in tree:
        ledger = row.session_usage.get(SAVINGS_KEY, {})
        if not isinstance(ledger, dict) or ledger.get("reason") or ledger.get("version") != 1:
            continue
        buckets = ledger.get("buckets", {})
        pending_turns = ledger.get("pending", {})
        if not isinstance(buckets, dict) or not isinstance(pending_turns, dict):
            continue
        for encoded in buckets:
            try:
                source, _, actual, baseline = json.loads(encoded)
            except (ValueError, TypeError):
                continue
            if source == scope:
                models.update(value for value in (actual, baseline) if isinstance(value, str))
        for pending in pending_turns.values():
            if isinstance(pending, dict) and pending.get("scope") == scope:
                models.update(
                    value
                    for key in ("baseline", "selected")
                    if isinstance(value := pending.get(key), str) and value
                )
    return models


def _publish(tree: list[Conversation]) -> None:
    from omnigent.runtime import session_stream

    for row in tree:
        session_stream.publish(
            row.id,
            {
                "type": "session.usage",
                "conversation_id": row.id,
                "routing_savings": snapshot(tree, row.id),
            },
        )


async def update(
    session_id: str,
    store: ConversationStore,
    tree: list[Conversation] | None = None,
    *,
    publish: bool = True,
) -> dict[str, Any]:
    """Publish current availability and queue a bounded price refresh when needed."""
    from omnigent.server.routes._sessions.helpers import cost_display_hidden

    if not enabled():
        return {"version": 1, "status": "disabled"}
    if tree is None:
        tree = await asyncio.to_thread(load_session_tree, session_id, store)
    if publish:
        _publish(tree)
    client = _client()
    if client is not None and not cost_display_hidden():
        scope = client.savings_price_scope
        now = time.time()
        prices = _prices.get(scope, _Prices())
        models = {
            model
            for model in _models(tree, scope)
            if now - prices.checked.get(model, 0) >= _RETRY_SECONDS
            and (model not in prices.rates or prices.rates[model][1] - now < _MAX_PRICE_AGE / 2)
        }
        if models and len(models) <= 64:
            waiting = _waiting.setdefault(scope, {})
            if len(waiting) < 64 or session_id in waiting:
                waiting[session_id] = store
                if scope not in _refreshes:
                    _refreshes[scope] = asyncio.create_task(
                        _refresh(client, sorted(models)),
                        name="routing-savings-prices",
                    )
    return snapshot(tree, session_id)


async def _refresh(client: ExternalRoutingClient, models: list[str]) -> None:
    scope = client.savings_price_scope
    prices = _prices.get(scope, _Prices())
    checked = {**prices.checked, **{model: time.time() for model in models}}
    try:
        authority, payload = await client.savings_endpoint_rates(models)
        fetched = endpoint_prices(payload)
        expiry = time.time() + _MAX_PRICE_AGE
        rates: dict[str, tuple[list[Decimal | None], float]] = (
            dict(prices.rates) if prices.authority == authority else {}
        )
        for model in models:
            rates.pop(model, None)
            if model in fetched:
                rates[model] = (fetched[model], expiry)
        _prices[scope] = _Prices(
            authority, dict(list(rates.items())[-256:]), dict(list(checked.items())[-256:])
        )
    except Exception:
        _prices[scope] = _Prices(
            prices.authority, prices.rates, dict(list(checked.items())[-256:])
        )
        _logger.debug("Routing savings price refresh failed", exc_info=True)
    finally:
        _refreshes.pop(scope, None)
    for session_id, store in _waiting.pop(scope, {}).items():
        await update(session_id, store)
