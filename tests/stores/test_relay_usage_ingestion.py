"""Regression tests for relay usage ingestion.

Runner-reported usage must never lower a session's cumulative cost or token
totals, and must never make them non-finite. The cost-budget gate reads
``total_cost_usd``, so a reset or a NaN there would disable enforcement.

The store is an in-memory stand-in that applies deltas with the production
merge (:func:`apply_session_usage_delta`). The catalog pricing lookup is
stubbed so each test controls the per-token rates.
"""

from __future__ import annotations

import itertools
import math
from typing import Any

import pytest

from omnigent.llms import context_window
from omnigent.llms.context_window import ModelPricing
from omnigent.onboarding import provider_config
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import apply_session_usage_delta

_SESSION_ID = "conv_relay_usage"
_MODEL = "test-model"
_PRICING = ModelPricing(input_per_token=1e-6, output_per_token=2e-6)
_NEAR_MAX = 1.7e308
_NORMAL = {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}
_NORMAL_COST = 1000 * 1e-6 + 500 * 2e-6


class _UsageStore:
    """In-memory ``session_usage`` holder; a ``None`` conversation means nothing to bill."""

    def __init__(self) -> None:
        self.usage: dict[str, Any] = {}

    def get_conversation(self, session_id: str) -> None:
        return None

    def increment_session_usage(self, session_id: str, delta: dict[str, Any]) -> dict[str, Any]:
        apply_session_usage_delta(self.usage, delta)
        return self.usage


@pytest.fixture
def usage_store(monkeypatch: pytest.MonkeyPatch) -> _UsageStore:
    monkeypatch.setattr(
        orchestration, "_resolve_session_pricing_context", lambda conv: (None, None)
    )
    monkeypatch.setattr(provider_config, "load_config", dict)
    monkeypatch.setattr(
        context_window, "fetch_model_pricing_with_provider", lambda *a, **k: _PRICING
    )
    return _UsageStore()


def _relay(store: _UsageStore, usage: dict[str, Any]) -> None:
    """Send one terminal response's usage through the production relay accumulator."""
    orchestration._accumulate_session_usage(
        {"usage": {"model": _MODEL, **usage}}, _SESSION_ID, store
    )


def _assert_all_finite(value: Any) -> None:
    if isinstance(value, dict):
        for item in value.values():
            _assert_all_finite(item)
    elif isinstance(value, float):
        assert math.isfinite(value)


def test_normal_usage_accumulates_unchanged(usage_store: _UsageStore) -> None:
    _relay(usage_store, _NORMAL)
    _relay(usage_store, _NORMAL)

    usage = usage_store.usage
    assert usage["input_tokens"] == 2000
    assert usage["output_tokens"] == 1000
    assert usage["total_tokens"] == 3000
    assert usage["total_cost_usd"] == pytest.approx(2 * _NORMAL_COST)
    assert usage["by_model"][_MODEL]["total_cost_usd"] == pytest.approx(2 * _NORMAL_COST)


def test_provider_reported_cost_is_used_when_valid(usage_store: _UsageStore) -> None:
    _relay(usage_store, {**_NORMAL, "cost_usd": 0.5})

    assert usage_store.usage["total_cost_usd"] == pytest.approx(0.5)


def test_negative_cost_usd_does_not_reduce_total(usage_store: _UsageStore) -> None:
    _relay(usage_store, _NORMAL)
    before = usage_store.usage["total_cost_usd"]

    _relay(
        usage_store,
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": -1e9},
    )

    # The negative value is ignored and the turn is priced from the catalog.
    assert usage_store.usage["total_cost_usd"] == pytest.approx(before + 1e-6 + 2e-6)


def test_negative_token_counts_do_not_reduce_cost(usage_store: _UsageStore) -> None:
    _relay(usage_store, _NORMAL)
    before = usage_store.usage["total_cost_usd"]

    _relay(usage_store, {"input_tokens": -1e9, "output_tokens": 1, "total_tokens": 1})

    usage = usage_store.usage
    assert usage["input_tokens"] == 1000
    assert usage["total_cost_usd"] == pytest.approx(before + 2e-6)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_token_counts_are_rejected(usage_store: _UsageStore, bad: float) -> None:
    _relay(usage_store, _NORMAL)
    before = dict(usage_store.usage)

    _relay(usage_store, {"input_tokens": bad, "output_tokens": bad, "total_tokens": 5})

    usage = usage_store.usage
    assert usage["input_tokens"] == before["input_tokens"]
    assert usage["output_tokens"] == before["output_tokens"]
    assert usage["total_tokens"] == before["total_tokens"] + 5
    _assert_all_finite(usage)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_cost_usd_falls_back_to_catalog(usage_store: _UsageStore, bad: float) -> None:
    _relay(usage_store, {**_NORMAL, "cost_usd": bad})

    assert usage_store.usage["total_cost_usd"] == pytest.approx(_NORMAL_COST)
    _assert_all_finite(usage_store.usage)


@pytest.mark.parametrize("bad_cost", [True, "1.5", None])
def test_bool_and_non_number_cost_usd_is_not_trusted(
    usage_store: _UsageStore, bad_cost: object
) -> None:
    _relay(usage_store, {**_NORMAL, "cost_usd": bad_cost})

    # ``True`` must not be priced as 1.0; the catalog rate applies instead.
    assert usage_store.usage["total_cost_usd"] == pytest.approx(_NORMAL_COST)


