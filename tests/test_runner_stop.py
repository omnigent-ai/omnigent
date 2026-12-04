"""Bounded, versioned Stop metadata and activation epochs."""

import json
from dataclasses import replace

import pytest

from omnigent.runner_stop import RunnerStopFence, normalize_runner_stop_epoch

_EPOCH = "00000000-0000-4000-8000-000000000001"
_STOP_ID = "00000000000040008000000000000002"


def test_runner_stop_fence_round_trip_keeps_pending_and_confirmed_distinct() -> None:
    pending = RunnerStopFence(_EPOCH, "runner-original", _STOP_ID)
    confirmed = replace(pending, confirmed=True)

    assert RunnerStopFence.from_json(pending.to_json()) == pending
    assert RunnerStopFence.from_json(confirmed.to_json()) == confirmed
    assert pending != confirmed


@pytest.mark.parametrize(
    "value", [None, "", " ", True, 1, "enabled", "00000000-0000-1000-8000-000000000001"]
)
def test_runner_stop_epoch_never_enables_from_a_boolean_or_nonactivation_value(
    value: object,
) -> None:
    assert normalize_runner_stop_epoch(value) is None


@pytest.mark.parametrize(
    "updates",
    [
        {"schema": 2},
        {"schema": True},
        {"confirmed": "true"},
        {"confirmed": 1},
        {"epoch": ""},
        {"runner_id": ""},
        {"runner_id": "r" * 257},
        {"stop_id": "other"},
        {"extra": "future"},
    ],
)
def test_runner_stop_fence_rejects_unconfirmed_shapes_and_future_schemas(updates: dict) -> None:
    data = json.loads(RunnerStopFence(_EPOCH, "runner-original", _STOP_ID).to_json())
    data.update(updates)

    assert RunnerStopFence.from_json(json.dumps(data)) is None


@pytest.mark.parametrize("raw", [None, "", "null", "[]", "broken"])
def test_runner_stop_fence_does_not_invent_evidence_from_missing_metadata(raw: str | None) -> None:
    assert RunnerStopFence.from_json(raw) is None
