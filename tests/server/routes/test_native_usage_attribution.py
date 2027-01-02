"""Per-model cost/token attribution for the native cumulative usage path.

``_persist_native_cumulative_usage`` receives *cumulative* session totals from
native harnesses (claude-native / codex-native). It must attribute each
report's growth to the currently-active model so per-model buckets hold each
model's own spend and sum to the flat session total across mid-session model
switches — rather than SETting every bucket to the whole running total (which
double-counted the shared baseline once the active model changed).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.entities.pagination import PagedList
from omnigent.errors import OmnigentError
from omnigent.llms.context_window import ModelPricing
from omnigent.runtime.policies.builder import load_session_usage
from omnigent.server.routes._sessions.orchestration import (
    _agent_costs,
    _persist_native_cumulative_usage,
)
from omnigent.stores.conversation_store import SpawnTreeUsage
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

# Agent ids are stored as 16-byte uuids, so tests use a valid 32-char hex id.
_AGENT_ID = "0123456789abcdef0123456789abcdef"
_CHILD = "c" * 32
_OTHER_CHILD = "d" * 32


def _usage(store: SqlAlchemyConversationStore, conv_id: str) -> dict:
    conv = store.get_conversation(conv_id)
    assert conv is not None
    return dict(conv.session_usage)


@pytest.mark.parametrize("coverage", [{"cost_complete": False}, {}])
@pytest.mark.parametrize("catalog_price", [None, 0.01])
def test_pi_incomplete_cost_does_not_become_a_resume_baseline(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, coverage: dict, catalog_price: float | None
) -> None:
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda *a, **kw: (
            ModelPricing(input_per_token=catalog_price, output_per_token=0)
            if catalog_price is not None
            else None
        ),
    )
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="pi-cost", agent_id=_AGENT_ID)
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100,
            "cumulative_cost_usd": 0.75,
            "cost_complete": True,
            "model": "unpriced-model",
        },
        store,
    )
    assert _usage(store, conv.id)["native_cost_complete"] is True
    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_input_tokens": 200, **coverage, "model": "unpriced-model"},
        store,
    )
    usage = _usage(store, conv.id)
    # Preserve the explicit baseline and price only the next 100 tokens.
    assert usage["total_cost_usd"] == (1.75 if catalog_price is not None else 0.75)
    assert usage["input_tokens"] == 200
    assert usage.get("native_cost_complete") is not True
    with pytest.raises(OmnigentError, match="cost_complete must be a bool"):
        _persist_native_cumulative_usage(
            conv.id, {"cumulative_input_tokens": 300, "cost_complete": "true"}, store
        )


@pytest.mark.parametrize("hide_cost", [False, True])
def test_subagent_cost_estimates_stay_display_only(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, hide_cost: bool
) -> None:
    monkeypatch.setenv("OMNIGENT_HIDE_COST", "1" if hide_cost else "0")
    store = SqlAlchemyConversationStore(db_uri)
    parent = store.create_conversation(title="claude", agent_id=_AGENT_ID)
    child = store.create_conversation(
        kind="sub_agent", title="Explore:a", parent_conversation_id=parent.id, agent_id=_AGENT_ID
    )
    _persist_native_cumulative_usage(
        parent.id, {"cumulative_cost_usd": 1.0, "subagent_costs_usd": {child.id: 0.4}}, store
    )
    # A lower estimate keeps the maximum; a new child merges in.
    _persist_native_cumulative_usage(
        parent.id,
        {"policy_cost_usd": 1.2, "subagent_costs_usd": {child.id: 0.3, _OTHER_CHILD: 0.1}},
        store,
    )

    usage = _usage(store, parent.id)
    assert usage["subagent_costs_usd"] == {child.id: 0.4, _OTHER_CHILD: 0.1}
    # The parent's bill already includes the child's spend; nothing adds it again.
    assert usage["total_cost_usd"] == 1.0
    assert usage["policy_cost_usd"] == 1.2
    assert load_session_usage(parent.id, store)["total_cost_usd"] == 1.0
    tree = store.list_spawn_tree_usage(parent.id, limit=10).data
    costs = {cost.id: cost for cost in _agent_costs(tree, parent.id)}
    assert (costs[parent.id].cost_usd, costs[parent.id].estimated_cost_usd) == (
        None if hide_cost else 1.0,
        None,
    )
    assert (costs[child.id].cost_usd, costs[child.id].estimated_cost_usd) == (
        None,
        None if hide_cost else 0.4,
    )

    _persist_native_cumulative_usage(child.id, {"cumulative_cost_usd": 0.3}, store)
    tree = store.list_spawn_tree_usage(parent.id, limit=10).data
    costs = {cost.id: cost for cost in _agent_costs(tree, parent.id)}
    assert (costs[child.id].cost_usd, costs[child.id].estimated_cost_usd) == (
        None if hide_cost else 0.3,
        None,
    )
    assert _usage(store, parent.id) == usage
    assert _usage(store, child.id)["total_cost_usd"] == 0.3
    totals = load_session_usage(parent.id, store)
    assert totals["total_cost_usd"] == 1.3
    assert totals["policy_cost_usd"] == 1.5


@pytest.mark.parametrize(
    ("estimates", "kept"),
    [
        ([0.1], {}),
        ({_OTHER_CHILD: -1, _CHILD: 0.1}, {_CHILD: 0.1}),
        ({_OTHER_CHILD: float("nan")}, {}),
        ({_OTHER_CHILD: True}, {}),
        # Too large for a float: dropped rather than raising OverflowError.
        ({_OTHER_CHILD: 10**400}, {}),
        # Only conversation ids are stored, which bounds each key's size.
        ({"conv_child": 0.1, "f" * 256: 0.1}, {}),
    ],
)
def test_malformed_subagent_estimates_never_block_authoritative_costs(
    db_uri: str, estimates: object, kept: dict[str, float]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="claude", agent_id=_AGENT_ID)
    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_cost_usd": 1.0, "policy_cost_usd": 1.5, "subagent_costs_usd": estimates},
        store,
    )
    usage = _usage(store, conv.id)
    assert (usage["total_cost_usd"], usage["policy_cost_usd"]) == (1.0, 1.5)
    assert usage.get("subagent_costs_usd", {}) == kept


def test_subagent_estimates_past_the_cap_keep_costs_advancing(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="claude", agent_id=_AGENT_ID)
    # The largest stored entries: full-length ids and long fractional costs.
    full = {f"{index:032x}": 123456789.123456 for index in range(200)}
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 1.0, "subagent_costs_usd": full}, store
    )
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_cost_usd": 2.0,
            "policy_cost_usd": 2.0,
            "subagent_costs_usd": {**full, f"{0:032x}": 123456790.5, _OTHER_CHILD: 0.2},
        },
        store,
    )
    usage = _usage(store, conv.id)
    assert (usage["total_cost_usd"], usage["policy_cost_usd"]) == (2.0, 2.0)
    assert len(usage["subagent_costs_usd"]) == 200
    assert usage["subagent_costs_usd"][f"{0:032x}"] == 123456790.5
    assert _OTHER_CHILD not in usage["subagent_costs_usd"]
    # Even uncompressed, a full map stays far inside MySQL's 65,535-byte usage column.
    assert len(json.dumps(usage)) < 20_000


@pytest.mark.parametrize(
    ("reports", "expected_policy_costs"),
    [
        pytest.param(
            [(30.0, 30.0), (30.0, 46.0), (45.0, None), (50.0, None), (60.0, 60.0)],
            [30.0, 46.0, 46.0, 46.0, 60.0],
            id="settled-estimate-is-not-counted-twice",
        ),
        pytest.param(
            [(30.0, 90.0), (30.0, 60.0), (45.0, None), (60.0, None), (75.0, 75.0)],
            [90.0, 90.0, 105.0, 120.0, 135.0],
            id="lagging-reporter-keeps-display-only-growth",
        ),
        pytest.param([(10.0, None), (20.0, None)], [None, None], id="display-only-harness"),
    ],
)
def test_policy_cost_follows_the_reporters_stream(
    db_uri: str,
    reports: list[tuple[float, float | None]],
    expected_policy_costs: list[float | None],
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="claude", agent_id=_AGENT_ID)
    policy_costs = []
    for display_cost, policy_cost in reports:
        report = {"cumulative_cost_usd": display_cost}
        if policy_cost is not None:
            report["policy_cost_usd"] = policy_cost
        _persist_native_cumulative_usage(conv.id, report, store)
        policy_costs.append(_usage(store, conv.id).get("policy_cost_usd"))
    assert policy_costs == expected_policy_costs


def test_policy_cost_ignores_a_reporter_figure_another_writer_superseded(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="claude", agent_id=_AGENT_ID)
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 30.0, "policy_cost_usd": 30.0}, store
    )
    # An older server raises enforcement without recording the reporter's figure.
    store.set_session_usage(conv.id, {**_usage(store, conv.id), "policy_cost_usd": 46.0})

    _persist_native_cumulative_usage(conv.id, {"cumulative_cost_usd": 45.0}, store)
    assert _usage(store, conv.id)["policy_cost_usd"] == 46.0
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 60.0, "policy_cost_usd": 60.0}, store
    )
    assert _usage(store, conv.id)["policy_cost_usd"] == 60.0


def test_per_model_cost_sums_across_model_switch(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="switch", agent_id=_AGENT_ID)

    # Cumulative session cost climbs on opus, then keeps climbing after a
    # /model switch to sonnet (native /cost is a running session total).
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 3.0, "model": "claude-opus-4-8"}, store
    )
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 10.80, "model": "claude-opus-4-8"}, store
    )
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 11.91, "model": "claude-sonnet-4-5"}, store
    )

    usage = _usage(store, conv.id)
    by_model = usage["by_model"]
    # Each model holds only its own spend (opus's growth 0->10.80, sonnet's
    # 10.80->11.91), and the buckets sum to the flat total — the bug fixed here.
    assert usage["total_cost_usd"] == pytest.approx(11.91)
    assert by_model["claude-opus-4-8"]["total_cost_usd"] == pytest.approx(10.80)
    assert by_model["claude-sonnet-4-5"]["total_cost_usd"] == pytest.approx(1.11)
    assert sum(m["total_cost_usd"] for m in by_model.values()) == pytest.approx(11.91)


def test_per_model_cost_accumulates_when_switching_back(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="switch-back", agent_id=_AGENT_ID)

    # A -> B -> A: model A's bucket must accumulate across its two separate
    # active spans (not be overwritten on the second visit), so the returning
    # model's growth adds onto its earlier spend.
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 10.0, "model": "model-a"}, store
    )
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 12.50, "model": "model-b"}, store
    )
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 15.0, "model": "model-a"}, store
    )

    usage = _usage(store, conv.id)
    by_model = usage["by_model"]
    # A = 10.0 (first span) + 2.50 (15.0 - 12.50 on return); B = 12.50 - 10.0.
    assert usage["total_cost_usd"] == pytest.approx(15.0)
    assert by_model["model-a"]["total_cost_usd"] == pytest.approx(12.50)
    assert by_model["model-b"]["total_cost_usd"] == pytest.approx(2.50)
    assert sum(m["total_cost_usd"] for m in by_model.values()) == pytest.approx(15.0)


def test_single_model_bucket_equals_flat_total(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="single", agent_id=_AGENT_ID)

    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 2.0, "model": "claude-opus-4-8"}, store
    )
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_cost_usd": 5.5, "model": "claude-opus-4-8"}, store
    )

    usage = _usage(store, conv.id)
    assert usage["total_cost_usd"] == pytest.approx(5.5)
    assert usage["by_model"]["claude-opus-4-8"]["total_cost_usd"] == pytest.approx(5.5)


def test_lowered_report_does_not_claw_back_bucket(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="rebased", agent_id=_AGENT_ID)

    _persist_native_cumulative_usage(conv.id, {"cumulative_cost_usd": 10.0, "model": "m1"}, store)
    # A forged / rebased lower report: the flat total is monotonic-clamped, and
    # the per-model delta is clamped >= 0, so neither is clawed back.
    _persist_native_cumulative_usage(conv.id, {"cumulative_cost_usd": 2.0, "model": "m1"}, store)

    usage = _usage(store, conv.id)
    assert usage["total_cost_usd"] == pytest.approx(10.0)
    assert usage["by_model"]["m1"]["total_cost_usd"] == pytest.approx(10.0)


def test_per_model_tokens_accumulate_from_cumulative(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="tokens", agent_id=_AGENT_ID)

    # codex-native style: cumulative token totals plus an explicit cost.
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100,
            "cumulative_output_tokens": 20,
            "cumulative_cost_usd": 1.0,
            "model": "gpt-5.6",
        },
        store,
    )
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 300,
            "cumulative_output_tokens": 50,
            "cumulative_cost_usd": 3.0,
            "model": "gpt-5.6",
        },
        store,
    )

    usage = _usage(store, conv.id)
    bucket = usage["by_model"]["gpt-5.6"]
    # The bucket accumulates deltas to match the flat cumulative session totals.
    assert bucket["input_tokens"] == usage["input_tokens"] == 300
    assert bucket["output_tokens"] == usage["output_tokens"] == 50
    assert bucket["total_tokens"] == usage["total_tokens"] == 350
    assert bucket["total_cost_usd"] == pytest.approx(3.0)


def test_per_model_tokens_sum_across_model_switch(db_uri: str) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="switch-tokens", agent_id=_AGENT_ID)

    # codex-style: cumulative tokens (with explicit cost to avoid the catalog)
    # climb on opus, then keep climbing after a /model switch to sonnet.
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100,
            "cumulative_output_tokens": 20,
            "cumulative_cost_usd": 3.0,
            "model": "claude-opus-4-8",
        },
        store,
    )
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 300,
            "cumulative_output_tokens": 60,
            "cumulative_cost_usd": 11.91,
            "model": "claude-sonnet-4-5",
        },
        store,
    )

    usage = _usage(store, conv.id)
    opus = usage["by_model"]["claude-opus-4-8"]
    sonnet = usage["by_model"]["claude-sonnet-4-5"]
    # Each model holds only its own token growth, and the per-model token +
    # cost buckets sum to the flat session totals across the switch.
    assert opus["input_tokens"] == 100
    assert sonnet["input_tokens"] == 200
    assert opus["input_tokens"] + sonnet["input_tokens"] == usage["input_tokens"] == 300
    assert opus["output_tokens"] + sonnet["output_tokens"] == usage["output_tokens"] == 60
    assert opus["total_tokens"] + sonnet["total_tokens"] == usage["total_tokens"] == 360
    assert opus["total_cost_usd"] + sonnet["total_cost_usd"] == pytest.approx(11.91)


def test_token_priced_bucket_matches_flat_cost(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="codex-priced", agent_id=_AGENT_ID)

    # codex-native reports cumulative tokens but NO explicit cost, so cost is
    # computed from the running token totals. Stub pricing so the test does not
    # depend on the live catalog; assert the per-model cost bucket still tracks
    # the flat token-priced total (the elif-has_tokens branch feeds by_model).
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: {"stub": True},
    )
    monkeypatch.setattr(
        "omnigent.llms.context_window.compute_llm_cost",
        lambda usage, pricing: float(usage.get("total_tokens", 0)) * 0.01,
    )

    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_input_tokens": 200, "cumulative_output_tokens": 50, "model": "gpt-5.6"},
        store,
    )

    usage = _usage(store, conv.id)
    # total_tokens = 200 (input) + 0 (cache) + 50 (output) = 250; cost = 2.50.
    assert usage["total_cost_usd"] == pytest.approx(2.50)
    assert usage["by_model"]["gpt-5.6"]["total_cost_usd"] == pytest.approx(2.50)


@pytest.fixture
def native_prices(monkeypatch: pytest.MonkeyPatch) -> dict[str, ModelPricing | None]:
    prices: dict[str, ModelPricing | None] = {
        "model-a": ModelPricing(10e-6, 20e-6, cache_read_per_token=1e-6),
        "model-b": ModelPricing(1e-6, 2e-6, cache_read_per_token=0.1e-6),
    }
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda model, **kwargs: prices.get(model),
    )
    return prices


@pytest.mark.parametrize("models", [("model-a", "model-b"), ("model-b", "model-a")])
def test_token_priced_model_switch_prices_only_growth(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    native_prices: dict[str, ModelPricing | None],
    models: tuple[str, str],
) -> None:
    from omnigent.server.auth import LEVEL_OWNER
    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="token-model-switch", agent_id=_AGENT_ID)
    owner = "owner@example.com"
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(owner)
    permissions.grant(owner, conv.id, LEVEL_OWNER)
    first, second = models
    first_cost = 10.0 if first == "model-a" else 1.0
    second_cost = 11.0 - first_cost
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_678_400)
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_input_tokens": 1_000_000, "model": first}, store
    )
    monkeypatch.setattr("omnigent.db.utils.now_epoch", lambda: 1_784_764_800)
    report = {"cumulative_input_tokens": 2_000_000, "model": second}
    _persist_native_cumulative_usage(conv.id, report, store)

    usage = _usage(store, conv.id)
    assert usage["total_cost_usd"] == pytest.approx(11.0)
    assert usage["by_model"][first]["total_cost_usd"] == pytest.approx(first_cost)
    assert usage["by_model"][second]["total_cost_usd"] == pytest.approx(second_cost)
    assert store.sum_daily_cost(owner, "2026-07-22") == pytest.approx(11.0)
    assert store.sum_daily_cost(owner, "2026-07-23") == pytest.approx(second_cost)

    # Replays and a model-only change bill nothing; switching back bills new tokens.
    for replay in (report, {**report, "model": first}, report):
        _persist_native_cumulative_usage(conv.id, replay, store)
    assert store.sum_daily_cost(owner, "2026-07-22") == pytest.approx(11.0)
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_input_tokens": 3_000_000, "model": first}, store
    )
    usage = _usage(store, conv.id)
    assert usage["total_cost_usd"] == pytest.approx(11.0 + first_cost)
    assert usage["by_model"][first]["input_tokens"] == 2_000_000
    assert usage["by_model"][second]["input_tokens"] == 1_000_000
    assert sum(bucket["total_cost_usd"] for bucket in usage["by_model"].values()) == pytest.approx(
        usage["total_cost_usd"]
    )
    assert store.sum_daily_cost(owner, "2026-07-22") == pytest.approx(usage["total_cost_usd"])


def test_token_pricing_lowered_counts_and_cache_recovery_never_rebill(
    db_uri: str, native_prices: dict[str, ModelPricing | None]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="token-recovery", agent_id=_AGENT_ID)
    for model, total, cached, output, expected in [
        ("model-a", 1_000_000, 600_000, 100_000, 6.6),
        ("model-b", 500_000, None, 50_000, 6.6),
        ("model-b", 1_000_000, 600_000, 100_000, 6.6),
        ("model-b", 1_500_000, 900_000, 200_000, 7.03),
        ("model-b", 1_500_000, 900_000, 200_000, 7.03),
        ("model-b", 500_000, None, 50_000, 7.03),
        ("model-b", 1_500_000, 900_000, 200_000, 7.03),
    ]:
        report = {
            "cumulative_input_tokens": total,
            "cumulative_output_tokens": output,
            "model": model,
        }
        if cached is not None:
            report["cumulative_cache_read_input_tokens"] = cached
        _persist_native_cumulative_usage(conv.id, report, store)
        assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected)
    usage = _usage(store, conv.id)
    bucket = usage["by_model"]["model-b"]
    assert bucket["input_tokens"] == 200_000
    assert bucket["cache_read_input_tokens"] == 300_000
    assert bucket["output_tokens"] == 100_000
    assert bucket["total_tokens"] == 600_000
    assert bucket["total_cost_usd"] == pytest.approx(0.43)
    assert usage["input_tokens"] == 600_000
    assert usage["cache_read_input_tokens"] == 900_000


def test_token_pricing_cache_reclassification_does_not_rebill_old_input(
    db_uri: str, native_prices: dict[str, ModelPricing | None]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="cache-reclassification", agent_id=_AGENT_ID)
    for model, total, cached, expected in [
        ("model-a", 100_000, 90_000, 0.19),
        ("model-b", 120_000, 0, 0.21),
        ("model-b", 120_000, 90_000, 0.21),
        ("model-b", 170_000, 120_000, 0.233),
    ]:
        _persist_native_cumulative_usage(
            conv.id,
            {
                "cumulative_input_tokens": total,
                "cumulative_cache_read_input_tokens": cached,
                "model": model,
            },
            store,
        )
        usage = _usage(store, conv.id)
        assert usage["input_tokens"] == total - cached
        assert usage["cache_read_input_tokens"] == cached
        assert usage["total_cost_usd"] == pytest.approx(expected)


@pytest.mark.parametrize(
    ("history", "expected"),
    [
        ({"total_cost_usd": 4.0}, 5.0),
        ({}, 2.0),
        ({"by_model": {"model-a": {"input_tokens": 1_000_000}}}, 1.0),
        (
            {
                "total_cost_usd": 0.75,
                "by_model": {"model-b": {"input_tokens": 1_000_000, "total_cost_usd": 0.75}},
            },
            2.0,
        ),
    ],
    ids=["legacy-priced", "legacy-unpriced", "unpriced-other-model", "single-model-fallback"],
)
def test_token_pricing_preserves_available_historical_baselines(
    db_uri: str,
    native_prices: dict[str, ModelPricing | None],
    history: dict,
    expected: float,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="historical-tokens", agent_id=_AGENT_ID)
    store.set_session_usage(
        conv.id, {"input_tokens": 1_000_000, "total_tokens": 1_000_000, **history}
    )
    report = {"cumulative_input_tokens": 2_000_000, "model": "model-b"}
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected)
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected)


@pytest.mark.parametrize("initially_priced", [False, True])
@pytest.mark.parametrize("recovered_input", [2_000_000, 3_000_000])
def test_token_pricing_recovers_growth_during_an_outage(
    db_uri: str,
    native_prices: dict[str, ModelPricing | None],
    initially_priced: bool,
    recovered_input: int,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="pricing-outage", agent_id=_AGENT_ID)
    price = native_prices["model-b"]
    if not initially_priced:
        native_prices["model-b"] = None
    report = {"cumulative_input_tokens": 1_000_000, "model": "model-b"}
    _persist_native_cumulative_usage(conv.id, report, store)
    if not initially_priced:
        assert "total_cost_usd" not in _usage(store, conv.id)
    native_prices["model-b"] = None
    _persist_native_cumulative_usage(
        conv.id, {**report, "cumulative_input_tokens": 2_000_000}, store
    )
    assert load_session_usage(conv.id, store).get("total_cost_usd", 0) == float(initially_priced)
    native_prices["model-b"] = price
    report["cumulative_input_tokens"] = recovered_input
    expected = recovered_input / 1_000_000
    for _ in range(2):
        _persist_native_cumulative_usage(conv.id, report, store)
        usage = _usage(store, conv.id)
        assert usage["total_cost_usd"] == pytest.approx(expected)
        assert usage["by_model"]["model-b"]["total_cost_usd"] == usage["total_cost_usd"]
        assert load_session_usage(conv.id, store)["total_cost_usd"] == usage["total_cost_usd"]
    native_prices["model-b"] = ModelPricing(100e-6, 200e-6)
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected)
    report["cumulative_input_tokens"] += 1_000_000
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected + 100.0)


def test_token_pricing_waits_for_each_pending_model_to_report_again(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, native_prices: dict[str, ModelPricing | None]
) -> None:
    looked_up: list[str] = []
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing_with_provider",
        lambda model, **kwargs: looked_up.append(model) or native_prices.get(model),
    )
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="pricing-outage-switch", agent_id=_AGENT_ID)
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_input_tokens": 1_000_000, "model": "model-b"}, store
    )
    prices = dict(native_prices)
    native_prices.update({"model-a": None, "model-b": None})
    _persist_native_cumulative_usage(
        conv.id, {"cumulative_input_tokens": 2_000_000, "model": "model-b"}, store
    )
    report = {"cumulative_input_tokens": 3_000_000, "model": "model-a"}
    _persist_native_cumulative_usage(conv.id, report, store)
    assert load_session_usage(conv.id, store)["total_cost_usd"] == pytest.approx(1.0)
    native_prices["model-a"] = prices["model-a"]
    _persist_native_cumulative_usage(conv.id, report, store)
    assert load_session_usage(conv.id, store)["total_cost_usd"] == pytest.approx(11.0)
    native_prices["model-b"] = prices["model-b"]
    looked_up.clear()
    _persist_native_cumulative_usage(conv.id, report, store)
    assert looked_up == ["model-a"]
    assert load_session_usage(conv.id, store)["total_cost_usd"] == pytest.approx(11.0)
    for _ in range(2):
        _persist_native_cumulative_usage(conv.id, {**report, "model": "model-b"}, store)
        usage = _usage(store, conv.id)
        assert load_session_usage(conv.id, store)["total_cost_usd"] == pytest.approx(12.0)
        assert usage["by_model"]["model-a"]["total_cost_usd"] == pytest.approx(10.0)
        assert usage["by_model"]["model-b"]["total_cost_usd"] == pytest.approx(2.0)


@pytest.mark.parametrize("reported_cost", [0.0, 2.5])
def test_token_pricing_pending_usage_respects_authoritative_costs(
    db_uri: str, native_prices: dict[str, ModelPricing | None], reported_cost: float
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="outage-authoritative-cost", agent_id=_AGENT_ID)
    report = {"cumulative_input_tokens": 1_000_000, "model": "model-b"}
    _persist_native_cumulative_usage(conv.id, report, store)
    price = native_prices["model-b"]
    native_prices["model-b"] = None
    report["cumulative_input_tokens"] = 2_000_000
    _persist_native_cumulative_usage(conv.id, report, store)
    _persist_native_cumulative_usage(
        conv.id, {**report, "cumulative_cost_usd": reported_cost}, store
    )
    native_prices["model-b"] = price
    for _ in range(2):
        _persist_native_cumulative_usage(conv.id, report, store)
        assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(max(2.0, reported_cost))
    report["cumulative_input_tokens"] = 3_000_000
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(max(2.0, reported_cost) + 1.0)


@pytest.mark.parametrize("reported_cost", [0.0, 0.75, 2.0])
def test_token_pricing_first_explicit_baseline_is_not_repriced(
    db_uri: str, native_prices: dict[str, ModelPricing | None], reported_cost: float
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="explicit-token-baseline", agent_id=_AGENT_ID)
    report = {"cumulative_input_tokens": 1_000_000, "model": "model-b"}
    _persist_native_cumulative_usage(
        conv.id, {**report, "cumulative_cost_usd": reported_cost}, store
    )
    for _ in range(2):
        _persist_native_cumulative_usage(conv.id, report, store)
        assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(reported_cost)
    report["cumulative_input_tokens"] = 2_000_000
    _persist_native_cumulative_usage(conv.id, report, store)
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(reported_cost + 1.0)


@pytest.mark.parametrize("same_model", [False, True])
def test_token_pricing_legacy_baseline_uses_flat_counts_not_inflated_buckets(
    db_uri: str, native_prices: dict[str, ModelPricing | None], same_model: bool
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="legacy-cache-correction", agent_id=_AGENT_ID)
    # Older attribution added cache reads without removing their earlier uncached tokens.
    store.set_session_usage(
        conv.id,
        {
            "input_tokens": 10_000,
            "cache_read_input_tokens": 90_000,
            "total_tokens": 100_000,
            "total_cost_usd": 1.0,
            "by_model": {
                "model-a": {
                    "input_tokens": 100_000,
                    "cache_read_input_tokens": 90_000,
                    "total_tokens": 100_000,
                    "total_cost_usd": 1.0,
                }
            },
        },
    )
    model = "model-a" if same_model else "model-b"
    expected = 1.5 if same_model else 1.05
    report = {"cumulative_input_tokens": 150_000, "model": model}
    for _ in range(2):
        _persist_native_cumulative_usage(conv.id, report, store)
        assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(expected)


def test_token_report_without_cache_field_keeps_persisted_cache_split(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="codex-cache-miss", agent_id=_AGENT_ID)

    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: ModelPricing(
            input_per_token=2.5e-6,
            output_per_token=10e-6,
            cache_read_per_token=0.25e-6,
            cache_write_per_token=None,
        ),
    )

    # Cache-heavy turn: 100K cumulative input, 90K of them cache reads.
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100_000,
            "cumulative_cache_read_input_tokens": 90_000,
            "cumulative_output_tokens": 200,
            "model": "gpt-5.6",
        },
        store,
    )
    # Cache-miss turn: the cumulative cached count is unchanged, and the
    # report omits it. The persisted split must carry forward rather than
    # re-billing the 90K cache reads at the full input rate.
    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_input_tokens": 200_000, "cumulative_output_tokens": 400, "model": "gpt-5.6"},
        store,
    )

    usage = _usage(store, conv.id)
    expected_cost = (110_000 * 2.5 + 90_000 * 0.25 + 400 * 10) / 1_000_000
    assert usage["cache_read_input_tokens"] == 90_000
    assert usage["input_tokens"] == 110_000
    assert usage["total_tokens"] == 200_400
    assert usage["total_cost_usd"] == pytest.approx(expected_cost)
    bucket = usage["by_model"]["gpt-5.6"]
    assert bucket["input_tokens"] == 110_000
    assert bucket["cache_read_input_tokens"] == 90_000
    assert bucket["total_cost_usd"] == pytest.approx(expected_cost)


def test_explicit_zero_cache_count_replaces_persisted_split(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="codex-cache-zero", agent_id=_AGENT_ID)

    # Only token splits are asserted here; keep the token-pricing branch off
    # the live catalog so the test is deterministic and offline.
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: None,
    )

    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100_000,
            "cumulative_cache_read_input_tokens": 90_000,
            "cumulative_output_tokens": 200,
            "model": "gpt-5.6",
        },
        store,
    )
    # An explicit zero is a report, not an omission: it is honored as-is.
    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 120_000,
            "cumulative_cache_read_input_tokens": 0,
            "cumulative_output_tokens": 300,
            "model": "gpt-5.6",
        },
        store,
    )

    usage = _usage(store, conv.id)
    assert usage["cache_read_input_tokens"] == 0
    assert usage["input_tokens"] == 120_000


def test_carried_cache_count_is_clamped_to_a_lowered_input_total(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="codex-cache-lowered", agent_id=_AGENT_ID)

    # Only token splits are asserted here; keep the token-pricing branch off
    # the live catalog so the test is deterministic and offline.
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: None,
    )

    _persist_native_cumulative_usage(
        conv.id,
        {
            "cumulative_input_tokens": 100_000,
            "cumulative_cache_read_input_tokens": 90_000,
            "cumulative_output_tokens": 200,
            "model": "gpt-5.6",
        },
        store,
    )
    # A lowered cumulative total without a cache count keeps the carried split
    # within the reported input, and later reports carry that clamped count.
    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_input_tokens": 50_000, "cumulative_output_tokens": 250, "model": "gpt-5.6"},
        store,
    )
    assert _usage(store, conv.id)["cache_read_input_tokens"] == 50_000
    assert _usage(store, conv.id)["input_tokens"] == 0

    _persist_native_cumulative_usage(
        conv.id,
        {"cumulative_input_tokens": 200_000, "cumulative_output_tokens": 400, "model": "gpt-5.6"},
        store,
    )
    usage = _usage(store, conv.id)
    assert usage["cache_read_input_tokens"] == 50_000
    assert usage["input_tokens"] == 150_000


def _conversation_point_reads(statements: list[str]) -> list[str]:
    """Filter captured SQL to point reads of a single conversation row."""
    matches: list[str] = []
    for raw in statements:
        normalized = " ".join(raw.split())
        if "FROM conversations" not in normalized or " WHERE " not in normalized:
            continue
        where = normalized.split(" WHERE ", 1)[1]
        if "conversations.id = " in where and "root_conversation_id" not in where:
            matches.append(normalized)
    return matches


def _conversation_tree_scans(statements: list[str]) -> list[str]:
    """Filter captured SQL to page loads of one spawn tree."""
    matches: list[str] = []
    for raw in statements:
        normalized = " ".join(raw.split())
        if "FROM conversations" not in normalized or " WHERE " not in normalized:
            continue
        if "root_conversation_id = " in normalized.split(" WHERE ", 1)[1]:
            matches.append(normalized)
    return matches


@pytest.mark.asyncio
async def test_flush_with_stale_row_keeps_monotonic_clamp(db_uri: str) -> None:
    """A stale caller-held row must not weaken the forged-low-report clamp.

    The events route reads the conversation at request start (authorization)
    and hands that row to the usage flush for the read-only tree walks. If a
    concurrent report persists a higher cost AFTER that read, a forged low
    report on the stale-row request must still be a no-op: the own-usage
    persist baselines its monotonic clamp on its own FRESH read, never on the
    caller's row (otherwise the replay could roll the persisted/enforced cost
    back and double-count the daily rollup delta).
    """
    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="stale-clamp", agent_id=_AGENT_ID)
    # The route's access-check row, read while the persisted cost was $0.
    stale_row = store.get_conversation(conv.id)
    assert stale_row is not None

    # A concurrent legitimate report lands after the access check.
    _persist_native_cumulative_usage(conv.id, {"cumulative_cost_usd": 10.0, "model": "m1"}, store)

    # The stale-row request then delivers a (forged or delayed) lower report.
    await _persist_external_session_usage(
        conv.id,
        SessionEventInput(
            type="external_session_usage",
            data={"cumulative_cost_usd": 2.0, "model": "m1"},
        ),
        store,
        stale_row,
    )

    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_flush_with_supplied_row_skips_tree_root_rereads(db_uri: str) -> None:
    """The flush's read-only tree walks must reuse the supplied row's root.

    With the route's row in hand, the only conversation point read a flush
    may issue is the own-usage persist's fresh clamp baseline — the subtree
    roll-up and the ancestor publish take the root from the supplied row.
    """
    from sqlalchemy import event as sa_event

    from omnigent.db.utils import _engine_cache
    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="flush-reads", agent_id=_AGENT_ID)
    row = store.get_conversation(conv.id)
    assert row is not None

    engine = _engine_cache[db_uri]
    statements: list[str] = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        await _persist_external_session_usage(
            conv.id,
            SessionEventInput(
                type="external_session_usage",
                data={"cumulative_cost_usd": 3.0, "model": "m1"},
            ),
            store,
            row,
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", _on_exec)

    point_reads = _conversation_point_reads(statements)
    assert len(point_reads) == 1, (
        f"flush issued {len(point_reads)} conversation point reads (expected "
        f"1: the persist's fresh clamp baseline); statements={point_reads}"
    )
    # The subtree roll-up and the ancestor publish share one tree load; on a
    # large spawn tree each load pages the whole tree.
    tree_scans = _conversation_tree_scans(statements)
    assert len(tree_scans) == 1, (
        f"flush loaded the spawn tree {len(tree_scans)} times (expected 1); "
        f"statements={tree_scans}"
    )
    assert _usage(store, conv.id)["total_cost_usd"] == pytest.approx(3.0)


@dataclass
class _UsageTree:
    """root -> {mid -> leaf -> grandchild, sibling}; each node holds known spend."""

    root: str
    mid: str
    sibling: str
    leaf: str
    grandchild: str


def _seed_usage_tree(
    store: SqlAlchemyConversationStore, ids: _UsageTree | None = None
) -> _UsageTree:
    """Seed the tree, reusing *ids* (as an imported session keeps them) when given."""

    def create(name: str, **kwargs: Any) -> Conversation:
        return store.create_conversation(
            conversation_id=getattr(ids, name) if ids is not None else None, **kwargs
        )

    root = create("root", title="root", agent_id=_AGENT_ID)
    mid = create("mid", kind="sub_agent", parent_conversation_id=root.id)
    sibling = create("sibling", kind="sub_agent", parent_conversation_id=root.id)
    leaf = create("leaf", kind="sub_agent", parent_conversation_id=mid.id)
    grandchild = create("grandchild", kind="sub_agent", parent_conversation_id=leaf.id)
    # Powers of two give every subtree a unique total, so summing the wrong
    # subtree (sibling included, grandchild dropped) changes the number.
    for conv, cost, tokens in (
        (root, 1.0, 10),
        (mid, 2.0, 20),
        (sibling, 8.0, 80),
        (leaf, 4.0, 40),
        (grandchild, 16.0, 160),
    ):
        store.set_session_usage(
            conv.id,
            {
                "total_cost_usd": cost,
                "input_tokens": tokens,
                "by_model": {"m1": {"input_tokens": tokens, "total_cost_usd": cost}},
            },
        )
    return _UsageTree(root.id, mid.id, sibling.id, leaf.id, grandchild.id)


class _UsageRecorder:
    """Stands in for ``session_stream``, keeping only ``session.usage`` events."""

    def __init__(self) -> None:
        self.events: list[dict] = []

    def publish(self, session_id: str, event: dict) -> None:
        if event.get("type") == "session.usage":
            assert event["conversation_id"] == session_id
            self.events.append(event)


@pytest.fixture
def usage_events(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    from omnigent.server.routes import sessions as sessions_facade

    recorder = _UsageRecorder()
    # Orchestration reaches ``session_stream`` through the facade at call time.
    monkeypatch.setattr(sessions_facade, "session_stream", recorder)
    return recorder.events


@contextmanager
def _captured_sql(db_uri: str) -> Iterator[list[str]]:
    from sqlalchemy import event as sa_event

    from omnigent.db.utils import _engine_cache

    engine = _engine_cache[db_uri]
    statements: list[str] = []

    def _on_exec(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sa_event.listen(engine, "before_cursor_execute", _on_exec)
    try:
        yield statements
    finally:
        sa_event.remove(engine, "before_cursor_execute", _on_exec)


class _UsagePageStore(SqlAlchemyConversationStore):
    """Serves the usage roll-up from ``list_spawn_tree_usage``; counts full-row tree listings."""

    def __init__(self, db_uri: str) -> None:
        super().__init__(db_uri)
        self.full_tree_listings = 0

    def list_spawn_tree_usage_page(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage] | None:
        # The seeded tree fits one page.
        assert after is None
        return self.list_spawn_tree_usage(root_conversation_id, limit=limit)

    def list_conversations(self, *args: object, **kwargs: object) -> PagedList[Conversation]:
        if kwargs.get("root_conversation_id") is not None:
            self.full_tree_listings += 1
        return super().list_conversations(*args, **kwargs)  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_read", [False, True], ids=["full-rows", "usage-read"])
@pytest.mark.parametrize(
    ("caller_row", "expected_tree_scans"),
    [
        pytest.param("fresh", 1, id="fresh-row"),
        pytest.param("absent", 1, id="no-row"),
        # The row predates a re-parent and claims the child is top-level, so its
        # root hint names a tree the child is not in: the verified load
        # re-resolves the root, and the ancestors must come from the fresh tree.
        pytest.param("stale-top-level", 2, id="stale-row-claims-top-level"),
    ],
)
async def test_child_flush_publishes_every_ancestor_from_one_tree_load(
    db_uri: str,
    usage_events: list[dict],
    caller_row: str,
    expected_tree_scans: int,
    usage_read: bool,
) -> None:
    """
    A sub-agent's flush re-publishes each ancestor's subtree from its own tree read.

    A store's usage read gives the same events, with no full-row tree listing.
    """
    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    store = _UsagePageStore(db_uri) if usage_read else SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    row = store.get_conversation(tree.leaf)
    assert row is not None
    conv_arg = {
        "fresh": row,
        "absent": None,
        "stale-top-level": dataclasses.replace(
            row, root_conversation_id=row.id, parent_conversation_id=None
        ),
    }[caller_row]

    with _captured_sql(db_uri) as statements:
        await _persist_external_session_usage(
            tree.leaf,
            SessionEventInput(
                type="external_session_usage",
                data={"context_tokens": 1234, "cumulative_cost_usd": 4.5, "model": "m1"},
            ),
            store,
            conv_arg,
        )

    tree_scans = _conversation_tree_scans(statements)
    assert len(tree_scans) == expected_tree_scans, tree_scans
    if usage_read:
        assert store.full_tree_listings == 0
    # leaf = 4.5 + grandchild 16; mid adds 2; root adds 1 + sibling 8. The
    # sibling gets no event, and context_tokens rides only on the leaf's own.
    assert [(e["conversation_id"], e["total_cost_usd"]) for e in usage_events] == [
        (tree.leaf, 20.5),
        (tree.mid, 22.5),
        (tree.root, 31.5),
    ]
    assert [e.get("context_tokens") for e in usage_events] == [1234, None, None]
    assert [e["usage_by_model"]["m1"]["input_tokens"] for e in usage_events] == [200, 220, 310]


async def _flush(store: SqlAlchemyConversationStore, session_id: str, data: dict) -> None:
    """Deliver one usage report the way the events route does, with its row in hand."""
    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    await _persist_external_session_usage(
        session_id,
        SessionEventInput(type="external_session_usage", data=data),
        store,
        store.get_conversation(session_id),
    )


def _latest_costs(events: list[dict]) -> dict[str, float]:
    """Each conversation's most recently published subtree cost."""
    return {e["conversation_id"]: e["total_cost_usd"] for e in events if "total_cost_usd" in e}


