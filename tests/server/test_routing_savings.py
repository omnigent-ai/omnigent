"""Savings use accepted, deduplicated usage, immutable baselines and endpoint rates."""

from __future__ import annotations

import asyncio
import json
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.runtime import _globals
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.builder import load_session_tree
from omnigent.server import routing_savings as savings
from omnigent.server.smart_routing import ExternalRoutingClient, RoutingSettings
from omnigent.smart_routing_savings import (
    MAX_RECEIPTS,
    ClaudeSavingsUsage,
    endpoint_prices,
    model_key,
    price_authority,
    token_cost,
    token_counts,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_BASE = "https://gateway.example.test/ai-gateway/routing/v1"
_AUTHORITY = price_authority(_BASE, {})


@pytest.fixture
def store(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> SqlAlchemyConversationStore:
    client = ExternalRoutingClient(base_url=_BASE, router_name="example", auth_provider=dict)
    monkeypatch.setattr(
        _globals,
        "_caps",
        RuntimeCaps(routing_client=client, routing_settings=RoutingSettings(savings_enabled=True)),
    )
    savings._prices.clear()
    savings._prices[client.savings_price_scope] = savings._Prices(
        _AUTHORITY,
        {
            "model-main": ([Decimal(value) for value in (10, 20, 1, 12, 20)], time.time() + 3600),
            "model-small": ([Decimal(value) for value in (1, 2, 1, 2, 3)], time.time() + 3600),
        },
    )
    return SqlAlchemyConversationStore(db_uri)


def _session(store, parent=None, model="model-main", title="Savings example"):
    conv = store.create_conversation(
        title=title,
        parent_conversation_id=parent,
        model_override=model,
        harness_override="claude-sdk",
        subagent_routing_override="on",
    )
    savings.initialize(conv, store, created=True)
    return conv.id


def _start(store, session, identity, *, routed=False):
    conv = store.get_conversation(session)
    savings.prepare_turn(
        conv,
        store,
        identity=identity,
        main_model=conv.model_override,
        selected_model=conv.model_override,
        harness="claude-sdk",
        routed=routed,
        gateway_backed=True,
    )


def _finish(store, session, identity, *, model="model-main", tokens=None):
    response = {
        "id": "response-" + identity,
        "routing_savings_id": identity,
        "usage": {
            "routing_savings_usage": {model: tokens or [1000, 100, 0, 0, 0]},
            "routing_savings_gateway": _AUTHORITY,
        },
    }
    savings.record_response(response, session, store)
    return response


def _snapshot(store, session):
    return savings.snapshot(load_session_tree(session, store), session)


def test_savings_and_unrouted_children_use_the_same_tokens(store):
    root = _session(store)
    _start(store, root, "main")
    child = _session(store, root, "model-small")
    _start(store, child, "child", routed=True)
    _finish(store, child, "child", model="model-small")
    assert _snapshot(store, root)["status"] == "pending"
    _finish(store, root, "main", tokens=[100, 10, 0, 0, 0])
    result = _snapshot(store, root)
    assert result["saved_usd"] == pytest.approx(0.0108)
    assert result["actual_cost_usd"] == pytest.approx(0.0024)
    assert result["baseline_cost_usd"] == pytest.approx(0.0132)
    assert result["percent"] == pytest.approx(0.0108 / 0.0132 * 100)

    unrouted = _session(store, root, "model-small", title="Manual child")
    _start(store, unrouted, "manual")
    _finish(store, unrouted, "manual", model="model-small", tokens=[10000, 1000, 0, 0, 0])
    result = _snapshot(store, root)
    assert result["saved_usd"] == pytest.approx(0.0108)
    assert result["actual_cost_usd"] == pytest.approx(0.0144)
    assert result["baseline_cost_usd"] == pytest.approx(0.0252)


def test_nested_and_late_children_keep_the_original_main_model(store):
    root = _session(store)
    _start(store, root, "main")
    child = _session(store, root, "model-small")
    _start(store, child, "child", routed=True)
    grandchild = _session(store, child, "model-small")
    store.update_conversation(root, model_override="model-small")
    _finish(store, root, "main")
    _finish(store, child, "child", model="model-small")
    _start(store, grandchild, "late", routed=True)
    _finish(store, grandchild, "late", model="model-small")
    result = _snapshot(store, root)
    assert result["baseline_cost_usd"] == pytest.approx(0.036)
    assert result["saved_usd"] == pytest.approx(0.0216)


def test_disabled_work_is_excluded_and_extra_cost_is_not_clamped(store):
    root = _session(store)
    store.update_conversation(root, subagent_routing_override="off")
    _start(store, root, "off")
    _finish(store, root, "off", tokens=[1000000, 1000000, 0, 0, 0])
    assert _snapshot(store, root)["status"] == "disabled"
    store.update_conversation(root, subagent_routing_override="on", model_override="model-small")
    _start(store, root, "on")
    child = _session(store, root)
    _start(store, child, "expensive", routed=True)
    _finish(store, root, "on", model="model-small")
    _finish(store, child, "expensive")
    result = _snapshot(store, root)
    assert result["saved_usd"] == pytest.approx(-0.0108)
    assert result["percent"] == pytest.approx(-450)


def test_replay_and_concurrent_writers_survive_store_reopen(store, db_uri):
    root = _session(store)
    _start(store, root, "main")
    _finish(store, root, "main")
    child = _session(store, root, "model-small")
    for index in range(4):
        _start(store, child, str(index), routed=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(
            pool.map(
                lambda index: _finish(store, child, str(index), model="model-small"), range(4)
            )
        )
    reopened = SqlAlchemyConversationStore(db_uri)
    before = _snapshot(reopened, root)
    for index in range(4):
        _finish(reopened, child, str(index), model="model-small")
    after = _snapshot(reopened, root)
    assert after["saved_usd"] == before["saved_usd"] == pytest.approx(0.0432)
    assert after["actual_cost_usd"] == before["actual_cost_usd"]
    _finish(reopened, child, "0", model="model-small", tokens=[2, 1, 0, 0, 0])
    assert _snapshot(reopened, root)["status"] == "unavailable"


@pytest.mark.parametrize(
    "fault", ["missing_usage", "missing_identity", "changed_model", "old_history", "bound"]
)
def test_incomplete_accounting_never_shows_a_partial_estimate(store, fault):
    root = _session(store)
    _start(store, root, "main")
    _finish(store, root, "main")
    child = _session(store, root, "model-small")
    if fault == "old_history":
        store.set_session_usage(child, {"input_tokens": 10})
    _start(store, child, "child", routed=True)
    response = {
        "id": "response-child",
        "routing_savings_id": "child",
        "usage": {
            "routing_savings_usage": {"model-small": [1000, 100, 0, 0, 0]},
            "routing_savings_gateway": _AUTHORITY,
        },
    }
    if fault == "missing_usage":
        response["usage"] = {}
    elif fault == "missing_identity":
        response.pop("routing_savings_id")
    elif fault == "changed_model":
        response["usage"]["routing_savings_usage"] = {"model-main": [1000, 100, 0, 0, 0]}
    elif fault == "bound":
        for index in range(MAX_RECEIPTS):
            _start(store, child, str(index), routed=True)
            _finish(store, child, str(index), model="model-small")
    savings.record_response(response, child, store)
    store.increment_session_usage(child, {"total_cost_usd": 2.0})
    assert _snapshot(store, root)["status"] == "unavailable"
    assert store.get_conversation(child).session_usage["total_cost_usd"] == 2.0
    assert len(json.dumps(store.get_conversation(child).session_usage)) < 26000


@pytest.mark.parametrize(
    "fault", ["expired", "missing_rate", "different_gateway", "different_workspace", "hidden"]
)
def test_price_and_visibility_boundaries(store, monkeypatch, fault):
    root = _session(store)
    _start(store, root, "main")
    _finish(store, root, "main")
    child = _session(store, root, "model-small")
    _start(store, child, "child", routed=True)
    _finish(store, child, "child", model="model-small")
    client = _globals._caps.routing_client
    prices = savings._prices[client.savings_price_scope]
    if fault == "expired":
        rates, _ = prices.rates["model-main"]
        prices.rates["model-main"] = (rates, time.time() - 1)
    elif fault == "missing_rate":
        prices.rates["model-main"][0][1] = None
    elif fault == "different_gateway":
        prices.authority = price_authority(_BASE, {"X-Databricks-Workspace-Id": "2"})
    elif fault == "hidden":
        monkeypatch.setenv("OMNIGENT_HIDE_COST", "1")
    if fault == "different_workspace":
        tree = load_session_tree(root, store)
        with workspace_scope(99):
            assert savings.snapshot(tree, root)["status"] == "unavailable"
    else:
        assert _snapshot(store, root)["status"] == (
            "disabled" if fault == "hidden" else "unavailable"
        )


def test_strict_cache_prices_and_usage():
    assert model_key("custom.schema.model") is None
    payload = {
        "model_service_rates": [
            {
                "model_service": "system.ai.model-main",
                "costs": [
                    {
                        "unit": "USD",
                        "token_costs": [
                            {"token_type": "TOKEN_TYPE_INPUT", "cost": "10"},
                            {"token_type": "TOKEN_TYPE_OUTPUT", "cost": "20"},
                            {"token_type": "TOKEN_TYPE_CACHE_READ", "cost": "0.5"},
                            {"token_type": "TOKEN_TYPE_CACHE_CREATION", "cost": "12.5"},
                            {"token_type": "TOKEN_TYPE_CACHE_CREATION_1H", "cost": "20"},
                        ],
                    }
                ],
            }
        ]
    }
    rates = endpoint_prices(payload)["model-main"]
    assert token_cost([1000, 100, 10000, 2000, 3000], rates) == Decimal("0.102")
    payload["model_service_rates"][0]["costs"][0]["unit"] = "DBU"
    assert token_cost([1, 0, 0, 0, 0], endpoint_prices(payload)["model-main"]) is None
    assert (
        token_counts({"input_tokens": 10, "output_tokens": 1, "cache_creation_input_tokens": 1})
        is None
    )
    assert token_counts({"input_tokens": True, "output_tokens": 1}) is None


def test_claude_usage_reconciles_accepted_messages_and_ttl():
    usage = {
        "input_tokens": 100,
        "output_tokens": 0,
        "cache_read_input_tokens": 20,
        "cache_creation_input_tokens": 30,
        "cache_creation": {"ephemeral_5m_input_tokens": 10, "ephemeral_1h_input_tokens": 20},
    }
    collector = ClaudeSavingsUsage()
    collector.observe(
        {
            "type": "message_start",
            "message": {"id": "message-1", "model": "model-main", "usage": usage},
        },
        None,
    )
    collector.observe({"type": "message_delta", "usage": {"output_tokens": 5}}, None)
    assert collector.finish({**usage, "output_tokens": 5}) is None
    collector.observe({"type": "message_stop"}, None)
    assert collector.finish({**usage, "output_tokens": 5}) == {"model-main": [100, 5, 20, 10, 20]}
    assert collector.finish({**usage, "output_tokens": 6}) is None
    collector.observe({"type": "message_start"}, "native-child")
    assert collector.finish({**usage, "output_tokens": 5}) is None


@pytest.mark.asyncio
async def test_price_refresh_does_not_wait_for_network(store, monkeypatch):
    root = _session(store)
    _start(store, root, "main")
    savings._prices.clear()
    entered, release = asyncio.Event(), asyncio.Event()
    client = _globals._caps.routing_client

    async def fetch(models):
        entered.set()
        await release.wait()
        return _AUTHORITY, {"model_service_rates": []}

    monkeypatch.setattr(client, "savings_endpoint_rates", fetch)
    result = await savings.update(root, store)
    assert result["status"] == "pending"
    await asyncio.wait_for(entered.wait(), 2)
    task = savings._refreshes[client.savings_price_scope]
    try:
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(task, 2)


def test_clear_fork_and_missing_child_cannot_reuse_an_estimate(store):
    root = _session(store)
    _start(store, root, "main")
    _finish(store, root, "main")
    child = _session(store, root, "model-small")
    _start(store, child, "child", routed=True)
    _finish(store, child, "child", model="model-small")
    assert _snapshot(store, root)["status"] == "ready"
    tree = load_session_tree(root, store)
    assert (
        savings.snapshot([row for row in tree if row.id != child], root)["status"] == "unavailable"
    )

    cleared = store.fork_conversation(root, copy_items=False, continue_source=True)
    savings.initialize(cleared, store, created=True)
    _start(store, cleared.id, "new")
    _finish(store, cleared.id, "new")
    assert _snapshot(store, cleared.id)["status"] == "unavailable"
    assert _snapshot(store, root)["status"] == "ready"


def test_toggle_and_new_child_capture_the_current_main_model(store):
    root = _session(store)
    _start(store, root, "main")
    _finish(store, root, "main")
    store.update_conversation(root, model_override="model-small")
    child = _session(store, root)
    _start(store, child, "expensive", routed=True)
    _finish(store, child, "expensive")
    ready = _snapshot(store, root)
    assert ready["saved_usd"] == pytest.approx(-0.0108)
    disabled = store.update_conversation(root, subagent_routing_override="off")
    savings.controls_changed(disabled, store)
    after = _snapshot(store, root)
    assert after["status"] == "disabled"
    assert int(after["revision"].split(":")[1]) > int(ready["revision"].split(":")[1])


@pytest.mark.asyncio
async def test_price_completion_updates_every_waiting_session(store, monkeypatch):
    roots = [_session(store), _session(store)]
    for root in roots:
        _start(store, root, "main")
    savings._prices.clear()
    entered, release = asyncio.Event(), asyncio.Event()
    published = []
    client = _globals._caps.routing_client

    async def fetch(models):
        entered.set()
        await release.wait()
        return _AUTHORITY, {"model_service_rates": []}

    monkeypatch.setattr(client, "savings_endpoint_rates", fetch)
    monkeypatch.setattr(savings, "_publish", lambda tree: published.extend(row.id for row in tree))
    for root in roots:
        await savings.update(root, store)
    await asyncio.wait_for(entered.wait(), 2)
    published.clear()
    task = savings._refreshes[client.savings_price_scope]
    release.set()
    await asyncio.wait_for(task, 2)
    assert set(published) == set(roots)