def test_bool_and_non_number_token_counts_count_as_zero(usage_store: _UsageStore) -> None:
    _relay(usage_store, {"input_tokens": True, "output_tokens": "5", "total_tokens": 1})

    usage = usage_store.usage
    assert usage["input_tokens"] == 0
    assert usage["output_tokens"] == 0
    assert usage["total_cost_usd"] == pytest.approx(0.0)


def test_negative_computed_cost_is_not_added(
    usage_store: _UsageStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A catalog entry with a negative rate yields a negative computed cost.
    monkeypatch.setattr(
        context_window,
        "fetch_model_pricing_with_provider",
        lambda *a, **k: ModelPricing(input_per_token=-1e-6, output_per_token=2e-6),
    )

    _relay(usage_store, {"input_tokens": 1000, "output_tokens": 0, "total_tokens": 1000})

    usage = usage_store.usage
    assert usage["input_tokens"] == 1000
    assert "total_cost_usd" not in usage
    assert "total_cost_usd" not in usage["by_model"][_MODEL]


@pytest.mark.parametrize("input_rate", [-1e-6, float("nan")])
def test_invalid_computed_cost_never_reaches_daily_rollup(
    usage_store: _UsageStore, monkeypatch: pytest.MonkeyPatch, input_rate: float
) -> None:
    # The daily rollup only skips deltas <= 0, so NaN would pass it; the relay must not send one.
    recorded: list[float] = []
    monkeypatch.setattr(
        orchestration,
        "_record_daily_cost",
        lambda conv, delta, store, tokens=None: recorded.append(delta),
    )
    monkeypatch.setattr(
        context_window,
        "fetch_model_pricing_with_provider",
        lambda *a, **k: ModelPricing(input_per_token=input_rate, output_per_token=2e-6),
    )

    _relay(usage_store, {"input_tokens": 1000, "output_tokens": 0, "total_tokens": 1000})

    assert recorded == [0.0]


def test_overflowing_cost_sum_keeps_previous_total(
    usage_store: _UsageStore, caplog: pytest.LogCaptureFixture
) -> None:
    _relay(
        usage_store,
        {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": _NEAR_MAX},
    )
    assert usage_store.usage["total_cost_usd"] == _NEAR_MAX

    with caplog.at_level("WARNING"):
        _relay(
            usage_store,
            {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost_usd": _NEAR_MAX},
        )

    usage = usage_store.usage
    assert usage["total_cost_usd"] == _NEAR_MAX
    assert usage["total_tokens"] == 4  # token counts from the turn are still accumulated
    _assert_all_finite(usage)
    assert "not finite" in caplog.text


def test_budget_total_never_decreases_across_events(usage_store: _UsageStore) -> None:
    events = [
        {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500, "cost_usd": 0.5},
        {**_NORMAL, "cost_usd": -1e9},
        {**_NORMAL, "cost_usd": float("nan")},
        {"input_tokens": -1e9, "output_tokens": 1, "total_tokens": 1},
    ]
    totals = []
    for event in events:
        _relay(usage_store, event)
        totals.append(usage_store.usage["total_cost_usd"])

    assert all(later >= earlier for earlier, later in itertools.pairwise(totals))
    assert totals[-1] == pytest.approx(0.5 + _NORMAL_COST + _NORMAL_COST + 2e-6)


def test_apply_delta_drops_negative_and_non_finite_flat_increments() -> None:
    current: dict[str, Any] = {"total_cost_usd": 1.0, "input_tokens": 10}

    apply_session_usage_delta(
        current,
        {"total_cost_usd": -5.0, "input_tokens": float("nan"), "output_tokens": float("inf")},
    )

    assert current == {"total_cost_usd": 1.0, "input_tokens": 10}


def test_apply_delta_drops_bool_and_non_number_increments() -> None:
    current: dict[str, Any] = {"input_tokens": 10}

    apply_session_usage_delta(current, {"input_tokens": True, "output_tokens": "3"})

    assert current == {"input_tokens": 10}


def test_apply_delta_keeps_total_when_flat_sum_overflows(caplog: pytest.LogCaptureFixture) -> None:
    current: dict[str, Any] = {"total_cost_usd": _NEAR_MAX}

    with caplog.at_level("WARNING"):
        apply_session_usage_delta(current, {"total_cost_usd": _NEAR_MAX})

    assert current == {"total_cost_usd": _NEAR_MAX}
    assert "not finite" in caplog.text


def test_apply_delta_keeps_model_total_when_sum_overflows() -> None:
    current: dict[str, Any] = {"by_model": {_MODEL: {"total_cost_usd": _NEAR_MAX}}}

    apply_session_usage_delta(current, {"by_model": {_MODEL: {"total_cost_usd": _NEAR_MAX}}})

    assert current["by_model"][_MODEL]["total_cost_usd"] == _NEAR_MAX


def test_apply_delta_sums_huge_int_counts_without_raising() -> None:
    # Ints beyond float range must not reach math.isfinite (OverflowError).
    huge = 10**400
    current: dict[str, Any] = {"input_tokens": huge}

    apply_session_usage_delta(current, {"input_tokens": huge})

    assert current["input_tokens"] == 2 * huge


def test_apply_delta_normal_increments_sum_exactly() -> None:
    current: dict[str, Any] = {"total_cost_usd": 0.25, "input_tokens": 100, "by_model": {}}

    apply_session_usage_delta(
        current,
        {
            "total_cost_usd": 0.75,
            "input_tokens": 50,
            "by_model": {_MODEL: {"input_tokens": 50, "total_cost_usd": 0.75}},
        },
    )

    assert current == {
        "total_cost_usd": 1.0,
        "input_tokens": 150,
        "by_model": {_MODEL: {"input_tokens": 50, "total_cost_usd": 0.75}},
    }
