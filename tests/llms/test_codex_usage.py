"""Request accounting stays correct when Codex totals span several requests."""

import pytest

from omnigent.llms.codex_usage import (
    MAX_PRICING_REQUESTS,
    MAX_PRICING_UPDATES,
    compute_itemized_cost,
    native_cost_with_requests,
    request_usage_delta,
    token_counts,
    usage_from_counts,
)
from omnigent.llms.context_window import ModelPricing, compute_llm_cost


@pytest.mark.parametrize(
    "requests,expected",
    [
        ([(200_000, 0, 100), (200_000, 0, 100)], 0.802),
        ([(200_000, 0, 100), (300_000, 280_000, 100)], 0.5945),
        ([(300_000, 280_000, 100), (200_000, 0, 100)], 0.5945),
    ],
)
def test_request_cost_survives_aggregation(requests, expected):
    pricing = ModelPricing(
        2e-6, 10e-6, 0.2e-6, long_context=((272_000, ModelPricing(4e-6, 15e-6, 0.4e-6)),)
    )
    baseline = (0, 0, 0)
    itemized = []
    for request in requests:
        total = tuple(a + b for a, b in zip(baseline, request, strict=True))
        itemized.extend(request_usage_delta(total, request, baseline))
        assert request_usage_delta(total, request, total) == []
        baseline = total
    usage = usage_from_counts(baseline)
    assert compute_itemized_cost(usage, pricing, itemized) == pytest.approx(expected)
    # Historical totals cannot prove the size of any individual request.
    assert compute_llm_cost(usage, pricing) == pytest.approx(
        usage["input_tokens"] * 2e-6
        + usage["cache_read_input_tokens"] * 0.2e-6
        + usage["output_tokens"] * 10e-6
    )
    custom = ModelPricing(1e-6, 1e-6, 1e-6)
    assert compute_itemized_cost(usage, custom, itemized) == compute_llm_cost(usage, custom)


@pytest.mark.parametrize(
    "total,last,baseline,expected",
    [
        ((500_000, 0, 200), (300_000, 0, 100), (0, 0, 0), [None, 300_000]),
        ((500_000, 0, 200), None, (0, 0, 0), [None]),
        ((300_000, 0, 100), (300_000, 0, 100), (500_000, 0, 200), [300_000]),
        ((300_000, 0, 100), None, (500_000, 0, 200), []),
        ((0, 0, 0), (300_000, 0, 100), (0, 0, 0), []),
        ((200_000, 0, 100), (300_000, 0, 100), (0, 0, 0), [None]),
    ],
)
def test_missing_inherited_and_reset_boundaries(total, last, baseline, expected):
    parts = request_usage_delta(total, last, baseline)
    assert [part.get("request_input_tokens") for part in parts] == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"inputTokens": 300_000},
        {"inputTokens": 1, "cachedInputTokens": 2, "outputTokens": 0},
        {"inputTokens": True, "cachedInputTokens": 0, "outputTokens": 0},
    ],
)
def test_incomplete_counts_are_not_request_evidence(raw):
    assert token_counts(raw) is None


def test_malformed_itemization_keeps_flat_estimate():
    pricing = ModelPricing(1, 1, long_context=((10, ModelPricing(2, 2)),))
    usage = {"input_tokens": 20, "cache_read_input_tokens": 0, "output_tokens": 1}
    for item in (
        {**usage, "request_input_tokens": 21},
        {**usage, "request_input_tokens": 20, "input_tokens": 21},
        {**usage, "request_input_tokens": 20, "output_tokens": -1},
    ):
        assert compute_itemized_cost(usage, pricing, [item]) == 21
    valid = {**usage, "request_input_tokens": 20}
    # Unsanitized extra buckets are ignored rather than priced.
    forged = {**valid, "cache_creation_input_tokens": -1000}
    assert compute_itemized_cost(usage, pricing, [forged]) == 42
    oversized = [valid] + [{**valid, **dict.fromkeys(usage, 0), "request_input_tokens": 0}] * (
        MAX_PRICING_REQUESTS
    )
    assert compute_itemized_cost(usage, pricing, oversized) == 21


def test_verified_child_reset_charges_equal_owned_totals_once():
    pricing = ModelPricing(
        2e-6, 10e-6, 0.2e-6, long_context=((272_000, ModelPricing(4e-6, 15e-6, 0.4e-6)),)
    )
    raw = {"inputTokens": 300_000, "cachedInputTokens": 280_000, "outputTokens": 100}
    usage = usage_from_counts((300_000, 280_000, 100))
    data = {
        "codex_pricing_generation": 1,
        "codex_pricing_updates": [
            {"sequence": 1, "total": raw, "last": raw},
        ],
    }
    cost = native_cost_with_requests(data, usage, {}, 0, pricing)
    assert cost == pytest.approx(0.1935)
    data["codex_pricing_updates"] = [
        {"sequence": 2, "counter_reset": True, "total": raw, "last": raw},
    ]
    cost = native_cost_with_requests(data, usage, usage, cost, pricing)
    assert cost == pytest.approx(0.387)
    assert native_cost_with_requests(data, usage, usage, cost, pricing) == pytest.approx(cost)