@pytest.mark.asyncio
async def test_a_flush_burst_settles_every_badge_on_its_subtree_total(
    db_uri: str,
    usage_events: list[dict],
) -> None:
    """Back-to-back flushes in one tree leave every badge on the store's total.

    Each flush publishes its own context fields before it returns. Once the
    burst's roll-ups have run, each reporter and each of its ancestors last
    showed its current subtree total, and a session outside every reporter's
    ancestor chain got no event.
    """
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    burst = [
        (tree.leaf, {"cumulative_cost_usd": 4.5, "context_tokens": 11}),
        (tree.grandchild, {"cumulative_cost_usd": 20.0, "context_tokens": 22}),
        (tree.leaf, {"cumulative_cost_usd": 5.0, "context_tokens": 33}),
    ]
    for session_id, data in burst:
        await _flush(store, session_id, data)
        assert any(
            e["conversation_id"] == session_id
            and e.get("context_tokens") == data["context_tokens"]
            for e in usage_events
        ), f"the context of {data} was not published before its flush returned"

    # grandchild 20; leaf 5 + 20; mid adds 2; root adds 1 + sibling 8.
    settled = {tree.grandchild: 20.0, tree.leaf: 25.0, tree.mid: 27.0, tree.root: 36.0}
    with suppress(AssertionError):
        await poll_until_async(
            lambda: _latest_costs(usage_events) == settled, timeout_s=budget(10)
        )
    assert _latest_costs(usage_events) == settled
    assert all(e["conversation_id"] != tree.sibling for e in usage_events)