def test_overstated_snapshot_cannot_freeze_later_cost_growth():
    pricing = ModelPricing(
        2e-6, 10e-6, 0.2e-6, long_context=((272_000, ModelPricing(4e-6, 15e-6, 0.4e-6)),)
    )
    stored: dict = {}
    cost = 0.0

    def report(counts, data):
        old = {key: stored.get(key, 0) for key in usage_from_counts(counts)}
        stored.update(usage_from_counts(counts))
        return native_cost_with_requests(data, stored, old, cost, pricing)

    long_request = {"inputTokens": 300_000, "cachedInputTokens": 0, "outputTokens": 100}
    cost = report(
        (300_000, 0, 100),
        {
            "codex_pricing_generation": 1,
            "codex_pricing_updates": [
                {"sequence": 1, "total": long_request, "last": long_request}
            ],
        },
    )
    assert cost == pytest.approx(1.2015)
    # One post claims a huge reset total with a tiny latest request.
    forged = {"inputTokens": 10**12, "cachedInputTokens": 0, "outputTokens": 10**12}
    tiny = {"inputTokens": 1, "cachedInputTokens": 0, "outputTokens": 1}
    cost = report(
        (300_000, 0, 100),
        {
            "codex_pricing_generation": 1,
            "codex_pricing_updates": [
                {"sequence": 2, "counter_reset": True, "total": forged, "last": tiny},
            ],
        },
    )
    assert cost == pytest.approx(1.201512)
    # Modest honest growth afterwards still adds its flat price to the accrued premium.
    cost = report((400_000, 0, 200), {})
    assert cost == pytest.approx(1.402512)
    request = {"inputTokens": 100_000, "cachedInputTokens": 0, "outputTokens": 100}
    total = {"inputTokens": 500_000, "cachedInputTokens": 0, "outputTokens": 300}
    cost = report(
        (500_000, 0, 300),
        {
            "codex_pricing_generation": 2,
            "codex_pricing_updates": [{"sequence": 1, "total": total, "last": request}],
        },
    )
    assert cost == pytest.approx(1.603512)


def test_checkpoint_keeps_one_generation_and_skips_retired_snapshots():
    pricing = ModelPricing(1e-6, 1e-6, long_context=((10, ModelPricing(2e-6, 2e-6)),))
    request = {"inputTokens": 20, "cachedInputTokens": 0, "outputTokens": 0}
    usage = usage_from_counts((20, 0, 0))
    replay = {"codex_pricing_updates": [{"sequence": 1, "total": request, "last": request}]}
    cost = native_cost_with_requests(
        {**replay, "codex_pricing_generation": 1_000}, usage, {}, 0, pricing
    )
    assert cost == pytest.approx(40e-6)
    for generation in range(1_001, 2_001):
        native_cost_with_requests(
            {"codex_pricing_generation": generation, "codex_pricing_updates": [{}]},
            usage,
            usage,
            cost,
            pricing,
        )
    assert usage["codex_pricing_checkpoint"] == {"generation": 2_000, "sequence": 0}
    # A retired generation's request is not repriced from a stale baseline.
    usage.update(usage_from_counts((40, 0, 0)))
    retired = native_cost_with_requests(
        {**replay, "codex_pricing_generation": 1_000},
        usage,
        usage_from_counts((20, 0, 0)),
        cost,
        pricing,
    )
    # Its growth keeps the flat rate on top of the known long-request adjustment.
    assert retired == pytest.approx(60e-6)
    assert usage["codex_pricing_checkpoint"]["generation"] == 2_000


@pytest.mark.parametrize("batch_size", [MAX_PRICING_UPDATES, MAX_PRICING_UPDATES + 1])
def test_duplicate_and_oversized_batches_do_not_repeat_pricing_work(batch_size):
    pricing = ModelPricing(1e-6, 1e-6)
    resolved = []

    def pricing_for_model(model):
        resolved.append(model)
        return pricing

    counts = {"inputTokens": 20, "cachedInputTokens": 0, "outputTokens": 0}
    usage = usage_from_counts((20, 0, 0))
    updates = [
        {"sequence": sequence, "model": "gpt-6-sol", "total": counts, "last": counts}
        for sequence in range(1, batch_size + 1)
    ]
    cost = native_cost_with_requests(
        {"codex_pricing_generation": 1, "codex_pricing_updates": updates},
        usage,
        {},
        0,
        pricing,
        pricing_for_model,
    )
    assert cost == pytest.approx(20e-6)
    assert len(resolved) == (1 if batch_size <= MAX_PRICING_UPDATES else 0)