@pytest.mark.asyncio
async def test_flushes_in_different_trees_each_publish_before_returning(
    db_uri: str,
    usage_events: list[dict],
) -> None:
    """One spawn tree's roll-up never holds back another tree's badges."""
    store = SqlAlchemyConversationStore(db_uri)
    for tree in (_seed_usage_tree(store), _seed_usage_tree(store)):
        usage_events.clear()
        await _flush(store, tree.leaf, {"cumulative_cost_usd": 4.5})
        assert [(e["conversation_id"], e["total_cost_usd"]) for e in usage_events] == [
            (tree.leaf, 20.5),
            (tree.mid, 22.5),
            (tree.root, 31.5),
        ]


@pytest.mark.asyncio
async def test_hidden_cost_marks_every_event_of_a_flush_burst(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With cost hidden, every event a burst publishes says so and carries no cost."""
    from omnigent.server.routes._sessions.helpers import HIDE_COST_ENV_VAR
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    monkeypatch.setenv(HIDE_COST_ENV_VAR, "1")
    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    await _flush(store, tree.leaf, {"cumulative_cost_usd": 4.5, "context_tokens": 11})
    await _flush(store, tree.grandchild, {"cumulative_cost_usd": 20.0, "context_tokens": 22})

    # Each flush updates the root's badge once its roll-up has run.
    await poll_until_async(
        lambda: sum(e["conversation_id"] == tree.root for e in usage_events) >= 2,
        timeout_s=budget(10),
    )
    assert {e.get("context_tokens") for e in usage_events} >= {11, 22}
    assert all(e.get("cost_hidden") is True for e in usage_events), usage_events
    assert all("total_cost_usd" not in e for e in usage_events), usage_events


@pytest.mark.asyncio
async def test_workspaces_sharing_tree_ids_each_settle_their_own_badges(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two workspaces holding the same tree ids (an imported session) roll up apart.

    However their flushes interleave, each workspace's badges settle on its
    own totals, published in that workspace.
    """
    from omnigent.db.db_models import current_workspace_id, workspace_scope
    from omnigent.server.routes import sessions as sessions_facade
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    published: list[tuple[int, dict]] = []

    class _WorkspaceRecorder:
        def publish(self, session_id: str, event: dict) -> None:
            if event.get("type") == "session.usage":
                published.append((current_workspace_id(), event))

    monkeypatch.setattr(sessions_facade, "session_stream", _WorkspaceRecorder())
    store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(1):
        tree = _seed_usage_tree(store)
    with workspace_scope(2):
        _seed_usage_tree(store, ids=tree)

    for workspace_id, cost in ((1, 4.5), (2, 6.0), (1, 5.0)):
        with workspace_scope(workspace_id):
            await _flush(store, tree.leaf, {"cumulative_cost_usd": cost})

    def latest(workspace_id: int) -> dict[str, float]:
        return _latest_costs([e for w, e in published if w == workspace_id])

    # leaf = own + grandchild 16; mid adds 2; root adds 1 + sibling 8.
    settled = {
        1: {tree.leaf: 21.0, tree.mid: 23.0, tree.root: 32.0},
        2: {tree.leaf: 22.0, tree.mid: 24.0, tree.root: 33.0},
    }
    with suppress(AssertionError):
        await poll_until_async(
            lambda: {1: latest(1), 2: latest(2)} == settled, timeout_s=budget(10)
        )
    assert {1: latest(1), 2: latest(2)} == settled


@pytest.mark.asyncio
async def test_a_failed_rollup_fails_an_idle_trees_flush_after_persisting(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lone flush whose tree read fails returns the error, so its sender retries.

    Its usage is already persisted, so the cost gate still sees it.
    """
    from omnigent.server.routes._sessions import orchestration

    def _fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("tree read failed")

    monkeypatch.setattr(orchestration, "load_session_usage_and_tree_usage", _fail)
    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)

    with pytest.raises(RuntimeError, match="tree read failed"):
        await _flush(store, tree.leaf, {"cumulative_cost_usd": 4.5})

    assert _usage(store, tree.leaf)["total_cost_usd"] == pytest.approx(4.5)
    assert usage_events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_read", [False, True], ids=["full-rows", "usage-read"])
async def test_relay_turn_completion_publishes_every_ancestor_from_one_tree_load(
    db_uri: str,
    usage_events: list[dict],
    usage_read: bool,
) -> None:
    """
    A relayed ``response.completed`` rolls usage up its ancestors from one tree read.

    A store's usage read gives the same events, with no full-row tree listing.
    """
    import httpx

    from omnigent.server.routes._sessions.orchestration import _relay_runner_stream_once

    store = _UsagePageStore(db_uri) if usage_read else SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    events = [
        {"type": "response.in_progress", "response": {"id": "turn-1", "model": "m1"}},
        {
            "type": "response.completed",
            "response": {
                "id": "turn-1",
                "usage": {"input_tokens": 100, "output_tokens": 0, "cost_usd": 0.5, "model": "m1"},
            },
        },
    ]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    # Only the runner is faked; event handling and the store stay real.
    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=body))

    with _captured_sql(db_uri) as statements:
        async with httpx.AsyncClient(
            base_url="http://runner.example", transport=transport
        ) as runner:
            await _relay_runner_stream_once(tree.leaf, runner, store)

    # Reporting a new model reads the session and locks it for the update.
    # Rolling up usage must not read it a third time to resolve the root.
    point_reads = _conversation_point_reads(statements)
    assert len(point_reads) <= 2, point_reads
    tree_scans = _conversation_tree_scans(statements)
    assert len(tree_scans) == 1, tree_scans
    if usage_read:
        assert store.full_tree_listings == 0
    assert [(e["conversation_id"], e["total_cost_usd"]) for e in usage_events] == [
        (tree.leaf, 20.5),
        (tree.mid, 22.5),
        (tree.root, 31.5),
    ]
    assert [e["usage_by_model"]["m1"]["input_tokens"] for e in usage_events] == [300, 320, 410]


@pytest.mark.asyncio
async def test_context_only_flush_publishes_context_without_a_tree_read(
    db_uri: str,
    usage_events: list[dict],
) -> None:
    """A token/context report persists no usage, so it re-sums no subtree."""
    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    row = store.get_conversation(tree.leaf)

    with _captured_sql(db_uri) as statements:
        await _persist_external_session_usage(
            tree.leaf,
            SessionEventInput(
                type="external_session_usage",
                data={"context_tokens": 1234, "input_tokens": 5, "context_window": 200_000},
            ),
            store,
            row,
        )

    assert _conversation_tree_scans(statements) == []
    # No cost fields: the client keeps every badge's cached cost.
    assert usage_events == [
        {
            "type": "session.usage",
            "conversation_id": tree.leaf,
            "context_tokens": 1234,
            "context_window": 200_000,
        }
    ]


class _FrozenClock:
    """A monotonic clock that moves only when a test advances it."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _frozen_rollups(monkeypatch: pytest.MonkeyPatch) -> _FrozenClock:
    """Install a roll-up throttle on a frozen clock, so a flush defers until it advances."""
    from omnigent.server.routes._sessions import orchestration
    from omnigent.util.trailing_batch_throttle import TrailingBatchThrottle

    clock = _FrozenClock()
    throttle = TrailingBatchThrottle(
        min_interval_s=1.0, duration_multiple=10.0, max_interval_s=30.0, clock=clock
    )
    monkeypatch.setattr(orchestration, "_SUBTREE_USAGE_ROLLUPS", throttle)
    return clock


async def _wait_for_events(events: list[dict], count: int) -> None:
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    await poll_until_async(lambda: len(events) >= count, timeout_s=budget(10))


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_read", [False, True], ids=["full-rows", "usage-read"])
async def test_flushes_during_a_tree_rollup_share_one_later_rollup(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    usage_read: bool,
) -> None:
    """Flushes that land inside a tree's roll-up interval share one tree read.

    The first flush rolls up at once. The next two return before any roll-up,
    publishing only their context; one later roll-up then publishes each
    changed session and each ancestor once, with the settled totals. A store's
    usage read serves both roll-ups, with no full-row tree listing.
    """
    clock = _frozen_rollups(monkeypatch)
    store = _UsagePageStore(db_uri) if usage_read else SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    spawned: list[str] = []

    def create_background_task(coroutine):
        # A request-scoped store keeps its scope valid for the later roll-up.
        spawned.append("rollup")
        return asyncio.get_running_loop().create_task(coroutine)

    store.create_background_task = create_background_task  # type: ignore[attr-defined]

    await _flush(store, tree.leaf, {"cumulative_cost_usd": 4.5})
    assert [(e["conversation_id"], e["total_cost_usd"]) for e in usage_events] == [
        (tree.leaf, 20.5),
        (tree.mid, 22.5),
        (tree.root, 31.5),
    ]
    usage_events.clear()

    with _captured_sql(db_uri) as statements:
        await _flush(store, tree.grandchild, {"cumulative_cost_usd": 20.0, "context_tokens": 77})
        await _flush(store, tree.leaf, {"cumulative_cost_usd": 5.0})
        assert usage_events == [
            {"type": "session.usage", "conversation_id": tree.grandchild, "context_tokens": 77}
        ]
        assert _conversation_tree_scans(statements) == []

        clock.now = 30.0
        await _wait_for_events(usage_events, 5)

    assert len(_conversation_tree_scans(statements)) == 1
    assert spawned == ["rollup"]
    # grandchild 20; leaf 5 + 20; mid adds 2; root adds 1 + sibling 8.
    assert [(e["conversation_id"], e.get("total_cost_usd")) for e in usage_events[1:]] == [
        (tree.grandchild, 20.0),
        (tree.leaf, 25.0),
        (tree.mid, 27.0),
        (tree.root, 36.0),
    ]
    assert all("context_tokens" not in e for e in usage_events[1:])
    if usage_read:
        assert store.full_tree_listings == 0


@pytest.mark.asyncio
async def test_a_deferred_rollup_whose_first_reporter_was_deleted_settles_the_rest(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A queued reporter deleted before its roll-up doesn't stop the others' totals.

    The surviving reporters share one tree, which the roll-up reads once.
    """
    clock = _frozen_rollups(monkeypatch)
    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)

    await _flush(store, tree.leaf, {"cumulative_cost_usd": 4.5})
    await _flush(store, tree.grandchild, {"cumulative_cost_usd": 20.0})
    await _flush(store, tree.leaf, {"cumulative_cost_usd": 5.0})
    await _flush(store, tree.mid, {"cumulative_cost_usd": 2.5})
    usage_events.clear()
    assert await store.delete_conversation(tree.grandchild)

    with _captured_sql(db_uri) as statements:
        clock.now = 30.0
        await _wait_for_events(usage_events, 3)

    # One read finds the deleted reporter gone; one more serves both survivors.
    assert len(_conversation_tree_scans(statements)) == 2
    # Without the grandchild: leaf 5; mid adds 2.5; root adds 1 + sibling 8.
    assert [(e["conversation_id"], e["total_cost_usd"]) for e in usage_events] == [
        (tree.leaf, 5.0),
        (tree.mid, 7.5),
        (tree.root, 16.5),
    ]


async def _overlap_same_session_reports(
    monkeypatch: pytest.MonkeyPatch,
    store: SqlAlchemyConversationStore,
    session_id: str,
    older: dict,
    newer: dict,
) -> None:
    """Run *older* inline, land *newer* during its tree read, then let both settle."""
    import threading

    from omnigent.server.routes._sessions import orchestration
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    clock = _frozen_rollups(monkeypatch)
    entered, release = threading.Event(), threading.Event()
    load_tree = orchestration.load_session_usage_and_tree_usage

    def gated_load(*args: Any, **kwargs: Any) -> Any:
        if not entered.is_set():
            entered.set()
            assert release.wait(budget(10))
        return load_tree(*args, **kwargs)

    monkeypatch.setattr(orchestration, "load_session_usage_and_tree_usage", gated_load)
    first = asyncio.create_task(_flush(store, session_id, older))
    await poll_until_async(entered.is_set, timeout_s=budget(10))
    await _flush(store, session_id, newer)
    release.set()
    await first
    clock.now = 30.0
    # Nothing outlives the roll-up that was watching for newer context.
    assert orchestration._superseded_context.get(session_id) is None


def _context_values(events: list[dict], session_id: str, field: str) -> list[int]:
    return [e[field] for e in events if e["conversation_id"] == session_id and field in e]


@pytest.mark.asyncio
async def test_an_inline_rollup_never_overwrites_a_newer_reports_context(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report that lands while the same session's roll-up reads the tree keeps its context.

    The newer report publishes its context at once; the older report's roll-up,
    finishing later, publishes only cost, so the context ring stays on the newest
    value. The deferred roll-up then settles the cost on the newer report.
    """
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    await _overlap_same_session_reports(
        monkeypatch,
        store,
        tree.leaf,
        {"cumulative_cost_usd": 4.5, "context_tokens": 11},
        {"cumulative_cost_usd": 5.0, "context_tokens": 22},
    )
    # leaf 5 + grandchild 16; mid adds 2; root adds 1 + sibling 8.
    settled = {tree.leaf: 21.0, tree.mid: 23.0, tree.root: 32.0}
    await poll_until_async(lambda: _latest_costs(usage_events) == settled, timeout_s=budget(10))
    assert _context_values(usage_events, tree.leaf, "context_tokens") == [22]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older", "newer", "tokens", "windows"),
    [
        pytest.param(
            {"context_window": 300_000},
            {"context_tokens": 22},
            [22],
            [300_000],
            id="older-window-newer-tokens",
        ),
        pytest.param(
            {"context_tokens": 11},
            {"context_window": 500_000},
            [11],
            [500_000],
            id="older-tokens-newer-window",
        ),
    ],
)
async def test_a_newer_report_supersedes_only_the_context_fields_it_sent(
    db_uri: str,
    usage_events: list[dict],
    monkeypatch: pytest.MonkeyPatch,
    older: dict,
    newer: dict,
    tokens: list[int],
    windows: list[int],
) -> None:
    """The older roll-up still publishes each context field no newer report has sent."""
    from tests._helpers.polling import poll_until_async
    from tests.budgets import budget

    store = SqlAlchemyConversationStore(db_uri)
    tree = _seed_usage_tree(store)
    await _overlap_same_session_reports(
        monkeypatch,
        store,
        tree.leaf,
        {"cumulative_cost_usd": 4.5, **older},
        {"cumulative_cost_usd": 5.0, **newer},
    )
    settled = {tree.leaf: 21.0, tree.mid: 23.0, tree.root: 32.0}
    await poll_until_async(lambda: _latest_costs(usage_events) == settled, timeout_s=budget(10))
    assert _context_values(usage_events, tree.leaf, "context_tokens") == tokens
    assert _context_values(usage_events, tree.leaf, "context_window") == windows


@pytest.mark.asyncio
async def test_flush_telemetry_reports_the_callers_installation_id(db_uri: str) -> None:
    """The usage event names the posting machine from its request header only.

    The header is what makes the attribution free: the server never looks the
    host up, so a flush from a client that sends no header leaves the field
    unset rather than costing a read.
    """
    from unittest.mock import patch

    from omnigent.server.routes._sessions.orchestration import (
        _persist_external_session_usage,
    )
    from omnigent.server.schemas import SessionEventInput

    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="flush-telemetry", agent_id=_AGENT_ID)
    row = store.get_conversation(conv.id)
    assert row is not None

    events: list = []
    with patch(
        "omnigent.server.routes._sessions.orchestration._tel_emit",
        side_effect=events.append,
    ):
        await _persist_external_session_usage(
            conv.id,
            SessionEventInput(
                type="external_session_usage",
                data={"cumulative_cost_usd": 3.0, "model": "m1"},
            ),
            store,
            row,
            "alice@example.com",
            "inst-host-9",
        )
        await _persist_external_session_usage(
            conv.id,
            SessionEventInput(
                type="external_session_usage",
                data={"cumulative_cost_usd": 4.0, "model": "m1"},
            ),
            store,
            row,
            "alice@example.com",
        )

    assert [e.host_installation_id for e in events] == ["inst-host-9", None]
